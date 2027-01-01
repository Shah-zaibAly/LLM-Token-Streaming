"""Crash-safe, resumable, parallel Linux veth runner for Tier 2 Kernel Experiments:
- Stage a5: Full fixed-k sweep (k = 0..9) on Linux (Conds #6, #10, raw & paced) -> Pareto frontier
- Stage a6: Tuned Linux TCP baseline (thin-stream linear timeouts, rto_min=50ms, RACK/TLP on/off)
            isolated inside pub_s* network namespaces so host sysctls are never modified
- Stage a9: Remaining 5 conditions (#2, #3, #5, #8, #9) on Linux for complete 11-condition parity

Every trial is flushed + fsync'd row-by-row to results_pub/.
"""
from __future__ import annotations

import argparse
import csv
import os
import signal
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
import tokentrace as T

A5_CONDS = [6, 10]
A5_PROTOS = [f"fixed{k}" for k in range(10)]

A6_CONDS = [6, 7, 10]
# (label, base_proto, thin_linear, tcp_recovery, rto_min_ms)
A6_PROFILES: List[Tuple[str, str, int, int, int]] = [
    ("tcp_cubic_default", "tcp_cubic", 0, 1, 200),
    ("tcp_cubic_tuned", "tcp_cubic", 1, 1, 50),
    ("tcp_cubic_no_rack", "tcp_cubic", 0, 0, 200),
    ("tcp_bbr_tuned", "tcp_bbr", 1, 1, 50),
]

A9_CONDS = [2, 3, 5, 8, 9]
A9_PROTOS = ["tcp_cubic", "tcp_bbr", "retx_only", "dup", "eloquent", "full", "b1_tuned"]


def _sudo_prefix() -> List[str]:
    return [] if os.geteuid() == 0 else ["sudo", "-n"]


def _sudo(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(_sudo_prefix() + cmd, check=check, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _apply_tcp_profile(worker_id: int, thin_linear: int, tcp_recovery: int, rto_min_ms: int) -> None:
    ns_s = f"pub_s{worker_id}"
    ip_c = f"10.201.{worker_id}.2"
    dev = f"veth_s{worker_id}"
    _sudo(["ip", "netns", "exec", ns_s, "sysctl", "-w", f"net.ipv4.tcp_thin_linear_timeouts={thin_linear}"], check=False)
    _sudo(["ip", "netns", "exec", ns_s, "sysctl", "-w", f"net.ipv4.tcp_recovery={tcp_recovery}"], check=False)
    _sudo(["ip", "netns", "exec", ns_s, "ip", "route", "replace", f"{ip_c}/32", "dev", dev, "rto_min", f"{rto_min_ms}ms"], check=False)


def _run_a5(workers: int, trials: int, cfg_path: Path, shaper: str = "tbf_root", limit: int = 1000) -> None:
    PR._run_matrix_stage(
        exp_tag="A5",
        protos=A5_PROTOS,
        conds=A5_CONDS,
        trials=trials,
        workers=workers,
        cfg_path=cfg_path,
        csv_path=OUT_DIR / "a5_k_sweep_runs.csv",
        shaper=shaper,
        limit=limit,
    )


def _run_a6(workers: int, trials: int, cfg_path: Path, shaper: str = "tbf_root", limit: int = 1000) -> None:
    csv_path = OUT_DIR / "a6_tuned_tcp_runs.csv"
    link_cfg = f"veth_{shaper}_{limit}"
    done = PR._load_done_keys(csv_path)
    cfg = C.ControllerConfig.from_json(cfg_path)
    traces = PR._medium_traces()

    total_rows = len(A6_CONDS) * len(A6_PROFILES) * 2 * trials
    done_rows = len(done)
    print(f"\n=== Stage A6 (Tuned Linux TCP baselines): {done_rows}/{total_rows} rows already saved ===", flush=True)
    if done_rows >= total_rows:
        return

    _sudo(["bash", str(NETNS_SCRIPT), "create", str(workers)])
    try:
        for cid in A6_CONDS:
            if PR.STOP_EVENT.is_set():
                break
            cond = N.condition_by_id(cid)
            for w in range(workers):
                _sudo(["bash", str(NETNS_SCRIPT), "apply", str(w), str(cid), shaper, str(limit)])

            for label, base_proto, thin, rec, rto_ms in A6_PROFILES:
                if PR.STOP_EVENT.is_set():
                    break
                jobs = [
                    trial
                    for trial in range(trials)
                    if ("A6", link_cfg, cid, label, "raw", trial) not in done
                    or ("A6", link_cfg, cid, label, "paced", trial) not in done
                ]
                if not jobs:
                    continue
                for w in range(workers):
                    _apply_tcp_profile(w, thin, rec, rto_ms)

                print(f"[A6] Cond #{cid} {label} (thin={thin}, rec={rec}, rto_min={rto_ms}ms): {len(jobs)} runs...", flush=True)
                q_idx = [0]
                q_lock = threading.Lock()
                comp = [0]

                def _worker(wid: int) -> None:
                    while not PR.STOP_EVENT.is_set():
                        with q_lock:
                            if q_idx[0] >= len(jobs):
                                return
                            trial = jobs[q_idx[0]]
                            q_idx[0] += 1
                        tpath, tr = traces[trial % len(traces)]
                        raw_res, wall = PR._run_in_netns(wid, base_proto, False, tpath, tr, cond, cfg, cfg_path, 1.0, 45.0, trial)
                        rows_out = []
                        if ("A6", link_cfg, cid, label, "raw", trial) not in done:
                            rows_out.append(PR._result_to_row("A6", link_cfg, cond, label, "raw", trial, tpath.name, raw_res, wall))
                        if ("A6", link_cfg, cid, label, "paced", trial) not in done:
                            paced_res = PR._apply_shared_pacer(raw_res, tr, cond, cfg, 1.0)
                            rows_out.append(PR._result_to_row("A6", link_cfg, cond, label, "paced", trial, tpath.name, paced_res, wall))
                        PR._append_rows_fsync(csv_path, rows_out)
                        with q_lock:
                            comp[0] += 1
                            c = comp[0]
                        if c % 15 == 0 or c == len(jobs):
                            r0 = rows_out[-1]
                            print(f"  [A6 c#{cid} {label}] {c}/{len(jobs)} stall={float(r0['stall_ratio'])*100:.2f}% ttft={float(r0['ttft_s'])*1000:.0f}ms", flush=True)

                with ThreadPoolExecutor(max_workers=workers) as ex:
                    futs = [ex.submit(_worker, w) for w in range(workers)]
                    for f in as_completed(futs):
                        f.result()
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)


def _run_a9(workers: int, trials: int, cfg_path: Path, shaper: str = "tbf_root", limit: int = 1000) -> None:
    PR._run_matrix_stage(
        exp_tag="A9",
        protos=A9_PROTOS,
        conds=A9_CONDS,
        trials=trials,
        workers=workers,
        cfg_path=cfg_path,
        csv_path=OUT_DIR / "a9_remaining_conds_runs.csv",
        shaper=shaper,
        limit=limit,
    )


def print_status(a5_trials: int, a6_trials: int, a9_trials: int) -> None:
    a5_d = len(PR._load_done_keys(OUT_DIR / "a5_k_sweep_runs.csv"))
    a5_t = len(A5_CONDS) * len(A5_PROTOS) * 2 * a5_trials
    a6_d = len(PR._load_done_keys(OUT_DIR / "a6_tuned_tcp_runs.csv"))
    a6_t = len(A6_CONDS) * len(A6_PROFILES) * 2 * a6_trials
    a9_d = len(PR._load_done_keys(OUT_DIR / "a9_remaining_conds_runs.csv"))
    a9_t = len(A9_CONDS) * len(A9_PROTOS) * 2 * a9_trials
    print("=== Publication Tier 2 Linux Progress (results_pub/) ===")
    print(f"  A5 (k=0..9 Pareto) : {a5_d:4d} / {a5_t:4d} ({100*a5_d/max(1,a5_t):5.1f}%)")
    print(f"  A6 (Tuned TCP)     : {a6_d:4d} / {a6_t:4d} ({100*a6_d/max(1,a6_t):5.1f}%)")
    print(f"  A9 (Conds 2,3,5,8,9): {a9_d:4d} / {a9_t:4d} ({100*a9_d/max(1,a9_t):5.1f}%)")


def main() -> int:
    PR._install_signal_handlers()
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["a5", "a6", "a9", "all"], default=None)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--a5-trials", type=int, default=20)
    ap.add_argument("--a6-trials", type=int, default=30)
    ap.add_argument("--a9-trials", type=int, default=30)
    ap.add_argument("--config", default=str(ROOT / "configs" / "b1_tuned.json"))
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()

    if args.status or not args.stage:
        print_status(args.a5_trials, args.a6_trials, args.a9_trials)
        return 0

    cfg_path = Path(args.config)
    try:
        if args.stage in ("a5", "all") and not PR.STOP_EVENT.is_set():
            _run_a5(args.workers, args.a5_trials, cfg_path)
        if args.stage in ("a6", "all") and not PR.STOP_EVENT.is_set():
            _run_a6(args.workers, args.a6_trials, cfg_path)
        if args.stage in ("a9", "all") and not PR.STOP_EVENT.is_set():
            _run_a9(args.workers, args.a9_trials, cfg_path)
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
        print_status(args.a5_trials, args.a6_trials, args.a9_trials)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
