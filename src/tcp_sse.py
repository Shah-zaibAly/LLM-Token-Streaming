"""Real TCP + Server-Sent Events (SSE) baseline (PDF section 6, steps 2.1-2.2).

Works on both Linux (real CUBIC / BBR + tc netem) and Windows (development /
loopback smoke tests). Standard library only.

Examples
--------
    python src/tcp_sse.py --trace traces/llama3.2-1b_medium_0.json --cc cubic
    python src/tcp_sse.py --trace traces/llama3.2-1b_medium_0.json --cc bbr
"""
from __future__ import annotations

import argparse
import json
import socket
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import metrics as M
from sim import RunResult, TCP_HDR
from tokentrace import Trace, load_trace


def _try_set_cc(sock: socket.socket, cc: str) -> str:
    """Attempt to set TCP_CONGESTION on Linux. Returns actual CC label."""
    if not cc or cc == "default":
        return "default"
    tcp_cong = getattr(socket, "TCP_CONGESTION", None)
    if tcp_cong is None:
        return f"default({cc}-unsupported)"
    try:
        sock.setsockopt(socket.IPPROTO_TCP, tcp_cong, cc.encode("ascii"))
        actual = sock.getsockopt(socket.IPPROTO_TCP, tcp_cong, 32).split(b"\x00", 1)[0]
        return actual.decode("ascii", errors="replace") or cc
    except OSError:
        return f"default({cc}-unavailable)"


def _try_get_retrans(sock: socket.socket) -> int:
    """Best-effort Linux TCP_INFO tcpi_total_retrans reader (returns 0 elsewhere)."""
    tcp_info = getattr(socket, "TCP_INFO", None)
    if tcp_info is None:
        return 0
    try:
        raw = sock.getsockopt(socket.IPPROTO_TCP, tcp_info, 128)
        if len(raw) >= 104:
            # Linux x86_64/arm64 struct tcp_info: tcpi_total_retrans is uint32 at offset 100
            return int(struct.unpack_from("I", raw, 100)[0])
    except OSError:
        pass
    return 0


def _sleep_until(target: float) -> None:
    while True:
        rem = target - time.perf_counter()
        if rem <= 0:
            return
        if rem > 0.002:
            time.sleep(rem - 0.001)
        else:
            time.sleep(0)


def _serve_one(
    srv_sock: socket.socket,
    trace: Trace,
    cc: str,
    speed: float,
    t0_box: List[float],
    ready_evt: threading.Event,
    srv_stats: Dict[str, object],
    timeout_s: float,
) -> None:
    try:
        srv_sock.settimeout(timeout_s)
        conn, _addr = srv_sock.accept()
        with conn:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(timeout_s)
            applied_cc = _try_set_cc(conn, cc)
            srv_stats["cc_applied"] = applied_cc

            # Wait for tiny client request trigger ("GET /stream\n")
            req = b""
            while b"\n" not in req:
                chunk = conn.recv(1024)
                if not chunk:
                    return
                req += chunk

            t0 = t0_box[0] if t0_box else time.perf_counter()
            gen = trace.gen_times(speed)
            app_bytes = 0
            for i, tok in enumerate(trace.tokens):
                _sleep_until(t0 + gen[i])
                frame = f"data: {json.dumps({'i': i, 't': tok.text}, ensure_ascii=False)}\n\n".encode("utf-8")
                conn.sendall(frame)
                app_bytes += len(frame)

            done_frame = f"event: done\ndata: {json.dumps({'n': len(trace.tokens)})}\n\n".encode("utf-8")
            conn.sendall(done_frame)
            app_bytes += len(done_frame)
            srv_stats["app_bytes"] = app_bytes
            srv_stats["retx_packets"] = _try_get_retrans(conn)
            srv_stats["packets_sent"] = len(trace.tokens) + 1 + int(srv_stats["retx_packets"])
    except OSError as exc:
        srv_stats["error"] = str(exc)
    finally:
        ready_evt.set()


def run_tcp_real(
    trace: Trace,
    host: str = "127.0.0.1",
    port: int = 0,
    cc: str = "cubic",
    speed: float = 1.0,
    rtt_ms: float = 50.0,
    timeout_s: float = 30.0,
) -> RunResult:
    """Replay `trace` over a real OS TCP socket (SSE framing) on loopback."""
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv_sock.bind((host, port))
    srv_sock.listen(1)
    bound_port = srv_sock.getsockname()[1]

    t0_box: List[float] = []
    ready_evt = threading.Event()
    srv_stats: Dict[str, object] = {"app_bytes": 0, "retx_packets": 0, "packets_sent": len(trace.tokens) + 1, "cc_applied": cc}

    t = threading.Thread(
        target=_serve_one,
        args=(srv_sock, trace, cc, speed, t0_box, ready_evt, srv_stats, timeout_s),
        daemon=True,
    )
    t.start()

    gen = trace.gen_times(speed)
    n = len(gen)
    first_arrival: List[Optional[float]] = [None] * n

    try:
        cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        cli.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        cli.settimeout(timeout_s)
        cli.connect((host, bound_port))
        with cli:
            t0 = time.perf_counter()
            t0_box.append(t0)
            cli.sendall(b"GET /stream HTTP/1.1\r\nHost: local\r\n\r\n")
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
    finally:
        t.join(timeout=timeout_s)
        srv_sock.close()

    display = M.in_order_times(first_arrival)
    app_bytes = int(srv_stats.get("app_bytes", 0))
    retx = int(srv_stats.get("retx_packets", 0))
    pkts_sent = int(srv_stats.get("packets_sent", n + 1))
    wire_bytes = app_bytes + pkts_sent * TCP_HDR

    log = M.SessionLog(
        request_t=0.0,
        gen_t=list(gen),
        display_t=display,
        bytes_sent=wire_bytes,
        unique_bytes=trace.payload_bytes(),
    )
    ideal = M.ideal_from_trace(gen, rtt_ms / 2000.0)
    extra: Dict[str, float] = {
        "packets": float(pkts_sent),
        "token_entries": float(n + retx),
        "wire_bytes": float(wire_bytes),
        "retx_packets": float(retx),
        "lost_fwd": float(retx),
        "underrun_count": 0.0,
        "underrun_time_s": 0.0,
        "underrun_ratio": 0.0,
    }
    return RunResult(log, ideal, extra, {"cc_applied": [str(srv_stats.get("cc_applied", cc))]})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trace", required=True)
    ap.add_argument("--cc", default="cubic", choices=["cubic", "bbr", "default"])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--rtt-ms", type=float, default=50.0)
    args = ap.parse_args()

    tr = load_trace(args.trace)
    res = run_tcp_real(tr, host=args.host, port=args.port, cc=args.cc, speed=args.speed, rtt_ms=args.rtt_ms)
    m = res.metrics()
    print(json.dumps({
        "protocol": f"tcp_{args.cc}",
        "cc_applied": res.traces["cc_applied"][0],
        "tokens": m["tokens"],
        "delivered_fraction": m["delivered_fraction"],
        "stall_ratio": round(m["stall_ratio"], 6),
        "ttft_ms": round(m["ttft_s"] * 1000.0, 2),
        "jitter_ms": round(m["jitter_ms"], 2),
        "redundancy": round(m["redundancy"], 4),
        "wire_bytes_per_token": round(m["wire_bytes_per_token"], 2),
        "qoe": round(m["qoe"], 5),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
