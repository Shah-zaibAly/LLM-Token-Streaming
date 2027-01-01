"""Crash-safe, resumable, parallel Linux veth runner for Tier 2 Kernel Dynamics:
- Stage c2: Real Linux RTT sweep (10, 20, 50, 100, 200, 300, 400 ms at 5% GE burst-4 loss)
- Stage b3: Real Linux changing network state (live `tc qdisc change` cycling 0% -> 5% -> 15% -> 0%
            every 1s and 3s during active token streams)
- Stage c4: Real Linux Bandwidth (0.25, 0.5, 1, 5, 20 Mbps) x Queue (1 BDP, 8 BDP) x {fifo, fq_codel}

Every trial is flushed + fsync'd row-by-row under results_pub/.
"""
from __future__ import annotations

import argparse
import csv
import math
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT_DIR = ROOT / "results_pub"
NETNS_SCRIPT = HERE / "netns_setup.sh"

sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(HERE))

import controller as C
import netmodel as N
import pub_runner as PR
import stats as ST

C2_RTTS = [10, 20, 50, 100, 200, 300, 400]
C2_PROTOS = ["tcp_cubic", "tcp_bbr", "dup", "b1_tuned"]

B3_DWELLS = [1.0, 3.0]
B3_PROTOS = ["tcp_cubic", "tcp_bbr", "dup", "eloquent", "b1_tuned"]

C4_BWS = [0.25, 0.5, 1.0, 5.0, 20.0]
C4_QDISCS = ["fifo", "fq_codel"]
C4_BDPS = [1.0, 8.0]
C4_PROTOS = ["tcp_cubic", "tcp_bbr", "dup", "b1_tuned"]


def _sudo_prefix() -> List[str]:
    return [] if os.geteuid() == 0 else ["sudo", "-n"]


def _sudo(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(_sudo_prefix() + cmd, check=check, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _apply_custom_veth(
    worker_id: int,
    rtt_ms: float,
    bw_mbps: float,
    loss_pct: float,
    burst: float = 4.0,
    qdisc: str = "fifo",
    queue_pkts: int = 1000,
) -> None:
    delay_ms = max(0.5, rtt_ms / 2.0)
    jitter_ms = min(2.0, delay_ms * 0.2)
    limit_bytes = max(20000, int(queue_pkts * 1500))
    if loss_pct <= 0.0:
        loss_args: List[str] = []
    elif burst <= 1.0:
        loss_args = ["loss", "random", f"{loss_pct:.4f}%"]
    else:
        r_pct = 100.0 / burst
        pgb_pct = loss_pct * r_pct / max(1e-6, 100.0 - loss_pct)
        loss_args = ["loss", "gemodel", f"{pgb_pct:.6f}%", f"{r_pct:.6f}%", "100%", "0%"]

    for ns, dev in ((f"pub_s{worker_id}", f"veth_s{worker_id}"), (f"pub_c{worker_id}", f"veth_c{worker_id}")):
        _sudo(["ip", "netns", "exec", ns, "tc", "qdisc", "del", "dev", dev, "root"], check=False)
        _sudo([
            "ip", "netns", "exec", ns, "tc", "qdisc", "add", "dev", dev,
            "root", "handle", "1:", "tbf", "rate", f"{bw_mbps:g}mbit", "burst", "15400", "limit", str(limit_bytes),
        ])
        _sudo([
            "ip", "netns", "exec", ns, "tc", "qdisc", "add", "dev", dev,
            "parent", "1:1", "handle", "10:", "netem", "delay", f"{delay_ms:g}ms", f"{jitter_ms:g}ms",
            *loss_args, "limit", str(max(20, queue_pkts)),
        ])
        if qdisc == "fq_codel":
            _sudo([
                "ip", "netns", "exec", ns, "tc", "qdisc", "add", "dev", dev,
                "parent", "10:1", "handle", "20:", "fq_codel", "limit", str(max(20, queue_pkts)),
            ])


def _run_c2(workers: int, trials: int, cfg_path: Path) -> None:
    csv_path = OUT_DIR / "c2_rtt_sweep_linux_runs.csv"
    done = PR._load_done_keys(csv_path)
    cfg = C.ControllerConfig.from_json(cfg_path)
    traces = PR._medium_traces()

    total_rows = len(C2_RTTS) * len(C2_PROTOS) * 2 * trials
    print(f"\n=== Stage C2 (Linux RTT sweep 10..400 ms, n={trials}): {len(done)}/{total_rows} rows saved ===", flush=True)
    if len(done) >= total_rows:
        return

    _sudo(["bash", str(NETNS_SCRIPT), "create", str(workers)])
    try:
        for rtt_ms in C2_RTTS:
            if PR.STOP_EVENT.is_set():
                break
            lcfg = f"veth_tbf_rtt{rtt_ms}"
            cond = N.Condition(0, f"rtt_{rtt_ms}", "ge", 0.05, 4.0, float(rtt_ms), 10.0)
            jobs: List[Tuple[str, int, List[str]]] = []
            for tr_i in range(trials):
                for pr in C2_PROTOS:
                    need = [dm for dm in ("raw", "paced") if ("C2", lcfg, int(rtt_ms), pr, dm, tr_i) not in done]
                    if not need:
                        continue
                    if PR._is_buffer_aware(pr):
                        for dm in need:
                            jobs.append((pr, tr_i, [dm]))
                    else:
                        jobs.append((pr, tr_i, need))
            if not jobs:
                continue

            for w in range(workers):
                _apply_custom_veth(w, float(rtt_ms), 10.0, 5.0, burst=4.0, qdisc="fifo", queue_pkts=1000)
            print(f"[C2] RTT={rtt_ms} ms: {len(jobs)} socket runs across {workers} workers...", flush=True)

            q_idx, q_lock, comp = [0], threading.Lock(), [0]
            t0_c = time.perf_counter()

            def _worker(wid: int) -> None:
                while not PR.STOP_EVENT.is_set():
                    with q_lock:
                        if q_idx[0] >= len(jobs):
                            return
                        pr, tr_i, modes = jobs[q_idx[0]]
                        q_idx[0] += 1
                    tpath, tr = traces[tr_i % len(traces)]
                    rows_out = []
                    # Tag cond.id = rtt_ms in CSV so keys are unique per RTT
                    cond_row = N.Condition(int(rtt_ms), f"rtt_{rtt_ms}", "ge", 0.05, 4.0, float(rtt_ms), 10.0)
                    if PR._is_buffer_aware(pr):
                        dm = modes[0]
                        res, wall = PR._run_in_netns(wid, pr, dm == "paced", tpath, tr, cond_row, cfg, cfg_path, 1.0, 55.0, tr_i)
                        rows_out.append(PR._result_to_row("C2", lcfg, cond_row, pr, dm, tr_i, tpath.name, res, wall))
                    else:
                        raw_res, wall = PR._run_in_netns(wid, pr, False, tpath, tr, cond_row, cfg, cfg_path, 1.0, 55.0, tr_i)
                        if "raw" in modes:
                            rows_out.append(PR._result_to_row("C2", lcfg, cond_row, pr, "raw", tr_i, tpath.name, raw_res, wall))
                        if "paced" in modes:
                            paced_res = PR._apply_shared_pacer(raw_res, tr, cond_row, cfg, 1.0)
                            rows_out.append(PR._result_to_row("C2", lcfg, cond_row, pr, "paced", tr_i, tpath.name, paced_res, wall))
                    PR._append_rows_fsync(csv_path, rows_out)
                    with q_lock:
                        comp[0] += 1
                        c = comp[0]
                    if c % 20 == 0 or c == len(jobs):
                        r0 = rows_out[-1]
                        print(f"  [C2 rtt={rtt_ms}] {c}/{len(jobs)} ({time.perf_counter()-t0_c:.0f}s) | {pr}/{r0['display_mode']} stall={float(r0['stall_ratio'])*100:.2f}% red={float(r0['redundancy']):.2f}", flush=True)

            with ThreadPoolExecutor(max_workers=workers) as ex:
                for f in as_completed([ex.submit(_worker, w) for w in range(workers)]):
                    f.result()
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)


def _run_b3(workers: int, trials: int, cfg_path: Path) -> None:
    """B3: Live dynamic tc netem change cycling 0% -> 5% -> 15% -> 0% every dwell_s during stream."""
    csv_path = OUT_DIR / "b3_changing_state_linux_runs.csv"
    done = PR._load_done_keys(csv_path)
    cfg = C.ControllerConfig.from_json(cfg_path)
    traces = PR._medium_traces()

    total_rows = len(B3_DWELLS) * len(B3_PROTOS) * 2 * trials
    print(f"\n=== Stage B3 (Linux changing network state 0->5->15%, n={trials}): {len(done)}/{total_rows} rows saved ===", flush=True)
    if len(done) >= total_rows:
        return

    _sudo(["bash", str(NETNS_SCRIPT), "create", str(workers)])
    try:
        for dwell_s in B3_DWELLS:
            if PR.STOP_EVENT.is_set():
                break
            lcfg = f"veth_dyn_dwell{int(dwell_s)}s"
            cid_tag = int(dwell_s * 10)
            cond_row = N.Condition(cid_tag, f"dyn_{dwell_s:g}s", "ge", 0.05, 4.0, 50.0, 10.0)
            jobs: List[Tuple[str, int, List[str]]] = []
            for tr_i in range(trials):
                for pr in B3_PROTOS:
                    need = [dm for dm in ("raw", "paced") if ("B3", lcfg, cid_tag, pr, dm, tr_i) not in done]
                    if not need:
                        continue
                    if PR._is_buffer_aware(pr):
                        for dm in need:
                            jobs.append((pr, tr_i, [dm]))
                    else:
                        jobs.append((pr, tr_i, need))
            if not jobs:
                continue

            print(f"[B3] Dwell={dwell_s:g}s (0%->5%->15%->0%): {len(jobs)} runs across {workers} workers...", flush=True)
            q_idx, q_lock, comp = [0], threading.Lock(), [0]

            def _worker(wid: int) -> None:
                states = [0.0, 5.0, 15.0, 0.0]
                while not PR.STOP_EVENT.is_set():
                    with q_lock:
                        if q_idx[0] >= len(jobs):
                            return
                        pr, tr_i, modes = jobs[q_idx[0]]
                        q_idx[0] += 1
                    tpath, tr = traces[tr_i % len(traces)]
                    # Use ~0.5x speed (~6.5s stream) so 1s and 3s dwell transitions occur mid-stream
                    speed = 0.5
                    _apply_custom_veth(wid, 50.0, 10.0, states[0], burst=4.0, qdisc="fifo", queue_pkts=1000)
                    stop_switcher = threading.Event()

                    def _switcher() -> None:
                        step = 1
                        while not stop_switcher.wait(dwell_s):
                            loss_p = states[step % len(states)]
                            for ns, dev in ((f"pub_s{wid}", f"veth_s{wid}"), (f"pub_c{wid}", f"veth_c{wid}")):
                                if loss_p <= 0.0:
                                    _sudo(["ip", "netns", "exec", ns, "tc", "qdisc", "change", "dev", dev, "parent", "1:1", "handle", "10:", "netem", "delay", "25ms", "2ms", "limit", "1000"], check=False)
                                else:
                                    r_pct = 25.0
                                    pgb_pct = loss_p * r_pct / (100.0 - loss_p)
                                    _sudo(["ip", "netns", "exec", ns, "tc", "qdisc", "change", "dev", dev, "parent", "1:1", "handle", "10:", "netem", "delay", "25ms", "2ms", "loss", "gemodel", f"{pgb_pct:.6f}%", f"{r_pct:.6f}%", "100%", "0%", "limit", "1000"], check=False)
                            step += 1

                    sw_th = threading.Thread(target=_switcher, daemon=True)
                    sw_th.start()
                    rows_out = []
                    try:
                        if PR._is_buffer_aware(pr):
                            dm = modes[0]
                            res, wall = PR._run_in_netns(wid, pr, dm == "paced", tpath, tr, cond_row, cfg, cfg_path, speed, 55.0, tr_i)
                            rows_out.append(PR._result_to_row("B3", lcfg, cond_row, pr, dm, tr_i, tpath.name, res, wall))
                        else:
                            raw_res, wall = PR._run_in_netns(wid, pr, False, tpath, tr, cond_row, cfg, cfg_path, speed, 55.0, tr_i)
                            if "raw" in modes:
                                rows_out.append(PR._result_to_row("B3", lcfg, cond_row, pr, "raw", tr_i, tpath.name, raw_res, wall))
                            if "paced" in modes:
                                paced_res = PR._apply_shared_pacer(raw_res, tr, cond_row, cfg, speed)
                                rows_out.append(PR._result_to_row("B3", lcfg, cond_row, pr, "paced", tr_i, tpath.name, paced_res, wall))
                    finally:
                        stop_switcher.set()
                        sw_th.join(timeout=2.0)

                    PR._append_rows_fsync(csv_path, rows_out)
                    with q_lock:
                        comp[0] += 1
                        c = comp[0]
                    if c % 15 == 0 or c == len(jobs):
                        r0 = rows_out[-1]
                        print(f"  [B3 dwell={dwell_s:g}s] {c}/{len(jobs)} | {pr}/{r0['display_mode']} stall={float(r0['stall_ratio'])*100:.2f}% red={float(r0['redundancy']):.2f}", flush=True)

            with ThreadPoolExecutor(max_workers=workers) as ex:
                for f in as_completed([ex.submit(_worker, w) for w in range(workers)]):
                    f.result()
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)


def _run_c4(workers: int, trials: int, cfg_path: Path) -> None:
    """C4: Bandwidth (0.25..20 Mbps) x Queue (1, 8 BDP) x {fifo, fq_codel} on Linux veth."""
    csv_path = OUT_DIR / "c4_bw_queue_linux_runs.csv"
    done = PR._load_done_keys(csv_path)
    cfg = C.ControllerConfig.from_json(cfg_path)
    traces = PR._medium_traces()

    total_rows = len(C4_BWS) * len(C4_QDISCS) * len(C4_BDPS) * len(C4_PROTOS) * 2 * trials
    print(f"\n=== Stage C4 (Linux BW x Queue x qdisc, n={trials}): {len(done)}/{total_rows} rows saved ===", flush=True)
    if len(done) >= total_rows:
        return

    _sudo(["bash", str(NETNS_SCRIPT), "create", str(workers)])
    try:
        for bw in C4_BWS:
            for qd in C4_QDISCS:
                for bdp_m in C4_BDPS:
                    if PR.STOP_EVENT.is_set():
                        break
                    # BDP in 1500B packets at 50ms RTT (minimum 12 pkts so TCP handshake fits)
                    bdp_pkts = max(12, int(round((bw * 1e6 * 0.050 / 8.0) / 1500.0 * bdp_m)))
                    lcfg = f"veth_{bw:g}M_{qd}_bdp{int(bdp_m)}_q{bdp_pkts}"
                    cid_tag = int(round(bw * 100))
                    cond_row = N.Condition(cid_tag, lcfg, "ge", 0.05, 4.0, 50.0, bw)
                    jobs: List[Tuple[str, int, List[str]]] = []
                    for tr_i in range(trials):
                        for pr in C4_PROTOS:
                            need = [dm for dm in ("raw", "paced") if ("C4", lcfg, cid_tag, pr, dm, tr_i) not in done]
                            if not need:
                                continue
                            if PR._is_buffer_aware(pr):
                                for dm in need:
                                    jobs.append((pr, tr_i, [dm]))
                            else:
                                jobs.append((pr, tr_i, need))
                    if not jobs:
                        continue
                    for w in range(workers):
                        _apply_custom_veth(w, 50.0, bw, 5.0, burst=4.0, qdisc=qd, queue_pkts=bdp_pkts)
                    print(f"[C4] {lcfg}: {len(jobs)} runs...", flush=True)
                    q_idx, q_lock, comp = [0], threading.Lock(), [0]

                    def _worker(wid: int) -> None:
                        while not PR.STOP_EVENT.is_set():
                            with q_lock:
                                if q_idx[0] >= len(jobs):
                                    return
                                pr, tr_i, modes = jobs[q_idx[0]]
                                q_idx[0] += 1
                            tpath, tr = traces[tr_i % len(traces)]
                            rows_out = []
                            if PR._is_buffer_aware(pr):
                                dm = modes[0]
                                res, wall = PR._run_in_netns(wid, pr, dm == "paced", tpath, tr, cond_row, cfg, cfg_path, 1.0, 50.0, tr_i)
                                rows_out.append(PR._result_to_row("C4", lcfg, cond_row, pr, dm, tr_i, tpath.name, res, wall))
                            else:
                                raw_res, wall = PR._run_in_netns(wid, pr, False, tpath, tr, cond_row, cfg, cfg_path, 1.0, 50.0, tr_i)
                                if "raw" in modes:
                                    rows_out.append(PR._result_to_row("C4", lcfg, cond_row, pr, "raw", tr_i, tpath.name, raw_res, wall))
                                if "paced" in modes:
                                    paced_res = PR._apply_shared_pacer(raw_res, tr, cond_row, cfg, 1.0)
                                    rows_out.append(PR._result_to_row("C4", lcfg, cond_row, pr, "paced", tr_i, tpath.name, paced_res, wall))
                            PR._append_rows_fsync(csv_path, rows_out)
                            with q_lock:
                                comp[0] += 1

                    with ThreadPoolExecutor(max_workers=workers) as ex:
                        for f in as_completed([ex.submit(_worker, w) for w in range(workers)]):
                            f.result()
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)


def main() -> int:
    PR._install_signal_handlers()
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["c2", "b3", "c4", "all"], default="all")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--c2-trials", type=int, default=20)
    ap.add_argument("--b3-trials", type=int, default=15)
    ap.add_argument("--c4-trials", type=int, default=10)
    ap.add_argument("--config", default=str(ROOT / "configs" / "b1_tuned.json"))
    args = ap.parse_args()

    cfg_path = Path(args.config)
    try:
        if args.stage in ("c2", "all") and not PR.STOP_EVENT.is_set():
            _run_c2(args.workers, args.c2_trials, cfg_path)
        if args.stage in ("b3", "all") and not PR.STOP_EVENT.is_set():
            _run_b3(args.workers, args.b3_trials, cfg_path)
        if args.stage in ("c4", "all") and not PR.STOP_EVENT.is_set():
            _run_c4(args.workers, args.c4_trials, cfg_path)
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
