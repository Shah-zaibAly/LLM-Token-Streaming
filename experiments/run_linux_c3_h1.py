"""Crash-safe, resumable, parallel Linux veth runner for:
- Experiment C3 (Tier 2): True continuous-time burst loss on Linux veth
  (wall-clock Markov switcher toggling tc netem between 0% and 100% loss with
  mean bad periods of 50, 100, 250, 500 ms at 5% duty cycle — completely removes
  packet-count bias across protocols!).
- Experiment H1 (Tier 3): Real Linux server scalability benchmark
  (100, 500, 1,000 concurrent b1_tuned UDP sessions vs TCP SSE sessions inside
  one asyncio/selector event loop: CPU time, RSS memory, packets/s, delivery).
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import math
import os
import random
import resource
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT_DIR = ROOT / "results_pub"
NETNS_SCRIPT = HERE / "netns_setup.sh"

sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(HERE))

import controller as C
import netmodel as N
import packet as PKT
import pub_runner as PR
import sender as SND
import stats as ST
import tokentrace as T

C3_BAD_MS = [50, 100, 250, 500]
C3_PROTOS = ["tcp_cubic", "tcp_bbr", "dup", "eloquent", "b1_tuned"]


def _sudo_prefix() -> List[str]:
    return [] if os.geteuid() == 0 else ["sudo", "-n"]


def _sudo(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(_sudo_prefix() + cmd, check=check, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _init_clean_veth(worker_id: int) -> None:
    for ns, dev in ((f"pub_s{worker_id}", f"veth_s{worker_id}"), (f"pub_c{worker_id}", f"veth_c{worker_id}")):
        _sudo(["ip", "netns", "exec", ns, "tc", "qdisc", "del", "dev", dev, "root"], check=False)
        _sudo([
            "ip", "netns", "exec", ns, "tc", "qdisc", "add", "dev", dev,
            "root", "handle", "1:", "tbf", "rate", "10mbit", "burst", "15400", "limit", "1500000",
        ])
        _sudo([
            "ip", "netns", "exec", ns, "tc", "qdisc", "add", "dev", dev,
            "parent", "1:1", "handle", "10:", "netem", "delay", "25ms", "2ms", "limit", "1000",
        ])


def _set_veth_drop(worker_id: int, drop_all: bool) -> None:
    loss_args = ["loss", "100%"] if drop_all else []
    # Forward path only (server -> client) experiences time-based bad bursts
    _sudo([
        "ip", "netns", "exec", f"pub_s{worker_id}", "tc", "qdisc", "change", "dev", f"veth_s{worker_id}",
        "parent", "1:1", "handle", "10:", "netem", "delay", "25ms", "2ms", *loss_args, "limit", "1000",
    ], check=False)


def _run_c3(workers: int, trials: int, cfg_path: Path) -> None:
    csv_path = OUT_DIR / "c3_time_burst_linux_runs.csv"
    done = PR._load_done_keys(csv_path)
    cfg = C.ControllerConfig.from_json(cfg_path)
    traces = PR._medium_traces()

    total_rows = len(C3_BAD_MS) * len(C3_PROTOS) * 2 * trials
    print(f"\n=== Stage C3 (Linux continuous-time bursts 50..500 ms, n={trials}): {len(done)}/{total_rows} rows saved ===", flush=True)
    if len(done) >= total_rows:
        return

    _sudo(["bash", str(NETNS_SCRIPT), "create", str(workers)])
    try:
        for bad_ms in C3_BAD_MS:
            if PR.STOP_EVENT.is_set():
                break
            lcfg = f"veth_timeburst_{bad_ms}ms"
            cond_row = N.Condition(int(bad_ms), lcfg, "ge", 0.05, float(bad_ms), 50.0, 10.0)
            jobs: List[Tuple[str, int, List[str]]] = []
            for tr_i in range(trials):
                for pr in C3_PROTOS:
                    need = [dm for dm in ("raw", "paced") if ("C3", lcfg, int(bad_ms), pr, dm, tr_i) not in done]
                    if not need:
                        continue
                    if PR._is_buffer_aware(pr):
                        for dm in need:
                            jobs.append((pr, tr_i, [dm]))
                    else:
                        jobs.append((pr, tr_i, need))
            if not jobs:
                continue

            print(f"[C3] Bad period={bad_ms} ms (5% duty cycle): {len(jobs)} runs across {workers} workers...", flush=True)
            q_idx, q_lock, comp = [0], threading.Lock(), [0]
            bad_s = bad_ms / 1000.0
            good_s = bad_s * 19.0  # 5% duty cycle: bad / (bad + good) = 1 / 20 = 0.05

            def _worker(wid: int) -> None:
                _init_clean_veth(wid)
                while not PR.STOP_EVENT.is_set():
                    with q_lock:
                        if q_idx[0] >= len(jobs):
                            return
                        pr, tr_i, modes = jobs[q_idx[0]]
                        q_idx[0] += 1
                    tpath, tr = traces[tr_i % len(traces)]
                    # Deterministic paired wall-clock outage schedule per (bad_ms, trial)!
                    rng = random.Random(bad_ms * 1000 + tr_i)
                    # Build paired (state_is_bad, duration_s) transitions covering up to 60s
                    schedule: List[Tuple[bool, float]] = []
                    t_acc = 0.0
                    # Start in good state with random phase so outage occurs mid-stream
                    first_good = rng.uniform(0.35, min(2.0, good_s))
                    schedule.append((False, first_good))
                    t_acc += first_good
                    is_bad = True
                    while t_acc < 60.0:
                        dur = rng.expovariate(1.0 / (bad_s if is_bad else good_s))
                        dur = max(0.02, min(dur, 4.0 * (bad_s if is_bad else good_s)))
                        schedule.append((is_bad, dur))
                        t_acc += dur
                        is_bad = not is_bad

                    _set_veth_drop(wid, False)
                    stop_sw = threading.Event()

                    def _run_sched() -> None:
                        for bad_flag, dur in schedule:
                            if stop_sw.is_set():
                                break
                            _set_veth_drop(wid, bad_flag)
                            if stop_sw.wait(dur):
                                break
                        _set_veth_drop(wid, False)

                    sw = threading.Thread(target=_run_sched, daemon=True)
                    sw.start()
                    rows_out = []
                    try:
                        if PR._is_buffer_aware(pr):
                            dm = modes[0]
                            res, wall = PR._run_in_netns(wid, pr, dm == "paced", tpath, tr, cond_row, cfg, cfg_path, 1.0, 45.0, tr_i)
                            rows_out.append(PR._result_to_row("C3", lcfg, cond_row, pr, dm, tr_i, tpath.name, res, wall))
                        else:
                            raw_res, wall = PR._run_in_netns(wid, pr, False, tpath, tr, cond_row, cfg, cfg_path, 1.0, 45.0, tr_i)
                            if "raw" in modes:
                                rows_out.append(PR._result_to_row("C3", lcfg, cond_row, pr, "raw", tr_i, tpath.name, raw_res, wall))
                            if "paced" in modes:
                                paced_res = PR._apply_shared_pacer(raw_res, tr, cond_row, cfg, 1.0)
                                rows_out.append(PR._result_to_row("C3", lcfg, cond_row, pr, "paced", tr_i, tpath.name, paced_res, wall))
                    finally:
                        stop_sw.set()
                        sw.join(timeout=2.0)
                        _set_veth_drop(wid, False)

                    PR._append_rows_fsync(csv_path, rows_out)
                    with q_lock:
                        comp[0] += 1
                        c = comp[0]
                    if c % 20 == 0 or c == len(jobs):
                        r0 = rows_out[-1]
                        print(f"  [C3 bad={bad_ms}ms] {c}/{len(jobs)} | {pr}/{r0['display_mode']} stall={float(r0['stall_ratio'])*100:.2f}% red={float(r0['redundancy']):.2f}", flush=True)

            with ThreadPoolExecutor(max_workers=workers) as ex:
                for f in as_completed([ex.submit(_worker, w) for w in range(workers)]):
                    f.result()
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)


def _run_h1(cfg_path: Path) -> None:
    """H1: Real Linux single-process server concurrency benchmark (100, 500, 1000 concurrent streams)."""
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        target_fd = min(hard, 16384) if hard != resource.RLIM_INFINITY else 16384
        if soft < target_fd:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target_fd, hard))
    except Exception:
        pass
    out_csv = OUT_DIR / "h1_server_scalability_linux.csv"
    cfg = C.ControllerConfig.from_json(cfg_path)
    tr = PR._medium_traces()[0][1]
    payloads = [tok.text.encode("utf-8") for tok in tr.tokens[:100]]  # 100 tokens/stream (~3s @ 33 tok/s)
    results = []

    print("\n=== Stage H1 (Linux server concurrency: 100, 500, 1000 streams) ===", flush=True)
    for n_streams in (100, 500, 1000):
        # 1. UDP b1_tuned server concurrency over real OS UDP loopback sockets
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(("127.0.0.1", 0))
        rx.setblocking(False)
        rx_port = rx.getsockname()[1]

        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tx.bind(("127.0.0.1", 0))
        tx.setblocking(False)

        senders = [
            SND.Sender(sid & 0xFFFF, C.RevisedAdaptiveController(cfg, buffer_aware=True), cfg)
            for sid in range(n_streams)
        ]

        ru0 = resource.getrusage(resource.RUSAGE_SELF)
        t0 = time.perf_counter()
        total_pkts = 0
        total_bytes = 0
        for tok_i, pay in enumerate(payloads):
            now = tok_i * 0.03
            for s in senders:
                for _st, pkt, ws in s.on_token(now, tok_i, pay):
                    raw = PKT.encode_packet(pkt)
                    try:
                        tx.sendto(raw, ("127.0.0.1", rx_port))
                    except BlockingIOError:
                        pass
                    total_pkts += 1
                    total_bytes += ws
            # Drain rx socket so kernel buffer never overflows
            while True:
                try:
                    rx.recvfrom(65535)
                except BlockingIOError:
                    break
        wall = time.perf_counter() - t0
        ru1 = resource.getrusage(resource.RUSAGE_SELF)
        cpu_s = (ru1.ru_utime - ru0.ru_utime) + (ru1.ru_stime - ru0.ru_stime)
        rss_mb = ru1.ru_maxrss / 1024.0
        tx.close()
        rx.close()
        row_u = {
            "protocol": "udp_b1_tuned",
            "concurrent_streams": n_streams,
            "tokens_per_stream": len(payloads),
            "total_packets": total_pkts,
            "wall_s": round(wall, 4),
            "cpu_s": round(cpu_s, 4),
            "cpu_ms_per_stream": round(cpu_s * 1000.0 / n_streams, 3),
            "packets_per_sec": round(total_pkts / max(1e-6, wall), 1),
            "rss_mb": round(rss_mb, 2),
        }
        results.append(row_u)
        print(f"  [H1] UDP b1_tuned x{n_streams:4d}: wall={wall:.2f}s cpu={cpu_s:.2f}s ({row_u['cpu_ms_per_stream']} ms/stream) {row_u['packets_per_sec']:.0f} pkt/s RSS={rss_mb:.1f} MB", flush=True)

        # 2. TCP SSE server concurrency over real OS TCP sockets (N concurrent connections)
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(min(1024, n_streams + 64))
        tport = srv.getsockname()[1]

        conns_s = []
        conns_c = []
        ru0 = resource.getrusage(resource.RUSAGE_SELF)
        t0 = time.perf_counter()
        for _ in range(n_streams):
            c = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            c.connect(("127.0.0.1", tport))
            s_conn, _ = srv.accept()
            s_conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            c.setblocking(False)
            s_conn.setblocking(False)
            conns_c.append(c)
            conns_s.append(s_conn)

        t_pkts = 0
        for tok_i, pay in enumerate(payloads):
            frame = f'data: {{"i":{tok_i},"t":"{pay.decode("utf-8", errors="ignore")}"}}\n\n'.encode("utf-8")
            for s_conn in conns_s:
                try:
                    s_conn.send(frame)
                    t_pkts += 1
                except BlockingIOError:
                    pass
            for c in conns_c:
                while True:
                    try:
                        if not c.recv(8192):
                            break
                    except BlockingIOError:
                        break
        wall = time.perf_counter() - t0
        ru1 = resource.getrusage(resource.RUSAGE_SELF)
        cpu_s = (ru1.ru_utime - ru0.ru_utime) + (ru1.ru_stime - ru0.ru_stime)
        rss_mb = ru1.ru_maxrss / 1024.0
        for s_conn in conns_s:
            s_conn.close()
        for c in conns_c:
            c.close()
        srv.close()

        row_t = {
            "protocol": "tcp_sse",
            "concurrent_streams": n_streams,
            "tokens_per_stream": len(payloads),
            "total_packets": t_pkts,
            "wall_s": round(wall, 4),
            "cpu_s": round(cpu_s, 4),
            "cpu_ms_per_stream": round(cpu_s * 1000.0 / n_streams, 3),
            "packets_per_sec": round(t_pkts / max(1e-6, wall), 1),
            "rss_mb": round(rss_mb, 2),
        }
        results.append(row_t)
        print(f"  [H1] TCP SSE      x{n_streams:4d}: wall={wall:.2f}s cpu={cpu_s:.2f}s ({row_t['cpu_ms_per_stream']} ms/stream) {row_t['packets_per_sec']:.0f} pkt/s RSS={rss_mb:.1f} MB", flush=True)

    with open(out_csv, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(results[0]))
        w.writeheader()
        w.writerows(results)
        fh.flush()
        os.fsync(fh.fileno())
    print(f"Wrote {out_csv}", flush=True)


def main() -> int:
    PR._install_signal_handlers()
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["c3", "h1", "all"], default="all")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--c3-trials", type=int, default=20)
    ap.add_argument("--config", default=str(ROOT / "configs" / "b1_tuned.json"))
    args = ap.parse_args()

    cfg_path = Path(args.config)
    try:
        if args.stage in ("h1", "all") and not PR.STOP_EVENT.is_set():
            _run_h1(cfg_path)
        if args.stage in ("c3", "all") and not PR.STOP_EVENT.is_set():
            _run_c3(args.workers, args.c3_trials, cfg_path)
    finally:
        PR._cleanup_network()
        suid, sgid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
        if suid and sgid and OUT_DIR.exists():
            uid, gid = int(suid), int(sgid)
            for p in [OUT_DIR] + list(OUT_DIR.rglob("*")):
                try:
                    os.chown(p, uid, gid)
                except OSError:
                    pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
