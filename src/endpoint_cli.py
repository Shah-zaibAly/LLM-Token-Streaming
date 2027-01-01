"""Standalone server/client endpoint CLI for cross-namespace (veth/netns) and
real-network (Wi-Fi/4G -> cloud VPS) experiments.

Reuses the exact shared Sender/Receiver/TCP-SSE logic from src/realrun.py and
src/tcp_sse.py while keeping sender and receiver in separate OS processes
(and separate Linux network namespaces when invoked via `ip netns exec`).
"""
from __future__ import annotations

import argparse
import json
import os
import selectors
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import controller as C
from packet import DonePacket, FeedbackPacket, NO_ECHO, decode_packet, encode_packet
from realrun import _receiver_loop, _sender_loop
from receiver import Receiver
from sender import Sender
from sim import _make_v2_controller_and_pacing
from tcp_sse import _sleep_until, _try_get_retrans, _try_set_cc
from tokentrace import load_trace


def _touch(path: Optional[str], content: str = "ready\n") -> None:
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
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


def _run_udp_client(args: argparse.Namespace) -> int:
    cfg = C.ControllerConfig.from_json(args.config) if args.config else C.ControllerConfig()
    tr = load_trace(args.trace)
    _ctrl, is_paced = _make_v2_controller_and_pacing(args.mode, cfg, paced_override=args.paced)
    n = len(tr.tokens)
    trace_rate = tr.mean_rate_tps() * args.speed
    display_rate = max(1.0, cfg.display_rate_ratio * trace_rate) if trace_rate > 0 else 20.0

    receiver = Receiver(
        args.session_id & 0xFFFF,
        cfg,
        paced=is_paced,
        display_rate_tps=display_rate if is_paced else None,
        rtt_hint_ms=args.rtt_ms,
    )

    rx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    rx_sock.bind((args.bind, 19000 if args.port is None else args.port))
    rx_sock.setblocking(False)
    bound_port = rx_sock.getsockname()[1]

    # When running behind Windows Defender Firewall or a stateful NAT (e.g., F1/F2 WAN),
    # send a small outbound UDP punch packet from this exact socket so return DATA is permitted.
    if args.peer_host and args.peer_host not in ("127.0.0.1", "localhost") and args.peer_port > 0:
        try:
            rx_sock.sendto(b"PUNC", (args.peer_host, args.peer_port))
        except OSError:
            pass

    t0 = float(args.start_mono) if args.start_mono is not None else time.perf_counter()
    _touch(args.ready_file, f"{bound_port}\n")

    stop_evt = threading.Event()
    rx_stats: Dict[str, object] = {}

    # Run receiver loop with completion check that also terminates once all n tokens
    # are received and displayed even if the final DONE packet was dropped.
    sel = selectors.DefaultSelector()
    sel.register(rx_sock, selectors.EVENT_READ)
    sender_addr = None
    last_activity = time.perf_counter()
    gen_last = tr.gen_times(args.speed)[-1] if n else 0.0
    sent_all_ack = False
    try:
        while True:
            now_mono = time.perf_counter()
            now_rel = now_mono - t0
            if receiver.cum_ack >= n and sender_addr is not None and not sent_all_ack:
                fb_raw = encode_packet(receiver._make_feedback(NO_ECHO))
                for _ in range(3):
                    try:
                        rx_sock.sendto(fb_raw, sender_addr)
                    except OSError:
                        pass
                    time.sleep(0.005)
                sent_all_ack = True
            if receiver._is_complete():
                break
            if receiver.cum_ack >= n and (not is_paced or receiver.next_display_idx >= n):
                break
            draining_paced = (
                is_paced
                and receiver.cum_ack >= n
                and receiver.next_display_idx < n
            )
            if now_rel > args.timeout_s and not draining_paced:
                break
            if now_rel > gen_last + 5.0 and (now_mono - last_activity) > 4.0 and not draining_paced:
                break
            if draining_paced and now_rel > args.timeout_s + max(15.0, gen_last * 0.5):
                break

            nt = receiver.next_event_time()
            wait = 0.005
            if nt is not None:
                wait = max(0.0, min(0.005, nt - now_rel))

            events = sel.select(timeout=wait)
            now_mono = time.perf_counter()
            now_rel = now_mono - t0

            if events:
                while True:
                    try:
                        raw, addr = rx_sock.recvfrom(65535)
                    except BlockingIOError:
                        break
                    except OSError:
                        break
                    sender_addr = addr
                    last_activity = now_mono
                    try:
                        pkt = decode_packet(raw)
                    except ValueError:
                        continue
                    if isinstance(pkt, DonePacket):
                        fbs = receiver.on_done(now_rel, pkt)
                    else:
                        fbs = receiver.on_data(now_rel, pkt)
                    for fb in fbs:
                        try:
                            rx_sock.sendto(encode_packet(fb), addr)
                        except OSError:
                            pass

            _shown, tick_fbs = receiver.on_tick(now_rel)
            if sender_addr is not None:
                for fb in tick_fbs:
                    try:
                        rx_sock.sendto(encode_packet(fb), sender_addr)
                    except OSError:
                        pass
    except Exception as exc:
        rx_stats["error"] = str(exc)
    finally:
        sel.close()
        rx_sock.close()

    display = receiver.get_display_times(n)
    out_data = {
        "display_t": [None if not (d == d and d != float("inf")) else d for d in display],
        "is_paced": is_paced,
        "display_rate_tps": display_rate,
        "feedbacks_sent": int(receiver.feedbacks_sent),
        "prebuf_chosen_ms": float(receiver.prebuf_chosen_ms) if is_paced else 0.0,
        "peak_buffer_ms": float(receiver.peak_buffer_ms) if is_paced else 0.0,
        "underrun_count": int(receiver.underrun_count),
        "underrun_time_s": float(receiver.underrun_time_s),
        "error": rx_stats.get("error"),
    }
    _write_json(args.out, out_data)
    return 0


def _run_udp_server(args: argparse.Namespace) -> int:
    cfg = C.ControllerConfig.from_json(args.config) if args.config else C.ControllerConfig()
    tr = load_trace(args.trace)
    controller, _is_paced = _make_v2_controller_and_pacing(args.mode, cfg, paced_override=args.paced)
    gen = tr.gen_times(args.speed)
    n = len(gen)
    payloads = [tok.text.encode("utf-8") for tok in tr.tokens]
    sender = Sender(args.session_id & 0xFFFF, controller, cfg, rto_floor=args.rto_floor)

    tx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    tx_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    tx_sock.bind((args.bind, 0 if args.port is None else args.port))
    tx_sock.setblocking(False)

    t0 = float(args.start_mono) if args.start_mono is not None else time.perf_counter()
    if args.start_mono is not None:
        _sleep_until(t0)

    tx_stats: Dict[str, object] = {}
    try:
        _sender_loop(tx_sock, (args.peer_host, args.peer_port), sender, gen, payloads, t0, args.timeout_s, tx_stats)
        # Send 2 extra DONE packets spaced 5ms apart so receiver never waits on a dropped final DONE
        done_raw = encode_packet(DonePacket(sender.session_id, n))
        for _ in range(2):
            time.sleep(0.005)
            try:
                tx_sock.sendto(done_raw, (args.peer_host, args.peer_port))
            except OSError:
                pass
    finally:
        tx_sock.close()

    mean_k = sum(e.chosen_k for e in sender.k_log) / len(sender.k_log) if sender.k_log else 0.0
    out_data = {
        "packets": int(sender.stats["packets"]),
        "token_entries": int(sender.stats["token_entries"]),
        "wire_bytes": int(sender.stats["wire_bytes"]),
        "retx_packets": int(sender.stats["retx_packets"]),
        "redundancy_dropped_by_bucket": int(sender.stats["redundancy_dropped_by_bucket"]),
        "mean_k": float(mean_k),
        "error": tx_stats.get("error"),
    }
    _write_json(args.out, out_data)
    return 0


def _run_tcp_server(args: argparse.Namespace) -> int:
    tr = load_trace(args.trace)
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv_sock.bind((args.bind, 19000 if args.port is None else args.port))
    srv_sock.listen(1)
    srv_sock.settimeout(args.timeout_s)
    bound_port = srv_sock.getsockname()[1]
    _touch(args.ready_file, f"{bound_port}\n")

    srv_stats: Dict[str, object] = {
        "app_bytes": 0,
        "retx_packets": 0,
        "packets_sent": len(tr.tokens) + 1,
        "cc_applied": args.cc,
    }
    try:
        conn, _addr = srv_sock.accept()
        with conn:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(args.timeout_s)
            srv_stats["cc_applied"] = _try_set_cc(conn, args.cc)

            req = b""
            while b"\n" not in req:
                chunk = conn.recv(1024)
                if not chunk:
                    break
                req += chunk

            # Parse optional shared monotonic t0 from client request line: "GET /stream t0=<t0>\n"
            # Only adopt client's perf_counter t0 when clocks are on the same host (within 2s);
            # across independent WAN hosts, perf_counter epochs differ arbitrarily.
            local_now = time.perf_counter()
            t0 = local_now
            line0 = req.split(b"\n", 1)[0].decode("ascii", errors="ignore").strip()
            parts = line0.split()
            if len(parts) >= 3 and parts[2].startswith("t0="):
                try:
                    parsed_t0 = float(parts[2][3:])
                    if abs(parsed_t0 - local_now) < 2.0:
                        t0 = parsed_t0
                except ValueError:
                    pass

            gen = tr.gen_times(args.speed)
            app_bytes = 0
            for i, tok in enumerate(tr.tokens):
                _sleep_until(t0 + gen[i])
                frame = f"data: {json.dumps({'i': i, 't': tok.text}, ensure_ascii=False)}\n\n".encode("utf-8")
                conn.sendall(frame)
                app_bytes += len(frame)

            done_frame = f"event: done\ndata: {json.dumps({'n': len(tr.tokens)})}\n\n".encode("utf-8")
            conn.sendall(done_frame)
            app_bytes += len(done_frame)
            srv_stats["app_bytes"] = app_bytes
            srv_stats["retx_packets"] = _try_get_retrans(conn)
            srv_stats["packets_sent"] = len(tr.tokens) + 1 + int(srv_stats["retx_packets"])
    except OSError as exc:
        srv_stats["error"] = str(exc)
    finally:
        srv_sock.close()

    _write_json(args.out, srv_stats)
    return 0


def _run_tcp_client(args: argparse.Namespace) -> int:
    tr = load_trace(args.trace)
    n = len(tr.tokens)
    first_arrival: List[Optional[float]] = [None] * n
    err = None

    cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    cli.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    cli.settimeout(args.timeout_s)
    try:
        cli.connect((args.peer_host, args.peer_port))
        with cli:
            if args.start_mono is not None:
                _sleep_until(float(args.start_mono))
            t0 = time.perf_counter()
            req = f"GET /stream t0={t0:.9f}\r\nHost: local\r\n\r\n".encode("ascii")
            cli.sendall(req)
            buf = b""
            done = False
            while not done:
                chunk = cli.recv(4096)
                now = time.perf_counter()
                if not chunk:
                    break
                buf += chunk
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
                        done = True
                        break
                    if data_str:
                        obj = json.loads(data_str)
                        idx = int(obj["i"])
                        if 0 <= idx < n and first_arrival[idx] is None:
                            first_arrival[idx] = now - t0
    except OSError as exc:
        err = str(exc)

    _write_json(args.out, {"first_arrival": first_arrival, "error": err})
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--role", required=True, choices=["udp-server", "udp-client", "tcp-server", "tcp-client"])
    ap.add_argument("--trace", required=True)
    ap.add_argument("--mode", default="full")
    ap.add_argument("--cc", default="cubic")
    ap.add_argument("--config", default=None)
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--peer-host", default="127.0.0.1")
    ap.add_argument("--peer-port", type=int, default=19000)
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--rtt-ms", type=float, default=50.0)
    ap.add_argument("--timeout-s", type=float, default=45.0)
    ap.add_argument("--session-id", type=int, default=1)
    ap.add_argument("--rto-floor", type=float, default=0.05)
    ap.add_argument("--paced", action="store_true")
    ap.add_argument("--start-mono", type=float, default=None)
    ap.add_argument("--ready-file", default=None)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    if args.role == "udp-client":
        return _run_udp_client(args)
    if args.role == "udp-server":
        return _run_udp_server(args)
    if args.role == "tcp-server":
        return _run_tcp_server(args)
    if args.role == "tcp-client":
        return _run_tcp_client(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
