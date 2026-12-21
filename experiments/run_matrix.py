"""Resumable Linux experiment matrix runner (PDF section 8, step 4.2).

Presets
-------
    --preset quick    conds [1, 6, 7], 6 protocols, 5 trials (~5-7 min)
    --preset tonight  conds [1, 4, 6, 7, 10, 11], 7 protocols, 10 trials (~25-30 min)
    --preset full     all 11 conds, 9 protocols, 10 trials (~65 min)

Examples (on Musa's Ubuntu laptop)
----------------------------------
    sudo -v
    python3 experiments/run_matrix.py --preset tonight --iface lo
    python3 experiments/run_matrix.py --preset quick --no-netem --trials 1 --conds 1
"""
from __future__ import annotations

import argparse
import csv
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Set, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

import controller as C
import metrics as M
import netmodel as N
import realrun
import tcp_sse
import tokentrace as T

PRESETS = {
    "quick": (
        [1, 6, 7],
        ["tcp_cubic", "tcp_bbr", "eloquent", "fixed4", "adaptive_only", "full"],
        5,
    ),
    "tonight": (
        [1, 4, 6, 7, 10, 11],
        ["tcp_cubic", "tcp_bbr", "eloquent", "fixed4", "adaptive_only", "pacing_only", "full"],
        10,
    ),
    "full": (
        [c.id for c in N.CONDITIONS],
        ["tcp_cubic", "tcp_bbr", "eloquent", "fixed2", "fixed4", "fixed8", "adaptive_only", "pacing_only", "full"],
        10,
    ),
}

FIELDNAMES = [
    "cond",
    "cond_label",
    "protocol",
    "trial",
    "trace",
    "stall_ratio",
    "underrun_ratio",
    "stall_count",
    "max_stall_s",
    "qoe",
    "qoe_paced",
    "late_share",
    "ttft_s",
    "jitter_ms",
    "redundancy",
    "wire_bytes_per_token",
    "delivered_fraction",
    "wall_s",
]


def _netem(iface: str, arg: str) -> None:
    script = HERE / "netem_setup.sh"
    subprocess.run(["sudo", "bash", str(script), iface, str(arg)], check=True)


def _load_done(csv_path: Path) -> Set[Tuple[int, str, int]]:
    done: Set[Tuple[int, str, int]] = set()
    if not csv_path.exists():
        return done
    with open(csv_path, "r", newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            done.add((int(row["cond"]), row["protocol"], int(row["trial"])))
    return done


def _run_one(proto: str, trace: T.Trace, cond: N.Condition, cfg: C.ControllerConfig, speed: float, timeout_s: float, trial: int):
    if proto == "tcp_cubic":
        return tcp_sse.run_tcp_real(trace, cc="cubic", speed=speed, rtt_ms=cond.rtt_ms, timeout_s=timeout_s)
    if proto == "tcp_bbr":
        return tcp_sse.run_tcp_real(trace, cc="bbr", speed=speed, rtt_ms=cond.rtt_ms, timeout_s=timeout_s)
    return realrun.run_udp_real(
        trace,
        proto,
        cfg=cfg,
        speed=speed,
        rtt_ms=cond.rtt_ms,
        timeout_s=timeout_s,
        session_id=(cond.id * 100 + trial) & 0xFFFF,
    )


def _write_summary_and_compare(runs_path: Path, summ_path: Path, sim_summ_path: Path) -> None:
    with open(runs_path, "r", newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        return
    grp = defaultdict(list)
    for r in rows:
        grp[(int(r["cond"]), r["protocol"])].append(r)

    summ = []
    for (cid, proto), rs in sorted(grp.items()):
        d = dict(cond=cid, cond_label=rs[0]["cond_label"], protocol=proto, n=len(rs))
        for k in ("stall_ratio", "underrun_ratio", "qoe", "qoe_paced", "redundancy", "wire_bytes_per_token", "ttft_s", "jitter_ms", "delivered_fraction"):
            vals = [float(r[k]) for r in rs]
            mu, hw = M.mean_ci95(vals)
            d[k] = mu
            d[k + "_ci"] = hw
        summ.append(d)

    with open(summ_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(summ[0]))
        w.writeheader()
        w.writerows(summ)

    print(f"\nWrote summary -> {summ_path}")
    print(f"{'cond':>4}  {'protocol':14s}  {'n':>2}  {'stall%':>12s}  {'red':>6s}  {'ttft_ms':>7s}  {'deliv':>5s}")
    for d in summ:
        print(
            f"{d['cond']:>4}  {d['protocol']:14s}  {d['n']:>2}  "
            f"{d['stall_ratio']*100:5.2f}±{d['stall_ratio_ci']*100:4.2f}%  "
            f"{d['redundancy']:6.2f}  {d['ttft_s']*1000:7.1f}  {d['delivered_fraction']:5.2f}"
        )

    if sim_summ_path.exists():
        sim_map: Dict[Tuple[int, str], dict] = {}
        with open(sim_summ_path, "r", newline="", encoding="utf-8") as fh:
            for sr in csv.DictReader(fh):
                sim_map[(int(sr["cond"]), sr["protocol"])] = sr
        print("\nSimulator vs Real-Socket Validation (stall% | red):")
        print(f"{'cond':>4}  {'protocol':14s}  {'real':>18s}  {'simulator':>18s}")
        for d in summ:
            sim_key = (d["cond"], "tcp" if d["protocol"] in ("tcp_cubic", "tcp_bbr") else d["protocol"])
            sr = sim_map.get(sim_key)
            if sr:
                print(
                    f"{d['cond']:>4}  {d['protocol']:14s}  "
                    f"{d['stall_ratio']*100:5.2f}% | r{d['redundancy']:4.2f}     "
                    f"{float(sr['stall_ratio'])*100:5.2f}% | r{float(sr['redundancy']):4.2f}"
                )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--preset", default="tonight", choices=list(PRESETS))
    ap.add_argument("--conds", nargs="*", type=int, default=None)
    ap.add_argument("--protos", nargs="*", default=None)
    ap.add_argument("--trials", type=int, default=None)
    ap.add_argument("--iface", default="lo")
    ap.add_argument("--no-netem", action="store_true")
    ap.add_argument("--config", default=str(ROOT / "configs" / "tuned_controller.json"))
    ap.add_argument("--traces", default=None)
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--timeout-s", type=float, default=30.0)
    ap.add_argument("--out", default=str(ROOT / "results" / "linux_matrix_runs.csv"))
    args = ap.parse_args()

    p_conds, p_protos, p_trials = PRESETS[args.preset]
    cond_ids = args.conds if args.conds else p_conds
    protos = args.protos if args.protos else p_protos
    trials = args.trials if args.trials is not None else p_trials

    tdir = Path(args.traces) if args.traces else (ROOT / "traces" if any((ROOT / "traces").glob("*.json")) else ROOT / "traces_synthetic")
    traces = [t for t in T.load_dir(tdir) if t.length_class == "medium"]
    if not traces:
        raise SystemExit(f"no medium traces in {tdir}")

    cfg_path = Path(args.config)
    cfg = C.ControllerConfig.from_json(cfg_path) if cfg_path.exists() else C.ControllerConfig()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    done = _load_done(out_path)
    write_header = not out_path.exists() or out_path.stat().st_size == 0

    total = len(cond_ids) * len(protos) * trials
    skipped = sum(1 for cid in cond_ids for p in protos for tr in range(trials) if (cid, p, tr) in done)
    print(f"Matrix preset={args.preset}: {len(cond_ids)} conds x {len(protos)} protos x {trials} trials = {total} runs ({skipped} already done)")
    print(f"Traces: {tdir} ({len(traces)} medium), netem={'OFF' if args.no_netem else args.iface}, out={out_path}")

    with open(out_path, "a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDNAMES)
        if write_header:
            w.writeheader()
            fh.flush()

        for cid in cond_ids:
            cond = N.condition_by_id(cid)
            pending = [(p, tr) for p in protos for tr in range(trials) if (cid, p, tr) not in done]
            if not pending:
                continue
            try:
                if not args.no_netem:
                    _netem(args.iface, str(cid))
                for proto, trial in pending:
                    tr = traces[trial % len(traces)]
                    t_start = time.perf_counter()
                    res = _run_one(proto, tr, cond, cfg, args.speed, args.timeout_s, trial)
                    wall_s = time.perf_counter() - t_start
                    m = res.metrics()
                    row = dict(
                        cond=cid,
                        cond_label=cond.label(),
                        protocol=proto,
                        trial=trial,
                        trace=f"{tr.model}_{tr.length_class}_{tr.run}",
                        stall_ratio=m["stall_ratio"],
                        underrun_ratio=m.get("underrun_ratio", 0.0),
                        stall_count=m["stall_count"],
                        max_stall_s=m["max_stall_s"],
                        qoe=m["qoe"],
                        qoe_paced=m.get("qoe_paced", 0.0),
                        late_share=m["late_share"],
                        ttft_s=m["ttft_s"],
                        jitter_ms=m["jitter_ms"],
                        redundancy=m["redundancy"],
                        wire_bytes_per_token=m["wire_bytes_per_token"],
                        delivered_fraction=m["delivered_fraction"],
                        wall_s=round(wall_s, 3),
                    )
                    w.writerow(row)
                    fh.flush()
                    print(
                        f"  c{cid:02d} {proto:14s} t{trial:02d}: "
                        f"stall={m['stall_ratio']*100:5.2f}% red={m['redundancy']:4.2f} "
                        f"ttft={m['ttft_s']*1000:5.1f}ms ({wall_s:.1f}s)",
                        flush=True,
                    )
            finally:
                if not args.no_netem:
                    _netem(args.iface, "clear")

    summ_path = out_path.with_name(out_path.stem.replace("_runs", "") + "_summary.csv")
    _write_summary_and_compare(out_path, summ_path, ROOT / "results" / "phase3_summary.csv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
