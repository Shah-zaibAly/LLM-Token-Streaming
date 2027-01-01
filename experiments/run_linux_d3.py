"""Crash-safe, resumable, parallel Linux veth runner for Experiment D3:
Real live-recorded realistic-rate LLM traces (`traces_d3/*.json`, genuine 15-45 tok/s
decode timing + real prefill latency across diverse prompts) evaluated on real Linux
veth namespaces across Conditions #6, #7, and #10.
"""
from __future__ import annotations

import argparse
import csv
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT_DIR = ROOT / "results_pub"
D3_DIR = ROOT / "traces_d3"
NETNS_SCRIPT = HERE / "netns_setup.sh"

sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(HERE))

import controller as C
import netmodel as N
import pub_runner as PR
import stats as ST
import tokentrace as T

D3_CONDS = [7, 10]
D3_PROTOS = ["tcp_cubic", "tcp_bbr", "retx_only", "dup", "b1_tuned_rg", "b1_tfrc_split"]


def _sudo_prefix() -> List[str]:
    return [] if os.geteuid() == 0 else ["sudo", "-n"]


def _sudo(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(_sudo_prefix() + cmd, check=check, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _load_d3_traces() -> List[Tuple[Path, T.Trace]]:
    files = sorted(D3_DIR.glob("*.json"))
    if not files:
        raise FileNotFoundError(f"No D3 traces found in {D3_DIR}. Run experiments/record_d3_traces.py first.")
    return [(p, T.load_trace(p)) for p in files]


def _summarize_d3(csv_path: Path, out_summary: Path) -> None:
    if not csv_path.exists():
        return
    rows = list(csv.DictReader(open(csv_path, newline="", encoding="utf-8")))
    groups: Dict[Tuple[int, str, str], List[Dict[str, str]]] = {}
    for r in rows:
        groups.setdefault((int(r["cond"]), r["display_mode"], r["protocol"]), []).append(r)
    out_rows = []
    for (cid, dm, pr), rs in sorted(groups.items()):
        n = len(rs)
        st = [float(x["stall_ratio"]) * 100.0 for x in rs]
        mu, lo, hi = ST.bootstrap_ci95(st, n_boot=5000, seed=42)
        k_st = sum(1 for x in rs if float(x["any_stall"]) > 0.5)
        out_rows.append({
            "cond": cid,
            "display_mode": dm,
            "protocol": pr,
            "n": n,
            "stall_mean_pct": f"{mu:.4f}",
            "stall_ci_lo_pct": f"{lo:.4f}",
            "stall_ci_hi_pct": f"{hi:.4f}",
            "stalled_runs": k_st,
            "stall_prob_ub95_pct": f"{ST.zero_event_upper_bound_95(n, k_st) * 100.0:.2f}",
            "red_mean": f"{sum(float(x['redundancy']) for x in rs) / n:.4f}",
            "wire_bpt_mean": f"{sum(float(x['wire_bytes_per_token']) for x in rs) / n:.2f}",
            "delivered_mean": f"{sum(float(x['delivered_fraction']) for x in rs) / n:.4f}",
        })
    if out_rows:
        with open(out_summary, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(out_rows[0].keys()))
            w.writeheader()
            w.writerows(out_rows)
            fh.flush()
            os.fsync(fh.fileno())


def _run_d3(workers: int, trials: int, cfg_path: Path) -> None:
    csv_path = OUT_DIR / "d3_live_traces_linux_runs.csv"
    done = PR._load_done_keys(csv_path)
    cfg = C.ControllerConfig.from_json(cfg_path)
    traces = _load_d3_traces()
    mean_tps = sum(tr.mean_rate_tps() for _, tr in traces) / len(traces)
    lcfg = "veth_d3_live"

    total = len(D3_CONDS) * len(D3_PROTOS) * 2 * trials
    print(f"\n=== Stage D3 (Real Linux on {len(traces)} live recorded traces, mean={mean_tps:.1f} tok/s, n={trials}): {len(done)}/{total} ===", flush=True)
    if len(done) < total:
        _sudo(["bash", str(NETNS_SCRIPT), "create", str(workers)])
        try:
            for cid in D3_CONDS:
                if PR.STOP_EVENT.is_set():
                    break
                cond = N.condition_by_id(cid)
                jobs: List[Tuple[str, int, List[str]]] = []
                for tr_i in range(trials):
                    for pr in D3_PROTOS:
                        need = [dm for dm in ("raw", "paced") if ("D3", lcfg, cid, pr, dm, tr_i) not in done]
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
                    _sudo(["bash", str(NETNS_SCRIPT), "apply", str(w), str(cid), "tbf_root", "1000"])
                print(f"[D3] Condition #{cid}: {len(jobs)} socket runs across {workers} workers...", flush=True)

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
                        if PR._is_buffer_aware(pr):
                            dm = modes[0]
                            res, wall = PR._run_in_netns(wid, pr, dm == "paced", tpath, tr, cond, cfg, cfg_path, 1.0, 60.0, tr_i)
                            rows_out.append(PR._result_to_row("D3", lcfg, cond, pr, dm, tr_i, tpath.name, res, wall))
                        else:
                            raw_res, wall = PR._run_in_netns(wid, pr, False, tpath, tr, cond, cfg, cfg_path, 1.0, 60.0, tr_i)
                            if "raw" in modes:
                                rows_out.append(PR._result_to_row("D3", lcfg, cond, pr, "raw", tr_i, tpath.name, raw_res, wall))
                            if "paced" in modes:
                                paced_res = PR._apply_online_pacer(raw_res, tr, cond, cfg, 1.0)
                                rows_out.append(PR._result_to_row("D3", lcfg, cond, pr, "paced", tr_i, tpath.name, paced_res, wall))
                        PR._append_rows_fsync(csv_path, rows_out)
                        with q_lock:
                            comp[0] += 1
                            c = comp[0]
                        if c % 15 == 0 or c == len(jobs):
                            r0 = rows_out[-1]
                            print(f"  [D3 #{cid}] {c}/{len(jobs)} ({time.perf_counter()-t0_c:.0f}s) | {pr}/{r0['display_mode']} stall={float(r0['stall_ratio'])*100:.2f}% red={float(r0['redundancy']):.2f}", flush=True)

                with ThreadPoolExecutor(max_workers=workers) as ex:
                    for f in as_completed([ex.submit(_worker, w) for w in range(workers)]):
                        f.result()
        finally:
            _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)

    _summarize_d3(csv_path, OUT_DIR / "d3_live_traces_linux_summary.csv")


def main() -> int:
    PR._install_signal_handlers()
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--trials", type=int, default=10)
    ap.add_argument("--config", default=str(ROOT / "configs" / "b1_tuned.json"))
    args = ap.parse_args()
    try:
        _run_d3(args.workers, args.trials, Path(args.config))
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
