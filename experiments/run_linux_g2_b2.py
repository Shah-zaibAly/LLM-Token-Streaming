"""Crash-safe, resumable, parallel Linux veth runner for:
- Experiment G2 (Tier 2): RFC 5348 TFRC equation-based congestion control (`b1_tfrc`)
  compared against fixed-cap `b1_tuned` and `eloquent` under heavy 20-stream competition
  on 0.5 Mbps & 1 Mbps bottlenecks AND Condition #10 stall/redundancy validation.
- Experiment B2 (Tier 2 on real Linux): Rule-by-rule ablation of `b1_tuned`
  (`b1_tuned`, `b1_no_burst`, `b1_no_buf`, `b1_no_holes`, `b1_no_bucket`, `b1_tfrc`)
  on Condition #7 and Condition #10 (paced, n=20).
"""
from __future__ import annotations

import argparse
import csv
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import List, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT_DIR = ROOT / "results_pub"
NETNS_SCRIPT = HERE / "netns_setup.sh"

sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(HERE))

import controller as C
import pub_runner as PR
import run_fairness_g1_g3 as G13

B2_PROTOS = ["b1_tuned", "b1_no_burst", "b1_no_buf", "b1_no_holes", "b1_no_bucket", "b1_tfrc"]
B2_CONDS = [7, 10]


def _sudo_prefix() -> List[str]:
    return [] if os.geteuid() == 0 else ["sudo", "-n"]


def _sudo(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(_sudo_prefix() + cmd, check=check, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _run_g2_fairness(workers: int, cfg_path: Path) -> None:
    """G2: Compare b1_tfrc vs b1_tuned vs eloquent under 10 and 20 streams on 0.5 Mbps & 1 Mbps (30s)."""
    csv_path = OUT_DIR / "g2_tfrc_fairness_linux.csv"
    fields = ["exp", "bw_mbps", "tcp_cc", "udp_proto", "n_streams", "tcp_mbps", "udp_total_mbps", "udp_mean_redundancy", "udp_mean_stall_pct"]
    done = set()
    if csv_path.exists():
        for r in csv.DictReader(open(csv_path, newline="", encoding="utf-8")):
            done.add((r["bw_mbps"], r["tcp_cc"], r["udp_proto"], int(r["n_streams"])))

    jobs: List[Tuple[float, str, str, int]] = []
    for bw in (0.5, 1.0):
        for cc in ("cubic", "bbr"):
            if (f"{bw:g}", cc, "solo", 0) not in done:
                jobs.append((bw, cc, "solo", 0))
            for up in ("b1_tfrc", "b1_tuned", "eloquent"):
                for ns in (10, 20):
                    if (f"{bw:g}", cc, up, ns) not in done:
                        jobs.append((bw, cc, up, ns))

    print(f"\n=== Stage G2 (Linux TFRC vs fixed cap, 0.5 & 1 Mbps, 30s): {len(jobs)} jobs pending ===", flush=True)
    if not jobs:
        return

    trace_path = PR._medium_traces()[0][0]
    _sudo(["bash", str(NETNS_SCRIPT), "create", str(workers)])
    try:
        q_idx, q_lock = [0], threading.Lock()

        def _worker(wid: int) -> None:
            while not PR.STOP_EVENT.is_set():
                with q_lock:
                    if q_idx[0] >= len(jobs):
                        return
                    bw, cc, up, ns = jobs[q_idx[0]]
                    q_idx[0] += 1
                row = G13._run_one_g1(wid, bw, cc, up, ns, 30, 0, cfg_path, trace_path)
                out_r = {
                    "exp": "G2", "bw_mbps": f"{bw:g}", "tcp_cc": cc, "udp_proto": up, "n_streams": ns,
                    "tcp_mbps": row["tcp_mbps"], "udp_total_mbps": row["udp_total_mbps"],
                    "udp_mean_redundancy": row["udp_mean_redundancy"], "udp_mean_stall_pct": row["udp_mean_stall_pct"],
                }
                G13._append_fsync(csv_path, fields, [out_r])
                print(
                    f"  [G2] {bw:g}M {cc:5s} {up:8s} x{ns:<2d} -> "
                    f"TCP={out_r['tcp_mbps']} Mbps, UDP={out_r['udp_total_mbps']} Mbps (red={out_r['udp_mean_redundancy']}, stall={out_r['udp_mean_stall_pct']}%)",
                    flush=True,
                )

        with ThreadPoolExecutor(max_workers=workers) as ex:
            for f in as_completed([ex.submit(_worker, w) for w in range(workers)]):
                f.result()
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)


def _run_b2_linux(workers: int, trials: int, cfg_path: Path) -> None:
    PR._run_matrix_stage(
        exp_tag="B2_LINUX",
        protos=B2_PROTOS,
        conds=B2_CONDS,
        trials=trials,
        workers=workers,
        cfg_path=cfg_path,
        csv_path=OUT_DIR / "b2_ablation_linux_runs.csv",
        shaper="tbf_root",
        limit=1000,
    )


def main() -> int:
    PR._install_signal_handlers()
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["g2", "b2", "all"], default="all")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--b2-trials", type=int, default=20)
    ap.add_argument("--config", default=str(ROOT / "configs" / "b1_tuned.json"))
    args = ap.parse_args()
    cfg_path = Path(args.config)
    try:
        if args.stage in ("g2", "all") and not PR.STOP_EVENT.is_set():
            _run_g2_fairness(args.workers, cfg_path)
        if args.stage in ("b2", "all") and not PR.STOP_EVENT.is_set():
            _run_b2_linux(args.workers, args.b2_trials, cfg_path)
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
