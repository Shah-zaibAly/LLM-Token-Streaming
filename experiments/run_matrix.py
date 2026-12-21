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
import pacer
import realrun
import sim as S
import tcp_sse
import tokentrace as T

PRESETS = {
    "quick": (
        [1, 6, 7],
        ["tcp_cubic", "tcp_bbr", "eloquent", "fixed4", "full"],
        5,
    ),
    "tonight": (
        [1, 4, 6, 7, 10, 11],
        ["tcp_cubic", "tcp_bbr", "eloquent", "fixed4", "full"],
        10,
    ),
    "full": (
        [c.id for c in N.CONDITIONS],
        ["tcp_cubic", "tcp_bbr", "eloquent", "fixed2", "fixed4", "fixed8", "full"],
        10,
    ),
}

DISPLAY_MODES = ["raw", "paced"]

FIELDNAMES = [
    "cond",
    "cond_label",
    "protocol",
    "display_mode",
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
    "ttlt_s",
    "jitter_ms",
    "redundancy",
    "wire_bytes_per_token",
    "delivered_fraction",
    "mean_k",
    "peak_buffer_ms",
    "wall_s",
]


def _netem(iface: str, arg: str) -> None:
    script = HERE / "netem_setup.sh"
    subprocess.run(["sudo", "bash", str(script), iface, str(arg)], check=True)


def _load_done(csv_path: Path) -> Set[Tuple[int, str, str, int]]:
    done: Set[Tuple[int, str, str, int]] = set()
    if not csv_path.exists():
        return done
    with open(csv_path, "r", newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            dmode = row.get("display_mode") or "raw"
            done.add((int(row["cond"]), row["protocol"], dmode, int(row["trial"])))
    return done


def _apply_shared_pacer(res: S.RunResult, trace: T.Trace, cond: N.Condition, cfg: C.ControllerConfig, speed: float) -> S.RunResult:
    """Apply the identical shared playout pacer to a raw RunResult's in-order timeline."""
    trace_rate = trace.mean_rate_tps() * speed
    display_rate = max(1.0, cfg.display_rate_ratio * trace_rate) if trace_rate > 0 else 20.0
    pr = pacer.pace_timeline(res.log.display_t, display_rate, cfg.prebuf_ms)
    paced_log = M.SessionLog(
        request_t=res.log.request_t,
        gen_t=list(res.log.gen_t),
        display_t=pr.display_t,
        bytes_sent=res.log.bytes_sent,
        unique_bytes=res.log.unique_bytes,
    )
    extra = dict(res.extra)
    pm = M.compute_paced_metrics(
        paced_log,
        display_rate,
        cond.rtt_ms / 2000.0,
        underrun_count=pr.underrun_count,
        underrun_time_s=pr.underrun_time_s,
    )
    extra.update(pm)
    extra["prebuf_chosen_ms"] = float(cfg.prebuf_ms)
    extra["peak_buffer_ms"] = float(pr.peak_buffer_ms)
    return S.RunResult(paced_log, res.ideal_t, extra, res.traces)


def _run_proto_modes(
    proto: str,
    modes_needed: List[str],
    trace: T.Trace,
    cond: N.Condition,
    cfg: C.ControllerConfig,
    speed: float,
    timeout_s: float,
    trial: int,
) -> List[Tuple[str, S.RunResult, float]]:
    """Run real sockets for `proto` and return [(display_mode, RunResult, wall_s), ...].

    Buffer-aware `full` runs separate sockets for `raw` vs `paced` because live
    receiver buffer feedback alters sender k(t). Non-buffer-aware protocols
    (TCP, Eloquent, fixed-k, adaptive_only) run once and evaluate both `raw`
    and shared-`paced` identically via `pacer.pace_timeline()`.
    """
    out: List[Tuple[str, S.RunResult, float]] = []
    if proto == "full":
        for dmode in modes_needed:
            t0 = time.perf_counter()
            res = realrun.run_udp_real(
                trace,
                "full",
                cfg=cfg,
                speed=speed,
                rtt_ms=cond.rtt_ms,
                timeout_s=timeout_s,
                session_id=(cond.id * 100 + trial * 2 + (1 if dmode == "paced" else 0)) & 0xFFFF,
                paced=(dmode == "paced"),
            )
            out.append((dmode, res, time.perf_counter() - t0))
        return out

    if proto == "pacing_only":
        if "paced" in modes_needed:
            t0 = time.perf_counter()
            res = realrun.run_udp_real(
                trace,
                "pacing_only",
                cfg=cfg,
                speed=speed,
                rtt_ms=cond.rtt_ms,
                timeout_s=timeout_s,
                session_id=(cond.id * 100 + trial) & 0xFFFF,
                paced=True,
            )
            out.append(("paced", res, time.perf_counter() - t0))
        return out

    # Non-buffer-aware protocols: single real-socket run + shared pacer post-processing
    t0 = time.perf_counter()
    if proto == "tcp_cubic":
        raw_res = tcp_sse.run_tcp_real(trace, cc="cubic", speed=speed, rtt_ms=cond.rtt_ms, timeout_s=timeout_s)
    elif proto == "tcp_bbr":
        raw_res = tcp_sse.run_tcp_real(trace, cc="bbr", speed=speed, rtt_ms=cond.rtt_ms, timeout_s=timeout_s)
    else:
        raw_res = realrun.run_udp_real(
            trace,
            proto,
            cfg=cfg,
            speed=speed,
            rtt_ms=cond.rtt_ms,
            timeout_s=timeout_s,
            session_id=(cond.id * 100 + trial) & 0xFFFF,
            paced=False,
        )
    wall_s = time.perf_counter() - t0
    if "raw" in modes_needed:
        out.append(("raw", raw_res, wall_s))
    if "paced" in modes_needed:
        paced_res = _apply_shared_pacer(raw_res, trace, cond, cfg, speed)
        out.append(("paced", paced_res, wall_s))
    return out


def _write_summary_and_compare(runs_path: Path, summ_path: Path, sim_summ_path: Path) -> None:
    with open(runs_path, "r", newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        return
    grp = defaultdict(list)
    for r in rows:
        dmode = r.get("display_mode") or "raw"
        grp[(int(r["cond"]), r["protocol"], dmode)].append(r)

    summ = []
    for (cid, proto, dmode), rs in sorted(grp.items()):
        d = dict(cond=cid, cond_label=rs[0]["cond_label"], protocol=proto, display_mode=dmode, n=len(rs))
        for k in (
            "stall_ratio",
            "underrun_ratio",
            "qoe",
            "qoe_paced",
            "redundancy",
            "wire_bytes_per_token",
            "ttft_s",
            "ttlt_s",
            "jitter_ms",
            "delivered_fraction",
            "mean_k",
            "peak_buffer_ms",
        ):
            vals = [float(r[k]) for r in rs if r.get(k) not in (None, "")]
            mu, hw = M.mean_ci95(vals) if vals else (0.0, 0.0)
            d[k] = mu
            d[k + "_ci"] = hw
        summ.append(d)

    with open(summ_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(summ[0]))
        w.writeheader()
        w.writerows(summ)

    print(f"\nWrote summary -> {summ_path}")
    print(f"{'cond':>4}  {'mode':5s}  {'protocol':12s}  {'n':>2}  {'stall%':>12s}  {'red':>6s}  {'ttft_ms':>7s}  {'ttlt_s':>6s}  {'deliv':>5s}")
    for d in summ:
        print(
            f"{d['cond']:>4}  {d['display_mode']:5s}  {d['protocol']:12s}  {d['n']:>2}  "
            f"{d['stall_ratio']*100:5.2f}±{d['stall_ratio_ci']*100:4.2f}%  "
            f"{d['redundancy']:6.2f}  {d['ttft_s']*1000:7.1f}  {d['ttlt_s']:6.2f}  {d['delivered_fraction']:5.2f}"
        )

    if sim_summ_path.exists():
        sim_map: Dict[Tuple[int, str, str], dict] = {}
        with open(sim_summ_path, "r", newline="", encoding="utf-8") as fh:
            for sr in csv.DictReader(fh):
                sim_map[(int(sr["cond"]), sr["protocol"], sr.get("display_mode", "raw"))] = sr
        print("\nSimulator vs Real-Socket Validation (stall% | red):")
        print(f"{'cond':>4}  {'mode':5s}  {'protocol':12s}  {'real':>18s}  {'simulator':>18s}")
        for d in summ:
            sim_proto = (
                "tcp"
                if d["protocol"] in ("tcp_cubic", "tcp_bbr")
                else ("full_k10" if d["protocol"] == "full" else d["protocol"])
            )
            sr = sim_map.get((d["cond"], sim_proto, d["display_mode"]))
            if sr:
                print(
                    f"{d['cond']:>4}  {d['display_mode']:5s}  {d['protocol']:12s}  "
                    f"{d['stall_ratio']*100:5.2f}% | r{d['redundancy']:4.2f}     "
                    f"{float(sr['stall_ratio'])*100:5.2f}% | r{float(sr['redundancy']):4.2f}"
                )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--preset", default="tonight", choices=list(PRESETS))
    ap.add_argument("--conds", nargs="*", type=int, default=None)
    ap.add_argument("--protos", nargs="*", default=None)
    ap.add_argument("--display-modes", nargs="*", default=None, choices=DISPLAY_MODES)
    ap.add_argument("--trials", type=int, default=None)
    ap.add_argument("--iface", default="lo")
    ap.add_argument("--no-netem", action="store_true")
    ap.add_argument("--config", default=str(ROOT / "configs" / "spec_controller.json"))
    ap.add_argument("--traces", default=None)
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--timeout-s", type=float, default=30.0)
    ap.add_argument("--out", default=str(ROOT / "results" / "linux_matrix_runs.csv"))
    args = ap.parse_args()

    p_conds, p_protos, p_trials = PRESETS[args.preset]
    cond_ids = args.conds if args.conds else p_conds
    protos = args.protos if args.protos else p_protos
    dmodes = args.display_modes if args.display_modes else list(DISPLAY_MODES)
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

    total = sum(
        1
        for cid in cond_ids
        for p in protos
        for dm in (["paced"] if p == "pacing_only" else dmodes)
        for tr in range(trials)
    )
    skipped = sum(
        1
        for cid in cond_ids
        for p in protos
        for dm in (["paced"] if p == "pacing_only" else dmodes)
        for tr in range(trials)
        if (cid, p, dm, tr) in done
    )
    print(f"Matrix preset={args.preset}: {len(cond_ids)} conds x {len(protos)} protos x modes={dmodes} x {trials} trials = {total} rows ({skipped} already done)")
    print(f"Config: {cfg_path.name} (k_max={cfg.k_max}, rate_limit_bps={cfg.rate_limit_bps}, prebuf_ms={cfg.prebuf_ms})")
    print(f"Traces: {tdir} ({len(traces)} medium), netem={'OFF' if args.no_netem else args.iface}, out={out_path}")

    with open(out_path, "a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDNAMES)
        if write_header:
            w.writeheader()
            fh.flush()

        for cid in cond_ids:
            cond = N.condition_by_id(cid)
            pending_pairs = []
            for p in protos:
                p_modes = ["paced"] if p == "pacing_only" else dmodes
                for tr_idx in range(trials):
                    needed = [dm for dm in p_modes if (cid, p, dm, tr_idx) not in done]
                    if needed:
                        pending_pairs.append((p, tr_idx, needed))
            if not pending_pairs:
                continue
            try:
                if not args.no_netem:
                    _netem(args.iface, str(cid))
                for proto, trial, needed_modes in pending_pairs:
                    tr = traces[trial % len(traces)]
                    results = _run_proto_modes(proto, needed_modes, tr, cond, cfg, args.speed, args.timeout_s, trial)
                    for dmode, res, wall_s in results:
                        m = res.metrics()
                        row = dict(
                            cond=cid,
                            cond_label=cond.label(),
                            protocol=proto,
                            display_mode=dmode,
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
                            ttlt_s=m.get("ttlt_s", 0.0),
                            jitter_ms=m["jitter_ms"],
                            redundancy=m["redundancy"],
                            wire_bytes_per_token=m["wire_bytes_per_token"],
                            delivered_fraction=m["delivered_fraction"],
                            mean_k=m.get("mean_k", 0.0),
                            peak_buffer_ms=m.get("peak_buffer_ms", 0.0),
                            wall_s=round(wall_s, 3),
                        )
                        w.writerow(row)
                        fh.flush()
                        print(
                            f"  c{cid:02d} {proto:10s} [{dmode:5s}] t{trial:02d}: "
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
