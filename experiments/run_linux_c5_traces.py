"""Crash-safe, resumable, parallel Linux veth runner for Experiment C5:
Real public Mahimahi cellular LTE trace replay (ATT-LTE-driving, TMobile-LTE-driving,
Verizon-LTE-short) on Linux kernel veth namespaces.

Each Mahimahi `.down` file contains millisecond timestamps of 1500-byte MTU packet
delivery opportunities. We bin timestamps into 200 ms windows to obtain the empirical
time-varying cellular downlink bandwidth trace (Mbps). Each trial `tr_i` starts at a
deterministic offset spaced across the trace so all protocols are paired on the exact
same cellular driving segment. During zero-delivery handover/fade bins (<0.05 Mbps),
the downlink enters a true 100% handover fade; during low-signal bins (<1.0 Mbps),
residual bursty fading loss (5% GE burst-4) applies; during normal bins, mild cellular
fading (2% GE burst-3) applies alongside the exact time-varying TBF rate.

Every trial is flushed + fsync'd row-by-row under results_pub/c5_mahimahi_linux_runs.csv.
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
TRACE_NET_DIR = ROOT / "traces_network"
NETNS_SCRIPT = HERE / "netns_setup.sh"

sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(HERE))

import controller as C
import netmodel as N
import pub_runner as PR
import stats as ST

C5_TRACES = [
    (1, "att_lte_driving", "ATT-LTE-driving.down"),
    (2, "tmobile_lte_driving", "TMobile-LTE-driving.down"),
    (3, "verizon_lte_short", "Verizon-LTE-short.down"),
]
C5_PROTOS = ["tcp_cubic", "tcp_bbr", "dup", "eloquent", "b1_tuned", "b1_tfrc"]
BIN_MS = 200


def _sudo_prefix() -> List[str]:
    return [] if os.geteuid() == 0 else ["sudo", "-n"]


def _sudo(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(_sudo_prefix() + cmd, check=check, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def load_mahimahi_bins(path: Path, bin_ms: int = BIN_MS) -> List[float]:
    """Convert Mahimahi 1500B MTU ms timestamps into Mbps per `bin_ms` interval."""
    ts: List[int] = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if s:
                ts.append(int(s))
    if not ts:
        raise ValueError(f"Empty Mahimahi trace: {path}")
    n_bins = max(1, (ts[-1] // bin_ms) + 1)
    counts = [0] * n_bins
    for t in ts:
        counts[t // bin_ms] += 1
    # Each entry = 1500 bytes = 12,000 bits. Over bin_ms ms -> (count * 12000) / (bin_ms * 1000) Mbps
    scale = 12.0 / float(bin_ms)
    # Drop final partial bin if >1 bin
    if n_bins > 1:
        counts = counts[:-1]
    return [c * scale for c in counts]


def _setup_veth_cellular(worker_id: int, init_mbps: float) -> None:
    """Initialize downlink (pub_s) and uplink (pub_c) qdiscs for live trace replay."""
    rate_kbit = max(100, int(round(init_mbps * 1000.0)))
    # Downlink: server -> client
    s_ns, s_dev = f"pub_s{worker_id}", f"veth_s{worker_id}"
    _sudo(["ip", "netns", "exec", s_ns, "tc", "qdisc", "del", "dev", s_dev, "root"], check=False)
    _sudo([
        "ip", "netns", "exec", s_ns, "tc", "qdisc", "add", "dev", s_dev,
        "root", "handle", "1:", "tbf", "rate", f"{rate_kbit}kbit", "burst", "15400", "limit", "150000",
    ])
    _sudo([
        "ip", "netns", "exec", s_ns, "tc", "qdisc", "add", "dev", s_dev,
        "parent", "1:1", "handle", "10:", "netem", "delay", "35ms", "5ms",
        "loss", "gemodel", "0.680272%", "33.333333%", "100%", "0%", "limit", "1000",
    ])

    # Uplink: client -> server (steady 5 Mbps LTE uplink, 35ms +/- 5ms, 1% mild loss)
    c_ns, c_dev = f"pub_c{worker_id}", f"veth_c{worker_id}"
    _sudo(["ip", "netns", "exec", c_ns, "tc", "qdisc", "del", "dev", c_dev, "root"], check=False)
    _sudo([
        "ip", "netns", "exec", c_ns, "tc", "qdisc", "add", "dev", c_dev,
        "root", "handle", "1:", "tbf", "rate", "5000kbit", "burst", "15400", "limit", "150000",
    ])
    _sudo([
        "ip", "netns", "exec", c_ns, "tc", "qdisc", "add", "dev", c_dev,
        "parent", "1:1", "handle", "10:", "netem", "delay", "35ms", "5ms",
        "loss", "random", "1%", "limit", "1000",
    ])


def _apply_cellular_bin(worker_id: int, mbps: float) -> None:
    s_ns, s_dev = f"pub_s{worker_id}", f"veth_s{worker_id}"
    if mbps < 0.05:
        # True handover / deep fade blackout bin from Mahimahi trace
        _sudo([
            "ip", "netns", "exec", s_ns, "tc", "qdisc", "change", "dev", s_dev,
            "root", "handle", "1:", "tbf", "rate", "100kbit", "burst", "15400", "limit", "150000",
        ], check=False)
        _sudo([
            "ip", "netns", "exec", s_ns, "tc", "qdisc", "change", "dev", s_dev,
            "parent", "1:1", "handle", "10:", "netem", "delay", "35ms", "5ms",
            "loss", "100%", "limit", "1000",
        ], check=False)
        return

    rate_kbit = max(100, min(100000, int(round(mbps * 1000.0))))
    _sudo([
        "ip", "netns", "exec", s_ns, "tc", "qdisc", "change", "dev", s_dev,
        "root", "handle", "1:", "tbf", "rate", f"{rate_kbit}kbit", "burst", "15400", "limit", "150000",
    ], check=False)
    if mbps < 1.0:
        # Low-signal fading: 5% GE burst-4 (r=25%, pgb=5*25/95=1.315789%)
        loss_args = ["loss", "gemodel", "1.315789%", "25.000000%", "100%", "0%"]
    else:
        # Normal driving cellular fading: 2% GE burst-3 (r=33.3333%, pgb=2*33.3333/98=0.680272%)
        loss_args = ["loss", "gemodel", "0.680272%", "33.333333%", "100%", "0%"]
    _sudo([
        "ip", "netns", "exec", s_ns, "tc", "qdisc", "change", "dev", s_dev,
        "parent", "1:1", "handle", "10:", "netem", "delay", "35ms", "5ms",
        *loss_args, "limit", "1000",
    ], check=False)


def _summarize_c5(csv_path: Path, out_summary: Path) -> None:
    if not csv_path.exists():
        return
    rows = list(csv.DictReader(open(csv_path, newline="", encoding="utf-8")))
    groups: Dict[Tuple[str, str, str], List[Dict[str, str]]] = {}
    for r in rows:
        cname = r.get("cond_name") or r["link_cfg"].replace("mahimahi_", "")
        key = (cname, r["protocol"], r["display_mode"])
        groups.setdefault(key, []).append(r)
    fields = [
        "cond_name", "protocol", "display_mode", "n",
        "stall_mean_pct", "stall_ci_lo_pct", "stall_ci_hi_pct",
        "any_stall_pct", "any_stall_ub95_pct",
        "red_mean", "wire_bpt_mean", "ttft_mean_ms", "ttlt_mean_ms", "delivered_mean",
    ]
    out_rows = []
    for (cname, pr, dm), rs in sorted(groups.items()):
        stalls = [float(r["stall_ratio"]) * 100.0 for r in rs]
        mu, lo, hi = ST.bootstrap_ci95(stalls, n_boot=5000, seed=42)
        k_st = sum(1 for r in rs if float(r["any_stall"]) > 0.5)
        n = len(rs)
        ub = ST.zero_event_upper_bound_95(n, k_st) * 100.0
        out_rows.append({
            "cond_name": cname, "protocol": pr, "display_mode": dm, "n": n,
            "stall_mean_pct": f"{mu:.4f}", "stall_ci_lo_pct": f"{lo:.4f}", "stall_ci_hi_pct": f"{hi:.4f}",
            "any_stall_pct": f"{100.0 * k_st / n:.2f}", "any_stall_ub95_pct": f"{ub:.2f}",
            "red_mean": f"{sum(float(r['redundancy']) for r in rs) / n:.4f}",
            "wire_bpt_mean": f"{sum(float(r['wire_bytes_per_token']) for r in rs) / n:.2f}",
            "ttft_mean_ms": f"{sum(float(r['ttft_s']) * 1000.0 for r in rs) / n:.2f}",
            "ttlt_mean_ms": f"{sum(float(r['ttlt_s']) * 1000.0 for r in rs) / n:.2f}",
            "delivered_mean": f"{sum(float(r['delivered_fraction']) for r in rs) / n:.4f}",
        })
    with open(out_summary, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(out_rows)
        f.flush()
        os.fsync(f.fileno())


def _run_c5(workers: int, trials: int, cfg_path: Path) -> None:
    csv_path = OUT_DIR / "c5_mahimahi_linux_runs.csv"
    done = PR._load_done_keys(csv_path)
    cfg = C.ControllerConfig.from_json(cfg_path)
    traces = PR._medium_traces()

    total_rows = len(C5_TRACES) * len(C5_PROTOS) * 2 * trials
    print(f"\n=== Stage C5 (Linux Mahimahi LTE Cellular Replay, n={trials}): {len(done)}/{total_rows} rows saved ===", flush=True)
    if len(done) >= total_rows:
        _summarize_c5(csv_path, OUT_DIR / "c5_mahimahi_linux_summary.csv")
        return

    bin_cache: Dict[str, List[float]] = {}
    for _, cname, fname in C5_TRACES:
        bin_cache[cname] = load_mahimahi_bins(TRACE_NET_DIR / fname, BIN_MS)

    _sudo(["bash", str(NETNS_SCRIPT), "create", str(workers)])
    try:
        for cid, cname, fname in C5_TRACES:
            if PR.STOP_EVENT.is_set():
                break
            bins = bin_cache[cname]
            lcfg = f"mahimahi_{cname}"
            cond_row = N.Condition(cid, cname, "ge", 0.02, 3.0, 70.0, 5.0)

            jobs: List[Tuple[str, int, List[str]]] = []
            for tr_i in range(trials):
                for pr in C5_PROTOS:
                    need = [dm for dm in ("raw", "paced") if ("C5", lcfg, cid, pr, dm, tr_i) not in done]
                    if not need:
                        continue
                    if PR._is_buffer_aware(pr):
                        for dm in need:
                            jobs.append((pr, tr_i, [dm]))
                    else:
                        jobs.append((pr, tr_i, need))
            if not jobs:
                continue

            print(f"[C5] Trace {cname} ({len(bins)} bins, {len(bins)*BIN_MS/1000:.0f}s): {len(jobs)} socket runs across {workers} workers...", flush=True)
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
                    # Space starting segments evenly across trace; 0.5x speed (~6.5s stream = ~33 trace bins)
                    speed = 0.5
                    max_start = max(1, len(bins) - 60)
                    start_bin = (tr_i * max_start) // max(1, trials)
                    _setup_veth_cellular(wid, bins[start_bin % len(bins)])

                    stop_replayer = threading.Event()

                    def _replayer() -> None:
                        idx = start_bin
                        while not stop_replayer.wait(BIN_MS / 1000.0):
                            idx += 1
                            _apply_cellular_bin(wid, bins[idx % len(bins)])

                    rep_th = threading.Thread(target=_replayer, daemon=True)
                    rep_th.start()
                    rows_out = []
                    try:
                        if PR._is_buffer_aware(pr):
                            dm = modes[0]
                            res, wall = PR._run_in_netns(wid, pr, dm == "paced", tpath, tr, cond_row, cfg, cfg_path, speed, 55.0, tr_i)
                            rows_out.append(PR._result_to_row("C5", lcfg, cond_row, pr, dm, tr_i, tpath.name, res, wall))
                        else:
                            raw_res, wall = PR._run_in_netns(wid, pr, False, tpath, tr, cond_row, cfg, cfg_path, speed, 55.0, tr_i)
                            if "raw" in modes:
                                rows_out.append(PR._result_to_row("C5", lcfg, cond_row, pr, "raw", tr_i, tpath.name, raw_res, wall))
                            if "paced" in modes:
                                paced_res = PR._apply_shared_pacer(raw_res, tr, cond_row, cfg, speed)
                                rows_out.append(PR._result_to_row("C5", lcfg, cond_row, pr, "paced", tr_i, tpath.name, paced_res, wall))
                    finally:
                        stop_replayer.set()
                        rep_th.join(timeout=2.0)

                    PR._append_rows_fsync(csv_path, rows_out)
                    with q_lock:
                        comp[0] += 1
                        c = comp[0]
                    if c % 15 == 0 or c == len(jobs):
                        r0 = rows_out[-1]
                        print(
                            f"  [C5 {cname}] {c}/{len(jobs)} ({time.perf_counter()-t0_c:.0f}s) | "
                            f"{pr}/{r0['display_mode']} stall={float(r0['stall_ratio'])*100:.2f}% red={float(r0['redundancy']):.2f}",
                            flush=True,
                        )

            with ThreadPoolExecutor(max_workers=workers) as ex:
                for f in as_completed([ex.submit(_worker, w) for w in range(workers)]):
                    f.result()
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)

    _summarize_c5(csv_path, OUT_DIR / "c5_mahimahi_linux_summary.csv")


def main() -> int:
    PR._install_signal_handlers()
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--trials", type=int, default=15)
    ap.add_argument("--config", default=str(ROOT / "configs" / "b1_tuned.json"))
    args = ap.parse_args()
    try:
        _run_c5(args.workers, args.trials, Path(args.config))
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
