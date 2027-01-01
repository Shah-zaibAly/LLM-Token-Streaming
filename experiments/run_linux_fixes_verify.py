"""Crash-safe real-Linux verification of the two post-analysis protocol fixes:
1. C6 Reorder Guard (`b1_tuned_rg`, reorder_threshold=6): verifies false-loss
   redundancy collapses under 20 ms & 50 ms jitter while preserving Cond #7 & #10
   burst-loss stall protection.
2. G2 Split-Budget TFRC (`b1_tfrc_split`, tfrc_proactive_only=True): verifies RFC 5348
   TFRC keeps competing TCP throughput high under 0.5 & 1 Mbps saturation WITHOUT
   the 22-31% token-stall collapse seen in full-stream TFRC (`b1_tfrc`).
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
from typing import Dict, List, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT_DIR = ROOT / "results_pub"
NETNS_SCRIPT = HERE / "netns_setup.sh"

sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(HERE))

import controller as C
import netmodel as N
import pub_runner as PR
import run_fairness_g1_g3 as G13
import stats as ST


def _sudo_prefix() -> List[str]:
    return [] if os.geteuid() == 0 else ["sudo", "-n"]


def _sudo(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(_sudo_prefix() + cmd, check=check, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _apply_jitter_veth(worker_id: int, jitter_ms: float) -> None:
    for ns, dev in ((f"pub_s{worker_id}", f"veth_s{worker_id}"), (f"pub_c{worker_id}", f"veth_c{worker_id}")):
        _sudo(["ip", "netns", "exec", ns, "tc", "qdisc", "del", "dev", dev, "root"], check=False)
        _sudo([
            "ip", "netns", "exec", ns, "tc", "qdisc", "add", "dev", dev,
            "root", "handle", "1:", "tbf", "rate", "10mbit", "burst", "15400", "limit", "1500000",
        ])
        _sudo([
            "ip", "netns", "exec", ns, "tc", "qdisc", "add", "dev", dev,
            "parent", "1:1", "handle", "10:", "netem",
            "delay", "40ms", f"{jitter_ms:g}ms", "distribution", "normal", "limit", "1000",
        ])


def _run_c6_rg_verify(workers: int, trials: int, cfg_path: Path) -> None:
    csv_path = OUT_DIR / "c6_reorder_guard_verify_runs.csv"
    done = PR._load_done_keys(csv_path)
    cfg = C.ControllerConfig.from_json(cfg_path)
    traces = PR._medium_traces()
    protos = ["b1_tuned", "b1_tuned_rg", "b1_tfrc_split"]
    scenarios = [
        (20, "jitter_20ms", "jitter", 20.0),
        (50, "jitter_50ms", "jitter", 50.0),
        (7, "cond7_burst8", "cond", 7.0),
        (10, "cond10_rtt200", "cond", 10.0),
    ]
    total = len(scenarios) * len(protos) * trials
    print(f"\n=== Fix 1 Verify (C6 Reorder Guard + Cond #7/#10, n={trials}): {len(done)}/{total} ===", flush=True)
    if len(done) < total:
        _sudo(["bash", str(NETNS_SCRIPT), "create", str(workers)])
        try:
            for cid, sname, kind, val in scenarios:
                if PR.STOP_EVENT.is_set():
                    break
                lcfg = f"fix_rg_{sname}"
                cond_row = N.condition_by_id(int(val)) if kind == "cond" else N.Condition(cid, sname, "none", 0.0, 1.0, 80.0, 10.0)
                jobs = [
                    (pr, tr_i)
                    for tr_i in range(trials)
                    for pr in protos
                    if ("FIX_RG", lcfg, cond_row.id, pr, "paced", tr_i) not in done
                ]
                if not jobs:
                    continue
                for w in range(workers):
                    if kind == "jitter":
                        _apply_jitter_veth(w, val)
                    else:
                        _sudo(["bash", str(NETNS_SCRIPT), "apply", str(w), str(int(val)), "tbf_root", "1000"])
                q_idx, q_lock = [0], threading.Lock()

                def _worker(wid: int) -> None:
                    while not PR.STOP_EVENT.is_set():
                        with q_lock:
                            if q_idx[0] >= len(jobs):
                                return
                            pr, tr_i = jobs[q_idx[0]]
                            q_idx[0] += 1
                        tpath, tr = traces[tr_i % len(traces)]
                        res, wall = PR._run_in_netns(wid, pr, True, tpath, tr, cond_row, cfg, cfg_path, 1.0, 55.0, tr_i)
                        PR._append_rows_fsync(csv_path, [PR._result_to_row("FIX_RG", lcfg, cond_row, pr, "paced", tr_i, tpath.name, res, wall)])

                with ThreadPoolExecutor(max_workers=workers) as ex:
                    for f in as_completed([ex.submit(_worker, w) for w in range(workers)]):
                        f.result()
                print(f"  [FIX_RG] completed {sname} ({len(jobs)} runs)", flush=True)
        finally:
            _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)

    # Summarize
    rows = list(csv.DictReader(open(csv_path, newline="", encoding="utf-8")))
    groups: Dict[Tuple[str, str], List[Dict[str, str]]] = {}
    for r in rows:
        groups.setdefault((r["link_cfg"], r["protocol"]), []).append(r)
    out_rows = []
    for (lcfg, pr), rs in sorted(groups.items()):
        st = [float(x["stall_ratio"]) * 100.0 for x in rs]
        mu, lo, hi = ST.bootstrap_ci95(st, n_boot=5000, seed=42)
        n = len(rs)
        out_rows.append({
            "scenario": lcfg.replace("fix_rg_", ""),
            "protocol": pr,
            "n": n,
            "stall_mean_pct": f"{mu:.4f}",
            "stall_ci_lo_pct": f"{lo:.4f}",
            "stall_ci_hi_pct": f"{hi:.4f}",
            "redundancy": f"{sum(float(x['redundancy']) for x in rs)/n:.4f}",
            "wire_bytes_per_token": f"{sum(float(x['wire_bytes_per_token']) for x in rs)/n:.2f}",
            "delivered_fraction": f"{sum(float(x['delivered_fraction']) for x in rs)/n:.4f}",
        })
    sum_path = OUT_DIR / "c6_reorder_guard_verify_summary.csv"
    with open(sum_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(out_rows[0].keys()))
        w.writeheader()
        w.writerows(out_rows)
        fh.flush()
        os.fsync(fh.fileno())


def _run_g2_split_verify(workers: int, cfg_path: Path) -> None:
    csv_path = OUT_DIR / "g2_tfrc_split_verify_linux.csv"
    fields = ["exp", "bw_mbps", "tcp_cc", "udp_proto", "n_streams", "tcp_mbps", "udp_total_mbps", "udp_mean_redundancy", "udp_mean_stall_pct"]
    done = set()
    if csv_path.exists():
        for r in csv.DictReader(open(csv_path, newline="", encoding="utf-8")):
            done.add((r["bw_mbps"], r["tcp_cc"], r["udp_proto"], int(r["n_streams"])))

    jobs = []
    for bw in (0.5, 1.0):
        for cc in ("cubic", "bbr"):
            for ns in (10, 20):
                if (f"{bw:g}", cc, "b1_tfrc_split", ns) not in done:
                    jobs.append((bw, cc, "b1_tfrc_split", ns))

    print(f"\n=== Fix 2 Verify (G2 Split-Budget TFRC, 0.5 & 1 Mbps, 30s): {len(jobs)} jobs ===", flush=True)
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
                    "exp": "G2_SPLIT", "bw_mbps": f"{bw:g}", "tcp_cc": cc, "udp_proto": up, "n_streams": ns,
                    "tcp_mbps": row["tcp_mbps"], "udp_total_mbps": row["udp_total_mbps"],
                    "udp_mean_redundancy": row["udp_mean_redundancy"], "udp_mean_stall_pct": row["udp_mean_stall_pct"],
                }
                G13._append_fsync(csv_path, fields, [out_r])
                print(
                    f"  [G2_SPLIT] {bw:g}M {cc:5s} {up:13s} x{ns:<2d} -> "
                    f"TCP={out_r['tcp_mbps']} Mbps, UDP={out_r['udp_total_mbps']} Mbps (red={out_r['udp_mean_redundancy']}, stall={out_r['udp_mean_stall_pct']}%)",
                    flush=True,
                )

        with ThreadPoolExecutor(max_workers=workers) as ex:
            for f in as_completed([ex.submit(_worker, w) for w in range(workers)]):
                f.result()
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)


def main() -> int:
    PR._install_signal_handlers()
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--trials", type=int, default=15)
    ap.add_argument("--config", default=str(ROOT / "configs" / "b1_tuned.json"))
    args = ap.parse_args()
    try:
        _run_g2_split_verify(args.workers, Path(args.config))
        _run_c6_rg_verify(args.workers, args.trials, Path(args.config))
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
