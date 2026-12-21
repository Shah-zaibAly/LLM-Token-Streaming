"""Fairness test: competing iperf3 TCP CUBIC vs UDP token stream (PDF section 8, step 4.3).

On Linux (with iperf3 + tc netem):
    python3 experiments/fairness_test.py --iface lo --cond 11 --duration 10

Quick simulator-based bandwidth-share estimate (no iperf3 required):
    python experiments/fairness_test.py --sim-only

Outputs: results/fairness_results.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

import controller as C
import metrics as M
import netmodel as N
import realrun
import sim as S
import tokentrace as T


def _netem(iface: str, arg: str) -> None:
    subprocess.run(["sudo", "bash", str(HERE / "netem_setup.sh"), iface, str(arg)], check=True)


def _run_sim_only(cfg: C.ControllerConfig, out_path: Path) -> int:
    tdir = ROOT / "traces" if any((ROOT / "traces").glob("*.json")) else ROOT / "traces_synthetic"
    traces = [t for t in T.load_dir(tdir) if t.length_class == "medium"]
    cond = N.condition_by_id(11)  # 1 Mbps bottleneck, GE 5% burst 4, RTT 50 ms
    bw_mbps = cond.bw_mbps or 1.0
    rows = []
    for mode in ("full", "eloquent"):
        wire_bps_list = []
        for s in range(10):
            tr = traces[s % len(traces)]
            res = S.run_udp_v2(tr, cond, s, mode, cfg=cfg)
            dur = max(1e-3, tr.duration_s())
            wire_bps_list.append(res.log.bytes_sent * 8.0 / dur)
        udp_mbps = (sum(wire_bps_list) / len(wire_bps_list)) / 1e6
        tcp_est_mbps = max(0.0, bw_mbps - udp_mbps)
        retention_pct = (tcp_est_mbps / bw_mbps) * 100.0
        # NOTE: For asymmetric demand (LLM stream << 1 Mbps link), standard Jain
        # compares allocated shares vs equal split; also report TCP retention %.
        j_raw = M.jain_index(tcp_est_mbps, udp_mbps)
        rows.append(
            dict(
                source="sim_wire_budget",
                mode=mode,
                link_mbps=bw_mbps,
                tcp_solo_mbps=round(bw_mbps, 4),
                tcp_with_udp_mbps=round(tcp_est_mbps, 4),
                udp_mbps=round(udp_mbps, 4),
                tcp_retention_pct=round(retention_pct, 2),
                jain_index=round(j_raw, 4),
            )
        )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print("Simulator-based 1 Mbps link budget (NOT real iperf3; run without --sim-only on Linux):")
    for r in rows:
        print(
            f"  {r['mode']:10s}: UDP={r['udp_mbps']*1000:5.1f} kbps  "
            f"TCP_headroom={r['tcp_with_udp_mbps']*1000:6.1f} kbps  "
            f"TCP_retention={r['tcp_retention_pct']:5.2f}%  Jain={r['jain_index']:.4f}"
        )
    print(f"Wrote {out_path}")
    return 0


def _loop_udp(trace: T.Trace, mode: str, cfg: C.ControllerConfig, stop_evt: threading.Event, total_bytes: list, rtt_ms: float) -> None:
    sid = 1
    while not stop_evt.is_set():
        res = realrun.run_udp_real(trace, mode, cfg=cfg, rtt_ms=rtt_ms, timeout_s=15.0, session_id=sid)
        total_bytes[0] += res.log.bytes_sent
        sid += 1


def _run_iperf(port: int, duration: int) -> float:
    proc = subprocess.run(
        ["iperf3", "-c", "127.0.0.1", "-p", str(port), "-C", "cubic", "-t", str(duration), "-J"],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    end = data["end"]
    # Use sum_received (actual delivered throughput across netem bottleneck)
    # rather than sum_sent (which includes data still sitting in kernel TCP send buffers).
    bps = end.get("sum_received", end.get("sum_sent", {})).get("bits_per_second", 0.0)
    return float(bps) / 1e6


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iface", default="lo")
    ap.add_argument("--cond", type=int, default=11)
    ap.add_argument("--duration", type=int, default=10)
    ap.add_argument("--port", type=int, default=5201)
    ap.add_argument("--config", default=str(ROOT / "configs" / "spec_controller.json"))
    ap.add_argument("--out", default=str(ROOT / "results" / "fairness_results.csv"))
    ap.add_argument("--sim-only", action="store_true")
    args = ap.parse_args()

    cfg_path = Path(args.config)
    cfg = C.ControllerConfig.from_json(cfg_path) if cfg_path.exists() else C.ControllerConfig()
    out_path = Path(args.out)

    if args.sim_only or shutil.which("iperf3") is None:
        if not args.sim_only:
            print("iperf3 not found; falling back to --sim-only mode.")
        return _run_sim_only(cfg, out_path)

    tdir = ROOT / "traces" if any((ROOT / "traces").glob("*.json")) else ROOT / "traces_synthetic"
    traces = [t for t in T.load_dir(tdir) if t.length_class == "medium"]
    tr = traces[0]
    cond = N.condition_by_id(args.cond)

    # Respect configured rate limit (120 kbps in spec_controller.json); only set fallback if disabled
    full_cfg = C.ControllerConfig(**vars(cfg))
    if not full_cfg.rate_limit_bps:
        full_cfg.rate_limit_bps = 120_000.0

    srv = subprocess.Popen(["iperf3", "-s", "-p", str(args.port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    rows = []
    try:
        time.sleep(0.5)
        _netem(args.iface, str(args.cond))
        tcp_solo = _run_iperf(args.port, args.duration)
        print(f"TCP CUBIC solo: {tcp_solo:.3f} Mbps")

        for mode, mcfg in (("full", full_cfg), ("eloquent", cfg)):
            stop_evt = threading.Event()
            total_bytes = [0]
            bg = threading.Thread(target=_loop_udp, args=(tr, mode, mcfg, stop_evt, total_bytes, cond.rtt_ms), daemon=True)
            bg.start()
            t0 = time.perf_counter()
            tcp_with = _run_iperf(args.port, args.duration)
            elapsed = max(1e-3, time.perf_counter() - t0)
            stop_evt.set()
            bg.join(timeout=5.0)
            udp_mbps = (total_bytes[0] * 8.0 / elapsed) / 1e6
            retention_pct = (tcp_with / tcp_solo * 100.0) if tcp_solo > 0 else 0.0
            j = M.jain_index(tcp_with, udp_mbps)
            print(f"With {mode:10s}: TCP={tcp_with:.3f} Mbps ({retention_pct:.1f}% retained), UDP={udp_mbps:.3f} Mbps, Jain={j:.4f}")
            rows.append(
                dict(
                    source="iperf3_netem",
                    mode=mode,
                    link_mbps=cond.bw_mbps or 1.0,
                    tcp_solo_mbps=round(tcp_solo, 4),
                    tcp_with_udp_mbps=round(tcp_with, 4),
                    udp_mbps=round(udp_mbps, 4),
                    tcp_retention_pct=round(retention_pct, 2),
                    jain_index=round(j, 4),
                )
            )
    finally:
        _netem(args.iface, "clear")
        srv.terminate()
        srv.wait(timeout=3)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"Wrote {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
