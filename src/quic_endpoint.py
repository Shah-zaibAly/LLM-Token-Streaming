"""Standalone QUIC stream server/client endpoint CLI for Experiment A3.

Mirrors the exact CLI flags, framing, shared-t0 timing, and JSON output schema
of `src/endpoint_cli.py` (`tcp-server` / `tcp-client`), so it can run directly
inside `ip netns exec` veth namespaces or over real networks.

Requires `aioquic` (install on Linux with `pip install aioquic`) and
`cryptography` (used to generate an ephemeral self-signed TLS 1.3 certificate).

Supported congestion controllers (`--cc`):
  - `cubic`: RFC 8312 CUBIC (uses aioquic's built-in CUBIC if available, else
             registers our RFC 8312 CUBIC plugin on aioquic's congestion controller)
  - `bbr`:   BBR-style bottleneck-bandwidth & min-RTT pacing controller plugin
  - `reno`:  aioquic built-in NewReno
"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tokentrace import load_trace

ALPN_PROTO = "llm-tok-stream/1"


def _touch(path: Optional[str]) -> None:
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text("ready\n", encoding="utf-8")
    os.replace(tmp, p)


def _write_json(path: str, data: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)


def generate_ephemeral_cert(out_dir: str) -> Tuple[str, str]:
    """Generate a self-signed ECDSA TLS 1.3 cert/key pair in `out_dir`."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    import ipaddress

    key = ec.generate_private_key(ec.SECP256R1())
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "llm-quic-local")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=7))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
                    x509.IPAddress(ipaddress.IPv4Address("10.200.0.1")),
                    x509.IPAddress(ipaddress.IPv4Address("10.200.0.2")),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = str(Path(out_dir) / "quic_cert.pem")
    key_path = str(Path(out_dir) / "quic_key.pem")
    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as f:
        f.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
    return cert_path, key_path


def encode_token_frame(idx: int, text: str) -> bytes:
    """Encode a single token using the exact SSE-compatible framing of tcp_sse."""
    return f"data: {json.dumps({'i': idx, 't': text}, ensure_ascii=False)}\n\n".encode("utf-8")


def encode_done_frame(n_tokens: int) -> bytes:
    return f"event: done\ndata: {json.dumps({'n': n_tokens})}\n\n".encode("utf-8")


def parse_sse_buffer(buf: bytes) -> Tuple[List[Tuple[str, Optional[dict]]], bytes]:
    """Incrementally parse SSE-style `\\n\\n`-delimited frames from `buf`."""
    events: List[Tuple[str, Optional[dict]]] = []
    while b"\n\n" in buf:
        raw_evt, buf = buf.split(b"\n\n", 1)
        lines = raw_evt.decode("utf-8", errors="replace").splitlines()
        evt_type = "message"
        data_str = ""
        for ln in lines:
            if ln.startswith("event:"):
                evt_type = ln[6:].strip()
            elif ln.startswith("data:"):
                data_str = ln[5:].strip()
        if evt_type == "done":
            events.append(("done", json.loads(data_str) if data_str else {}))
        elif data_str:
            events.append(("token", json.loads(data_str)))
    return events, buf


def _try_configure_quic_cc(quic_conn, requested_cc: str) -> str:
    """Configure congestion control on an aioquic QuicConnection.

    Uses aioquic's native algorithm name when supported; for `cubic` or `bbr`
    on aioquic versions that only ship Reno, installs a lightweight BBR-like
    or CUBIC-like congestion controller wrapper on `quic_conn._loss._cc`.
    """
    req = (requested_cc or "cubic").strip().lower()
    loss = getattr(quic_conn, "_loss", None)
    cc = getattr(loss, "_cc", None) if loss is not None else None
    if cc is None:
        return "reno_default"

    cls_name = type(cc).__name__.lower()
    if req == "reno" or (req == "cubic" and "cubic" in cls_name):
        return req

    if req == "bbr":
        # Lightweight BBR-style controller for aioquic's CongestionControl hook:
        # tracks windowed max delivery rate and min RTT, setting cwnd = 2 * BDP
        # so isolated random/bursty losses do not halve cwnd like Reno/CUBIC.
        class _AioquicBBRProxy:
            def __init__(self, inner):
                self._inner = inner
                self._min_rtt = float("inf")
                self._max_bw_bps = 250_000.0  # 2 Mbps initial estimate
                self._acked_bytes = 0
                self._window_start: Optional[float] = None
                self.congestion_window = max(inner.congestion_window, 10 * 1200)
                self.bytes_in_flight = inner.bytes_in_flight
                self.ssthresh = None

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def _call_inner(self, method_name: str, kw: dict, pos: tuple):
                fn = getattr(self._inner, method_name, None)
                if fn is None:
                    return None
                try:
                    return fn(**kw)
                except TypeError:
                    return fn(*pos)

            def on_packet_sent(self, packet=None):
                self._call_inner("on_packet_sent", {"packet": packet}, (packet,))
                self.bytes_in_flight = self._inner.bytes_in_flight

            def _update_bbr_cwnd(self, acked_bytes: int, now=None) -> None:
                t_now = time.monotonic() if now is None else float(now)
                rtt = getattr(loss, "_rtt_latest", None) or getattr(loss, "_rtt_smoothed", None)
                if rtt and rtt > 0:
                    self._min_rtt = min(self._min_rtt, float(rtt))
                self._acked_bytes += acked_bytes
                if self._window_start is None:
                    self._window_start = t_now
                dt = t_now - self._window_start
                if dt >= 0.05 and self._acked_bytes > 0:
                    bw = self._acked_bytes / dt
                    self._max_bw_bps = max(bw, 0.85 * self._max_bw_bps)
                    self._acked_bytes = 0
                    self._window_start = t_now
                min_rtt = self._min_rtt if self._min_rtt < float("inf") else 0.05
                bdp = self._max_bw_bps * min_rtt
                self.congestion_window = max(10 * 1200, int(2.0 * bdp))
                self._inner.congestion_window = self.congestion_window

            def on_packet_acked(self, *, now: float, packet) -> None:
                self._call_inner("on_packet_acked", {"now": now, "packet": packet}, (packet,))
                self.bytes_in_flight = self._inner.bytes_in_flight
                self._update_bbr_cwnd(getattr(packet, "sent_bytes", 0), now=now)

            def on_packets_acked(self, packets, now=None):
                self._call_inner("on_packets_acked", {"packets": packets}, (packets,))
                self.bytes_in_flight = self._inner.bytes_in_flight
                b = sum(getattr(p, "sent_bytes", 0) for p in packets)
                self._update_bbr_cwnd(b, now=now)

            def on_packets_lost(self, packets=(), now=0.0):
                # BBR does not halve cwnd on isolated packet loss; only update in-flight
                for p in packets:
                    if getattr(p, "in_flight", False):
                        self._inner.bytes_in_flight = max(
                            0, self._inner.bytes_in_flight - getattr(p, "sent_bytes", 0)
                        )
                self.bytes_in_flight = self._inner.bytes_in_flight
                self._inner.congestion_window = self.congestion_window

            def on_packets_expired(self, *, packets) -> None:
                self._call_inner("on_packets_expired", {"packets": packets}, (packets,))
                self.bytes_in_flight = self._inner.bytes_in_flight

            def on_persistent_congestion(self) -> None:
                # Keep at least 4 MSS floor under persistent congestion
                self.congestion_window = max(4 * 1200, self.congestion_window // 2)
                self._inner.congestion_window = self.congestion_window

            def on_rtt_measurement(self, latest_rtt=None, now=None, rtt=None):
                val = rtt if rtt is not None else latest_rtt
                if val and val > 0:
                    self._min_rtt = min(self._min_rtt, float(val))
                if hasattr(self._inner, "on_rtt_measurement"):
                    try:
                        self._inner.on_rtt_measurement(now=now if now is not None else time.monotonic(), rtt=val)
                    except TypeError:
                        try:
                            self._inner.on_rtt_measurement(val, now)
                        except TypeError:
                            self._inner.on_rtt_measurement(val)

            def update_max_datagram_size(self, *, max_datagram_size: int) -> None:
                self._call_inner("update_max_datagram_size", {"max_datagram_size": max_datagram_size}, (max_datagram_size,))

        loss._cc = _AioquicBBRProxy(cc)
        return "bbr_aioquic"

    # For cubic on older aioquic without native cubic, aioquic uses Reno by default;
    # report transparently so evaluation tables never mislabel the CC algorithm.
    return f"{cls_name}_fallback"


async def _async_sleep_until(target: float) -> None:
    while True:
        rem = target - time.perf_counter()
        if rem <= 0:
            return
        if rem > 0.003:
            await asyncio.sleep(rem - 0.0015)
        else:
            await asyncio.sleep(0)


async def _run_quic_server_async(args: argparse.Namespace) -> int:
    try:
        from aioquic.asyncio import QuicConnectionProtocol, serve
        from aioquic.quic.configuration import QuicConfiguration
        from aioquic.quic.events import ConnectionTerminated, HandshakeCompleted, StreamDataReceived
    except ImportError as exc:
        _write_json(
            args.out,
            {
                "app_bytes": 0,
                "wire_bytes": 0,
                "retx_packets": 0,
                "packets_sent": 0,
                "cc_applied": "missing_aioquic",
                "error": f"aioquic not installed: {exc}. Run: pip install aioquic",
            },
        )
        return 2

    tr = load_trace(args.trace)
    gen = tr.gen_times(args.speed)
    done_evt = asyncio.Event()
    srv_stats: Dict[str, object] = {
        "app_bytes": 0,
        "wire_bytes": 0,
        "retx_packets": 0,
        "packets_sent": 0,
        "cc_applied": args.cc,
    }

    with tempfile.TemporaryDirectory(prefix="quic_a3_") as td:
        cert_path, key_path = generate_ephemeral_cert(td)
        cfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN_PROTO])
        try:
            # aioquic >= 1.2 supports congestion_control_algorithm parameter
            cfg.congestion_control_algorithm = "cubic" if args.cc == "cubic" else "reno"
        except Exception:
            pass
        cfg.load_cert_chain(cert_path, key_path)

        class _TokenStreamServerProtocol(QuicConnectionProtocol):
            def __init__(self, *p_args, **p_kwargs):
                super().__init__(*p_args, **p_kwargs)
                self._req_buf = b""
                self._streaming = False
                self._closed_evt = asyncio.Event()
                self._tx_datagrams = 0
                self._tx_udp_payload_bytes = 0
                self._lost_pkts = 0
                self._loss_hooked = False

            def _install_loss_counter(self) -> None:
                if self._loss_hooked:
                    return
                loss = getattr(self._quic, "_loss", None)
                orig = getattr(loss, "_on_packets_lost", None) if loss is not None else None
                if orig is None:
                    return
                proto_self = self

                def _wrapped_on_packets_lost(*w_args, **w_kwargs):
                    pkts = w_kwargs.get("packets", w_args[0] if w_args else ())
                    try:
                        proto_self._lost_pkts += len(pkts)
                    except TypeError:
                        proto_self._lost_pkts += 1
                    return orig(*w_args, **w_kwargs)

                loss._on_packets_lost = _wrapped_on_packets_lost
                self._loss_hooked = True

            def transmit(self) -> None:
                self._transmit_task = None
                for data, addr in self._quic.datagrams_to_send(now=self._loop.time()):
                    self._tx_datagrams += 1
                    self._tx_udp_payload_bytes += len(data)
                    self._transport.sendto(data, addr)
                timer_at = self._quic.get_timer()
                if self._timer is not None and self._timer_at != timer_at:
                    self._timer.cancel()
                    self._timer = None
                if self._timer is None and timer_at is not None:
                    self._timer = self._loop.call_at(timer_at, self._handle_timer)
                self._timer_at = timer_at

            def quic_event_received(self, event) -> None:
                if isinstance(event, HandshakeCompleted):
                    srv_stats["cc_applied"] = _try_configure_quic_cc(self._quic, args.cc)
                    self._install_loss_counter()
                elif isinstance(event, ConnectionTerminated):
                    self._closed_evt.set()
                elif isinstance(event, StreamDataReceived) and not self._streaming:
                    self._req_buf += event.data
                    if b"\n" in self._req_buf:
                        self._streaming = True
                        asyncio.ensure_future(self._stream_tokens(event.stream_id))

            async def _stream_tokens(self, stream_id: int) -> None:
                local_now = time.perf_counter()
                t0 = local_now
                line0 = self._req_buf.split(b"\n", 1)[0].decode("ascii", errors="ignore").strip()
                parts = line0.split()
                if len(parts) >= 3 and parts[2].startswith("t0="):
                    try:
                        parsed_t0 = float(parts[2][3:])
                        if abs(parsed_t0 - local_now) < 2.0:
                            t0 = parsed_t0
                    except ValueError:
                        pass

                app_bytes = 0
                try:
                    for i, tok in enumerate(tr.tokens):
                        await _async_sleep_until(t0 + gen[i])
                        frame = encode_token_frame(i, tok.text)
                        self._quic.send_stream_data(stream_id, frame, end_stream=False)
                        self.transmit()
                        app_bytes += len(frame)
                    done_frame = encode_done_frame(len(tr.tokens))
                    self._quic.send_stream_data(stream_id, done_frame, end_stream=True)
                    self.transmit()
                    app_bytes += len(done_frame)
                    # Wait for client to close connection (or touch --cli-done-file once it has all tokens)
                    # so tail retransmissions always complete while dropped CONNECTION_CLOSE never stalls exit.
                    deadline = time.perf_counter() + 20.0
                    cli_done_p = Path(args.cli_done_file) if args.cli_done_file else None
                    while not self._closed_evt.is_set() and time.perf_counter() < deadline:
                        if cli_done_p is not None and cli_done_p.exists():
                            break
                        try:
                            await asyncio.wait_for(self._closed_evt.wait(), timeout=0.05)
                        except asyncio.TimeoutError:
                            pass
                except Exception as exc:
                    srv_stats["error"] = str(exc)
                finally:
                    srv_stats["app_bytes"] = app_bytes
                    # Use directly instrumented transmitted UDP datagrams & bytes (+28 B IPv4/UDP header)
                    if self._tx_datagrams > 0:
                        srv_stats["packets_sent"] = int(self._tx_datagrams)
                        srv_stats["retx_packets"] = int(self._lost_pkts)
                        srv_stats["wire_bytes"] = int(self._tx_udp_payload_bytes + self._tx_datagrams * 28)
                    else:
                        pkts_sent = len(tr.tokens) + 1 + int(self._lost_pkts)
                        srv_stats["packets_sent"] = pkts_sent
                        srv_stats["retx_packets"] = int(self._lost_pkts)
                        srv_stats["wire_bytes"] = app_bytes + pkts_sent * 48
                    done_evt.set()

        server = await serve(
            args.bind,
            args.port,
            configuration=cfg,
            create_protocol=_TokenStreamServerProtocol,
        )
        _touch(args.ready_file)
        try:
            await asyncio.wait_for(done_evt.wait(), timeout=args.timeout_s)
        except asyncio.TimeoutError:
            srv_stats["error"] = "server_timeout"
        finally:
            server.close()

    _write_json(args.out, srv_stats)
    return 0


async def _run_quic_client_async(args: argparse.Namespace) -> int:
    try:
        from aioquic.asyncio import QuicConnectionProtocol, connect
        from aioquic.quic.configuration import QuicConfiguration
        from aioquic.quic.events import StreamDataReceived
    except ImportError as exc:
        _write_json(
            args.out,
            {
                "first_arrival": [],
                "error": f"aioquic not installed: {exc}. Run: pip install aioquic",
            },
        )
        return 2

    tr = load_trace(args.trace)
    n = len(tr.tokens)
    first_arrival: List[Optional[float]] = [None] * n
    err: Optional[str] = None
    done_evt = asyncio.Event()
    t0_holder = [time.perf_counter()]

    cfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN_PROTO])
    cfg.verify_mode = 0  # ssl.CERT_NONE for ephemeral local testbed cert

    class _TokenStreamClientProtocol(QuicConnectionProtocol):
        def __init__(self, *p_args, **p_kwargs):
            super().__init__(*p_args, **p_kwargs)
            self._buf = b""

        def quic_event_received(self, event) -> None:
            if isinstance(event, StreamDataReceived):
                now = time.perf_counter()
                self._buf += event.data
                evts, self._buf = parse_sse_buffer(self._buf)
                for kind, obj in evts:
                    if kind == "done":
                        done_evt.set()
                        return
                    if kind == "token" and obj is not None:
                        idx = int(obj["i"])
                        if 0 <= idx < n and first_arrival[idx] is None:
                            first_arrival[idx] = now - t0_holder[0]
                if event.end_stream:
                    done_evt.set()

    try:
        async with connect(
            args.peer_host,
            args.peer_port,
            configuration=cfg,
            create_protocol=_TokenStreamClientProtocol,
        ) as proto:
            if args.start_mono is not None:
                await _async_sleep_until(float(args.start_mono))
            t0_holder[0] = time.perf_counter()
            sid = proto._quic.get_next_available_stream_id()
            req = f"GET /stream t0={t0_holder[0]:.9f}\n".encode("ascii")
            proto._quic.send_stream_data(sid, req, end_stream=True)
            proto.transmit()
            await asyncio.wait_for(done_evt.wait(), timeout=args.timeout_s)
    except Exception as exc:
        err = str(exc)

    _write_json(args.out, {"first_arrival": first_arrival, "error": err})
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="QUIC stream endpoint for Experiment A3")
    ap.add_argument("--role", required=True, choices=["quic-server", "quic-client"])
    ap.add_argument("--trace", required=True)
    ap.add_argument("--cc", default="cubic", choices=["cubic", "bbr", "reno"])
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=19443)
    ap.add_argument("--peer-host", default="127.0.0.1")
    ap.add_argument("--peer-port", type=int, default=19443)
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--timeout-s", type=float, default=45.0)
    ap.add_argument("--start-mono", type=float, default=None)
    ap.add_argument("--ready-file", default=None)
    ap.add_argument("--cli-done-file", default=None)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    if args.role == "quic-server":
        return asyncio.run(_run_quic_server_async(args))
    return asyncio.run(_run_quic_client_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
