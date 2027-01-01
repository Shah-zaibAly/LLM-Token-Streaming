"""Crash-safe, resumable, parallel Linux veth runner for Tier 3 Kernel Experiments:
- Experiment C7: Mid-stream link outages (0.2, 0.5, 1.0, 3.0, 5.0 s complete blackhole via tc netem loss 100%)
- Experiment G4: Mixed-RTT competition (competing TCP CUBIC & BBR at RTT = 20, 50, 100, 200 ms vs 10x b1_tuned)
- Experiment G5: Queueing delay impact on latency-sensitive traffic (20 ms VoIP/video probe stream sharing 1 Mbps
                 link with b1_tuned vs eloquent vs bulk TCP CUBIC)
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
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
import pub_runner as PR
import run_fairness_g1_g3 as G13

C7_OUTAGES_S = [0.2, 0.5, 1.0, 3.0, 5.0]
C7_PROTOS = ["tcp_cubic", "tcp_bbr", "dup", "eloquent", "b1_tuned"]


def _sudo_prefix() -> List[str]:
    return [] if os.geteuid() == 0 else ["sudo", "-n"]


def _sudo(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(_sudo_prefix() + cmd, check=check, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _init_clean_veth(worker_id: int, rtt_ms: float = 50.0, bw_mbps: float = 10.0) -> None:
    d_ms = rtt_ms / 2.0
    for ns, dev in ((f"pub_s{worker_id}", f"veth_s{worker_id}"), (f"pub_c{worker_id}", f"veth_c{worker_id}")):
        _sudo(["ip", "netns", "exec", ns, "tc", "qdisc", "del", "dev", dev, "root"], check=False)
        _sudo([
            "ip", "netns", "exec", ns, "tc", "qdisc", "add", "dev", dev,
            "root", "handle", "1:", "tbf", "rate", f"{bw_mbps:g}mbit", "burst", "15400", "limit", "1500000",
        ])
        _sudo([
            "ip", "netns", "exec", ns, "tc", "qdisc", "add", "dev", dev,
            "parent", "1:1", "handle", "10:", "netem", "delay", f"{d_ms:g}ms", "2ms", "limit", "1000",
        ])


def _set_blackhole(worker_id: int, down: bool) -> None:
    loss_args = ["loss", "100%"] if down else []
    for ns, dev in ((f"pub_s{worker_id}", f"veth_s{worker_id}"), (f"pub_c{worker_id}", f"veth_c{worker_id}")):
        _sudo([
            "ip", "netns", "exec", ns, "tc", "qdisc", "change", "dev", dev,
            "parent", "1:1", "handle", "10:", "netem", "delay", "25ms", "2ms", *loss_args, "limit", "1000",
        ], check=False)


def _run_c7(workers: int, trials: int, cfg_path: Path) -> None:
    csv_path = OUT_DIR / "c7_outage_linux_runs.csv"
    done = PR._load_done_keys(csv_path)
    cfg = C.ControllerConfig.from_json(cfg_path)
    traces = PR._medium_traces()

    total_rows = len(C7_OUTAGES_S) * len(C7_PROTOS) * 2 * trials
    print(f"\n=== Stage C7 (Linux mid-stream outages 0.2..5.0s, n={trials}): {len(done)}/{total_rows} rows saved ===", flush=True)
    if len(done) >= total_rows:
        return

    _sudo(["bash", str(NETNS_SCRIPT), "create", str(workers)])
    try:
        for out_s in C7_OUTAGES_S:
            if PR.STOP_EVENT.is_set():
                break
            out_ms = int(round(out_s * 1000))
            lcfg = f"veth_outage_{out_ms}ms"
            cond_row = N.Condition(out_ms, lcfg, "none", 0.0, 0.0, 50.0, 10.0)
            jobs: List[Tuple[str, int, List[str]]] = []
            for tr_i in range(trials):
                for pr in C7_PROTOS:
                    need = [dm for dm in ("raw", "paced") if ("C7", lcfg, out_ms, pr, dm, tr_i) not in done]
                    if not need:
                        continue
                    if PR._is_buffer_aware(pr):
                        for dm in need:
                            jobs.append((pr, tr_i, [dm]))
                    else:
                        jobs.append((pr, tr_i, need))
            if not jobs:
                continue
            print(f"[C7] Outage={out_s:g}s at t=1.2s: {len(jobs)} runs across {workers} workers...", flush=True)
            q_idx, q_lock, comp = [0], threading.Lock(), [0]

            def _worker(wid: int) -> None:
                _init_clean_veth(wid, 50.0, 10.0)
                while not PR.STOP_EVENT.is_set():
                    with q_lock:
                        if q_idx[0] >= len(jobs):
                            return
                        pr, tr_i, modes = jobs[q_idx[0]]
                        q_idx[0] += 1
                    tpath, tr = traces[tr_i % len(traces)]
                    _set_blackhole(wid, False)
                    stop_ev = threading.Event()

                    def _do_outage() -> None:
                        if stop_ev.wait(1.2):
                            return
                        _set_blackhole(wid, True)
                        stop_ev.wait(out_s)
                        _set_blackhole(wid, False)

                    th = threading.Thread(target=_do_outage, daemon=True)
                    th.start()
                    rows_out = []
                    try:
                        if PR._is_buffer_aware(pr):
                            dm = modes[0]
                            res, wall = PR._run_in_netns(wid, pr, dm == "paced", tpath, tr, cond_row, cfg, cfg_path, 1.0, 45.0, tr_i)
                            rows_out.append(PR._result_to_row("C7", lcfg, cond_row, pr, dm, tr_i, tpath.name, res, wall))
                        else:
                            raw_res, wall = PR._run_in_netns(wid, pr, False, tpath, tr, cond_row, cfg, cfg_path, 1.0, 45.0, tr_i)
                            if "raw" in modes:
                                rows_out.append(PR._result_to_row("C7", lcfg, cond_row, pr, "raw", tr_i, tpath.name, raw_res, wall))
                            if "paced" in modes:
                                paced_res = PR._apply_shared_pacer(raw_res, tr, cond_row, cfg, 1.0)
                                rows_out.append(PR._result_to_row("C7", lcfg, cond_row, pr, "paced", tr_i, tpath.name, paced_res, wall))
                    finally:
                        stop_ev.set()
                        th.join(timeout=2.0)
                        _set_blackhole(wid, False)

                    PR._append_rows_fsync(csv_path, rows_out)
                    with q_lock:
                        comp[0] += 1

            with ThreadPoolExecutor(max_workers=workers) as ex:
                for f in as_completed([ex.submit(_worker, w) for w in range(workers)]):
                    f.result()
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)


def _run_g4(workers: int, cfg_path: Path) -> None:
    """G4: Mixed-RTT fairness (10x b1_tuned vs iperf3 TCP CUBIC/BBR at RTT = 20, 50, 100, 200 ms on 1 Mbps, 30s)."""
    csv_path = OUT_DIR / "g4_mixed_rtt_fairness_linux.csv"
    fields = ["exp", "rtt_ms", "tcp_cc", "udp_proto", "n_streams", "tcp_mbps", "udp_total_mbps", "udp_mean_stall_pct"]
    done = set()
    if csv_path.exists():
        for r in csv.DictReader(open(csv_path, newline="", encoding="utf-8")):
            done.add((int(r["rtt_ms"]), r["tcp_cc"], r["udp_proto"]))

    jobs = []
    for rtt in (20, 50, 100, 200):
        for cc in ("cubic", "bbr"):
            for up in ("solo", "b1_tuned", "eloquent"):
                if (rtt, cc, up) not in done:
                    jobs.append((rtt, cc, up))
    print(f"\n=== Stage G4 (Linux mixed-RTT fairness 20..200ms, 1 Mbps, 30s): {len(jobs)} jobs pending ===", flush=True)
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
                    rtt, cc, up = jobs[q_idx[0]]
                    q_idx[0] += 1
                G13._apply_clean_bottleneck(wid, 1.0, rtt_ms=float(rtt), qdisc="fifo", queue_pkts=64)
                ns = 0 if up == "solo" else 10
                row = G13._run_one_g1(wid, 1.0, cc, up, ns, 30, 0, cfg_path, trace_path)
                out_r = {
                    "exp": "G4", "rtt_ms": rtt, "tcp_cc": cc, "udp_proto": up, "n_streams": ns,
                    "tcp_mbps": row["tcp_mbps"], "udp_total_mbps": row["udp_total_mbps"],
                    "udp_mean_stall_pct": row["udp_mean_stall_pct"],
                }
                G13._append_fsync(csv_path, fields, [out_r])
                print(f"  [G4] RTT={rtt:>3}ms {cc:5s} {up:8s} -> TCP={out_r['tcp_mbps']} Mbps UDP={out_r['udp_total_mbps']} Mbps", flush=True)

        with ThreadPoolExecutor(max_workers=workers) as ex:
            for f in as_completed([ex.submit(_worker, w) for w in range(workers)]):
                f.result()
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)


def _run_g5(cfg_path: Path) -> None:
    """G5: Queueing delay impact on a latency-sensitive 20 ms probe stream sharing a 1 Mbps FIFO link."""
    csv_path = OUT_DIR / "g5_latency_impact_linux.csv"
    fields = ["scenario", "n_probes", "rtt_mean_ms", "rtt_p50_ms", "rtt_p95_ms", "rtt_p99_ms", "queue_delay_p95_ms"]
    print("\n=== Stage G5 (Linux queueing delay impact on latency-sensitive traffic, 1 Mbps FIFO) ===", flush=True)
    trace_path = PR._medium_traces()[0][0]
    scenarios = ["idle", "b1_tuned_x1", "b1_tuned_x5", "eloquent_x5", "tcp_cubic_bulk"]
    rows = []

    _sudo(["bash", str(NETNS_SCRIPT), "create", "1"])
    try:
        G13._apply_clean_bottleneck(0, 1.0, rtt_ms=50.0, qdisc="fifo", queue_pkts=64)
        for scen in scenarios:
            if PR.STOP_EVENT.is_set():
                break
            threads: List[threading.Thread] = []
            bg_procs: List[subprocess.Popen] = []
            stop_at = time.perf_counter() + 12.0
            stats_sink: List[Dict[str, float]] = []

            if scen in ("b1_tuned_x1", "b1_tuned_x5", "eloquent_x5"):
                proto = "eloquent" if scen.startswith("eloquent") else "b1_tuned"
                ns = 1 if scen.endswith("x1") else 5
                for si in range(ns):
                    th = threading.Thread(
                        target=G13._run_udp_stream_loop,
                        args=(0, si, proto, cfg_path, trace_path, stop_at, stats_sink),
                        daemon=True,
                    )
                    th.start()
                    threads.append(th)
                time.sleep(0.5)
            elif scen == "tcp_cubic_bulk":
                s_p = subprocess.Popen(_sudo_prefix() + ["ip", "netns", "exec", "pub_c0", "iperf3", "-s", "-1", "-B", "10.201.0.2", "-p", "5401"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                time.sleep(0.2)
                c_p = subprocess.Popen(_sudo_prefix() + ["ip", "netns", "exec", "pub_s0", "iperf3", "-c", "10.201.0.2", "-p", "5401", "-t", "12", "-C", "cubic"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                bg_procs.extend([s_p, c_p])
                time.sleep(0.5)

            # Send 300 ICMP probes spaced 30 ms apart (simulating VoIP / video-call pacing)
            p_res = subprocess.run(
                _sudo_prefix() + ["ip", "netns", "exec", "pub_s0", "ping", "-c", "300", "-i", "0.03", "10.201.0.2"],
                capture_output=True, text=True, timeout=25,
            )
            for p in bg_procs:
                if p.poll() is None:
                    p.kill()
            for th in threads:
                th.join(timeout=15.0)

            rtts = sorted(float(m) for m in re.findall(r"time=([0-9.]+)\s*ms", p_res.stdout))
            def _pct(vs, q):
                return vs[min(len(vs) - 1, int(q * (len(vs) - 1)))] if vs else 0.0
            mean_r = sum(rtts) / len(rtts) if rtts else 0.0
            p50 = _pct(rtts, 0.50)
            p95 = _pct(rtts, 0.95)
            p99 = _pct(rtts, 0.99)
            row = {
                "scenario": scen,
                "n_probes": len(rtts),
                "rtt_mean_ms": round(mean_r, 2),
                "rtt_p50_ms": round(p50, 2),
                "rtt_p95_ms": round(p95, 2),
                "rtt_p99_ms": round(p99, 2),
                "queue_delay_p95_ms": round(max(0.0, p95 - 50.0), 2),
            }
            rows.append(row)
            print(f"  [G5] {scen:16s}: mean={mean_r:6.1f}ms p50={p50:6.1f}ms p95={p95:6.1f}ms p99={p99:6.1f}ms (+{row['queue_delay_p95_ms']:5.1f}ms queue)", flush=True)
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)

    with open(csv_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
        fh.flush()
        os.fsync(fh.fileno())
    print(f"Wrote {csv_path}", flush=True)


def main() -> int:
    PR._install_signal_handlers()
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["c7", "g4", "g5", "all"], default="all")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--c7-trials", type=int, default=10)
    ap.add_argument("--config", default=str(ROOT / "configs" / "b1_tuned.json"))
    args = ap.parse_args()
    cfg_path = Path(args.config)
    try:
        if args.stage in ("g5", "all") and not PR.STOP_EVENT.is_set():
            _run_g5(cfg_path)
        if args.stage in ("g4", "all") and not PR.STOP_EVENT.is_set():
            _run_g4(args.workers, cfg_path)
        if args.stage in ("c7", "all") and not PR.STOP_EVENT.is_set():
            _run_c7(args.workers, args.c7_trials, cfg_path)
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
