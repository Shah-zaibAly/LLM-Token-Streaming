"""Real OS UDP socket driver reusing the exact shared Sender/Receiver logic (PDF section 4.2).

Works on both Linux (with `tc netem` on `lo` or veth) and Windows (smoke tests).
Standard library only.

Examples
--------
    python src/realrun.py --trace traces/llama3.2-1b_medium_0.json --mode full --config configs/tuned_controller.json
"""
from __future__ import annotations

import argparse
import json
import selectors
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

import controller as C
import metrics as M
from netmodel import UDP_IP_OVERHEAD
from packet import DonePacket, FeedbackPacket, decode_packet, encode_packet
from receiver import Receiver
from sender import Sender
from sim import RunResult, _make_v2_controller_and_pacing
from tokentrace import Trace, load_trace


def _receiver_loop(
    rx_sock: socket.socket,
    receiver: Receiver,
    t0: float,
    stop_evt: threading.Event,
    timeout_s: float,
    rx_stats: Dict[str, object],
) -> None:
    sel = selectors.DefaultSelector()
    sel.register(rx_sock, selectors.EVENT_READ)
    sender_addr: Optional[Tuple[str, int]] = None
    last_activity = time.perf_counter()
    try:
        while True:
            now_mono = time.perf_counter()
            now_rel = now_mono - t0
            if receiver._is_complete():
                break
            if now_rel > timeout_s:
                break
            draining_paced = (
                receiver.paced
                and receiver.done_total is not None
                and receiver.cum_ack >= receiver.done_total
                and receiver.next_display_idx < receiver.done_total
            )
            if stop_evt.is_set() and not draining_paced and (now_mono - last_activity) > 0.35:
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
                    except ConnectionResetError:
                        # Windows raises WSAECONNRESET (10054) on UDP ICMP Port Unreachable
                        break
                    except OSError as exc:
                        if getattr(exc, "winerror", None) == 10054:
                            break
                        return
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


def _sender_loop(
    tx_sock: socket.socket,
    rx_addr: Tuple[str, int],
    sender: Sender,
    gen: List[float],
    payloads: List[bytes],
    t0: float,
    timeout_s: float,
    tx_stats: Dict[str, object],
) -> None:
    sel = selectors.DefaultSelector()
    sel.register(tx_sock, selectors.EVENT_READ)
    n = len(gen)
    next_tok = 0
    deferred: List[Tuple[float, bytes]] = []
    done_sent = 0
    next_done_t: Optional[float] = None
    max_done_retries = 10

    def enqueue_emitted(now_rel: float, emitted) -> None:
        for send_t, pkt, _ws in emitted:
            raw = encode_packet(pkt)
            if send_t <= now_rel + 1e-4:
                try:
                    tx_sock.sendto(raw, rx_addr)
                except OSError:
                    pass
            else:
                deferred.append((send_t, raw))
                deferred.sort(key=lambda x: x[0])

    try:
        while True:
            now_rel = time.perf_counter() - t0
            if now_rel > timeout_s:
                break

            # 1. Flush due deferred token-bucket packets
            while deferred and deferred[0][0] <= now_rel + 1e-4:
                _st, raw = deferred.pop(0)
                try:
                    tx_sock.sendto(raw, rx_addr)
                except OSError:
                    pass

            # 2. Emit tokens whose generation time has arrived
            while next_tok < n and gen[next_tok] <= now_rel + 1e-4:
                emitted = sender.on_token(now_rel, next_tok, payloads[next_tok])
                enqueue_emitted(now_rel, emitted)
                next_tok += 1
                if next_tok == n:
                    next_done_t = now_rel + 0.001

            # 3. Send DONE (and retries until cum_ack >= n)
            if next_tok == n:
                if sender.cum_ack >= n and not deferred:
                    # Send one final DONE to make sure receiver knows total count
                    done_raw = encode_packet(DonePacket(sender.session_id, n))
                    try:
                        tx_sock.sendto(done_raw, rx_addr)
                    except OSError:
                        pass
                    break
                if next_done_t is not None and now_rel >= next_done_t and done_sent < max_done_retries:
                    done_raw = encode_packet(DonePacket(sender.session_id, n))
                    try:
                        tx_sock.sendto(done_raw, rx_addr)
                    except OSError:
                        pass
                    done_sent += 1
                    next_done_t = now_rel + 0.1

            # 4. Handle RTO timeout
            rto_dl = sender.next_timeout()
            if rto_dl is not None and now_rel >= rto_dl:
                emitted = sender.on_timeout(now_rel)
                enqueue_emitted(now_rel, emitted)

            # 5. Compute short wait until next event or incoming feedback
            cands = [now_rel + 0.005]
            if next_tok < n:
                cands.append(gen[next_tok])
            if deferred:
                cands.append(deferred[0][0])
            rto_dl = sender.next_timeout()
            if rto_dl is not None:
                cands.append(rto_dl)
            if next_done_t is not None and sender.cum_ack < n:
                cands.append(next_done_t)
            wait = max(0.0, min(cands) - now_rel)

            events = sel.select(timeout=wait)
            if events:
                now_rel = time.perf_counter() - t0
                while True:
                    try:
                        raw, _addr = tx_sock.recvfrom(65535)
                    except BlockingIOError:
                        break
                    except ConnectionResetError:
                        # Windows raises WSAECONNRESET (10054) on UDP ICMP Port Unreachable
                        break
                    except OSError as exc:
                        if getattr(exc, "winerror", None) == 10054:
                            break
                        return
                    try:
                        pkt = decode_packet(raw)
                    except ValueError:
                        continue
                    if isinstance(pkt, FeedbackPacket):
                        sender.on_feedback(now_rel, pkt)
    except Exception as exc:
        tx_stats["error"] = str(exc)
    finally:
        sel.close()


def run_udp_real(
    trace: Trace,
    mode: str,
    cfg: Optional[C.ControllerConfig] = None,
    host: str = "127.0.0.1",
    port: int = 0,
    speed: float = 1.0,
    rtt_ms: float = 50.0,
    timeout_s: float = 30.0,
    session_id: int = 1,
    rto_floor: float = 0.05,
    paced: Optional[bool] = None,
) -> RunResult:
    """Replay `trace` over real OS UDP sockets using shared Sender/Receiver."""
    cfg = cfg or C.ControllerConfig()
    controller, is_paced = _make_v2_controller_and_pacing(mode, cfg, paced_override=paced)
    gen = trace.gen_times(speed)
    n = len(gen)
    payloads = [tok.text.encode("utf-8") for tok in trace.tokens]

    trace_rate = trace.mean_rate_tps() * speed
    display_rate = max(1.0, cfg.display_rate_ratio * trace_rate) if trace_rate > 0 else 20.0

    sender = Sender(session_id & 0xFFFF, controller, cfg, rto_floor=rto_floor)
    receiver = Receiver(
        session_id & 0xFFFF,
        cfg,
        paced=is_paced,
        display_rate_tps=display_rate if is_paced else None,
        rtt_hint_ms=rtt_ms,
    )

    rx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx_sock.bind((host, port))
    rx_sock.setblocking(False)
    rx_port = rx_sock.getsockname()[1]

    tx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    tx_sock.bind((host, 0))
    tx_sock.setblocking(False)

    t0 = time.perf_counter()
    stop_evt = threading.Event()
    rx_stats: Dict[str, object] = {}
    tx_stats: Dict[str, object] = {}

    rx_thread = threading.Thread(
        target=_receiver_loop,
        args=(rx_sock, receiver, t0, stop_evt, timeout_s, rx_stats),
        daemon=True,
    )
    rx_thread.start()

    try:
        _sender_loop(tx_sock, (host, rx_port), sender, gen, payloads, t0, timeout_s, tx_stats)
    finally:
        stop_evt.set()
        rx_thread.join(timeout=max(5.0, timeout_s))
        tx_sock.close()
        rx_sock.close()

    display = receiver.get_display_times(n)
    log = M.SessionLog(
        request_t=0.0,
        gen_t=list(gen),
        display_t=display,
        bytes_sent=int(sender.stats["wire_bytes"]),
        unique_bytes=trace.payload_bytes(),
    )
    lag = rtt_ms / 2000.0
    ideal = M.ideal_from_trace(gen, lag)
    mean_k = sum(e.chosen_k for e in sender.k_log) / len(sender.k_log) if sender.k_log else 0.0
    extra: Dict[str, float] = {
        "packets": float(sender.stats["packets"]),
        "token_entries": float(sender.stats["token_entries"]),
        "wire_bytes": float(sender.stats["wire_bytes"]),
        "retx_packets": float(sender.stats["retx_packets"]),
        "redundancy_dropped_by_bucket": float(sender.stats["redundancy_dropped_by_bucket"]),
        "feedbacks_sent": float(receiver.feedbacks_sent),
        "prebuf_chosen_ms": float(receiver.prebuf_chosen_ms) if is_paced else 0.0,
        "peak_buffer_ms": float(receiver.peak_buffer_ms) if is_paced else 0.0,
        "mean_k": float(mean_k),
    }
    if is_paced:
        pm = M.compute_paced_metrics(
            log,
            display_rate,
            lag,
            underrun_count=receiver.underrun_count,
            underrun_time_s=receiver.underrun_time_s,
        )
        extra.update(pm)
    else:
        extra["underrun_count"] = 0.0
        extra["underrun_time_s"] = 0.0
        extra["underrun_ratio"] = 0.0
        extra["qoe_paced"] = M.qoe(display, M.ideal_from_speed(0.0, gen[0] + lag, display_rate, n))

    traces = {
        "k_log": sender.k_log,
        "buffer_trace": receiver.buffer_trace,
    }
    return RunResult(log, ideal, extra, traces)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trace", required=True)
    ap.add_argument("--mode", default="full", choices=["eloquent", "fixed2", "fixed4", "fixed8", "dup", "adaptive_only", "pacing_only", "full"])
    ap.add_argument("--config", default=None)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--rtt-ms", type=float, default=50.0)
    ap.add_argument("--timeout-s", type=float, default=30.0)
    args = ap.parse_args()

    cfg = C.ControllerConfig.from_json(args.config) if args.config else C.ControllerConfig()
    tr = load_trace(args.trace)
    res = run_udp_real(tr, args.mode, cfg=cfg, host=args.host, port=args.port, speed=args.speed, rtt_ms=args.rtt_ms, timeout_s=args.timeout_s)
    m = res.metrics()
    print(json.dumps({
        "protocol": args.mode,
        "tokens": m["tokens"],
        "delivered_fraction": m["delivered_fraction"],
        "stall_ratio": round(m["stall_ratio"], 6),
        "underrun_ratio": round(m.get("underrun_ratio", 0.0), 6),
        "ttft_ms": round(m["ttft_s"] * 1000.0, 2),
        "jitter_ms": round(m["jitter_ms"], 2),
        "redundancy": round(m["redundancy"], 4),
        "wire_bytes_per_token": round(m["wire_bytes_per_token"], 2),
        "qoe": round(m["qoe"], 5),
        "qoe_paced": round(m.get("qoe_paced", 0.0), 5),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
