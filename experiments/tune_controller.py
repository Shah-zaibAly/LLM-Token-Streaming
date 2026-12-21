"""Tune AdaptiveController thresholds on strictly disjoint tuning seeds (1000..1009).

Writes:
    results/tuning_grid.csv
    configs/spec_controller.json    (PDF §4.4 spec defaults: 0.5%, 1.5, 150/400 ms, k_max=10, 120 kbps)
    configs/tuned_controller.json   (winning grid config on tuning seeds 1000..1009)
"""
from __future__ import annotations

import csv
import itertools
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

import controller as C
import netmodel as N
import sim as S
import tokentrace as T

TUNE_CONDS = [1, 4, 6, 7, 10, 11]
TUNE_SEEDS = list(C.TUNING_SEEDS)  # 1000..1009 (disjoint from EVAL_SEEDS 0..29)

LOSS_FLOORS = [0.005, 0.01]
BURST_MULTS = [1.0, 1.5, 2.0]
BUF_PAIRS = [(100.0, 300.0), (150.0, 400.0), (200.0, 500.0)]
K_MAXS = [6, 10]


def main() -> None:
    t0 = time.perf_counter()
    assert set(C.TUNING_SEEDS).isdisjoint(set(C.EVAL_SEEDS)), "tuning and eval seeds must be disjoint"

    tdir = ROOT / "traces" if any((ROOT / "traces").glob("*.json")) else ROOT / "traces_synthetic"
    traces = [t for t in T.load_dir(tdir) if t.length_class == "medium"]
    if not traces:
        raise SystemExit(f"no medium traces in {tdir}")
    conds = [N.condition_by_id(cid) for cid in TUNE_CONDS]
    print(f"Tuning on {tdir} ({len(traces)} medium traces, TUNING_SEEDS={TUNE_SEEDS[0]}..{TUNE_SEEDS[-1]})")

    # Save exact PDF §4.4 spec defaults (with token bucket ON by default)
    spec_cfg = C.ControllerConfig()
    spec_path = ROOT / "configs" / "spec_controller.json"
    spec_cfg.to_json(spec_path)
    print(
        f"Spec defaults -> {spec_path}: lf={spec_cfg.loss_floor}, bm={spec_cfg.burst_mult}, "
        f"buf=({spec_cfg.buf_low_ms},{spec_cfg.buf_high_ms}), k_max={spec_cfg.k_max}, "
        f"rate_limit_bps={spec_cfg.rate_limit_bps}, prebuf_ms={spec_cfg.prebuf_ms}"
    )

    # Baseline redundancy budget: fixed4 (paced, same shared pacer) on tuning seeds
    f4_stalls, f4_reds = [], []
    for cond in conds:
        for s in TUNE_SEEDS:
            tr = traces[s % len(traces)]
            m = S.run_udp_v2(tr, cond, s, "fixed4", cfg=spec_cfg, paced=True).metrics()
            f4_stalls.append(m["stall_ratio"])
            f4_reds.append(m["redundancy"])
    f4_mean_stall = sum(f4_stalls) / len(f4_stalls)
    f4_mean_red = sum(f4_reds) / len(f4_reds)
    print(f"Baseline fixed4 (paced, tuning seeds): mean stall={f4_mean_stall*100:.3f}%, mean red={f4_mean_red:.3f}")

    # Evaluate exact grid
    rows = []
    grid = list(itertools.product(LOSS_FLOORS, BURST_MULTS, BUF_PAIRS, K_MAXS))
    for gi, (lf, bm, (bl, bh), km) in enumerate(grid, 1):
        cfg = C.ControllerConfig(
            loss_floor=lf,
            burst_mult=bm,
            buf_low_ms=bl,
            buf_high_ms=bh,
            k_max=km,
        )
        stalls, underruns, reds, ttfts, ttlts, sheds = [], [], [], [], [], []
        for cond in conds:
            for s in TUNE_SEEDS:
                tr = traces[s % len(traces)]
                m = S.run_udp_v2(tr, cond, s, "full", cfg=cfg, paced=True).metrics()
                stalls.append(m["stall_ratio"])
                underruns.append(m.get("underrun_ratio", 0.0))
                reds.append(m["redundancy"])
                ttfts.append(m["ttft_s"])
                ttlts.append(m["ttlt_s"])
                sheds.append(m.get("redundancy_dropped_by_bucket", 0.0))
        mu_stall = sum(stalls) / len(stalls)
        mu_red = sum(reds) / len(reds)
        rows.append(
            dict(
                seed_set=f"tuning_{TUNE_SEEDS[0]}_{TUNE_SEEDS[-1]}",
                loss_floor=lf,
                burst_mult=bm,
                buf_low_ms=bl,
                buf_high_ms=bh,
                k_max=km,
                rate_limit_bps=cfg.rate_limit_bps,
                mean_stall_ratio=mu_stall,
                mean_underrun_ratio=sum(underruns) / len(underruns),
                mean_redundancy=mu_red,
                mean_ttft_s=sum(ttfts) / len(ttfts),
                mean_ttlt_s=sum(ttlts) / len(ttlts),
                mean_shed=sum(sheds) / len(sheds),
                feasible=mu_red <= f4_mean_red,
            )
        )
        if gi % 9 == 0 or gi == len(grid):
            print(f"  grid {gi}/{len(grid)} done ({time.perf_counter()-t0:.1f}s)", flush=True)

    out_res = ROOT / "results"
    out_res.mkdir(parents=True, exist_ok=True)
    grid_path = out_res / "tuning_grid.csv"
    with open(grid_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    feasible_rows = [r for r in rows if r["feasible"]]
    pool = feasible_rows if feasible_rows else rows
    pool.sort(key=lambda r: (r["mean_stall_ratio"], r["mean_redundancy"], r["mean_ttft_s"]))
    best = pool[0]

    best_cfg = C.ControllerConfig(
        loss_floor=best["loss_floor"],
        burst_mult=best["burst_mult"],
        buf_low_ms=best["buf_low_ms"],
        buf_high_ms=best["buf_high_ms"],
        k_max=int(best["k_max"]),
    )
    cfg_path = ROOT / "configs" / "tuned_controller.json"
    best_cfg.to_json(cfg_path)

    print(f"\nFeasible configs (red <= {f4_mean_red:.3f}): {len(feasible_rows)}/{len(rows)}")
    print(f"Selected tuned config -> {cfg_path}:")
    print(
        f"  lf={best['loss_floor']}, bm={best['burst_mult']}, "
        f"buf=({best['buf_low_ms']:.0f},{best['buf_high_ms']:.0f}) ms, k_max={best['k_max']}, "
        f"rate_limit={best['rate_limit_bps']:.0f} bps"
    )
    print(
        f"  tuning mean stall={best['mean_stall_ratio']*100:.3f}%, "
        f"red={best['mean_redundancy']:.3f}, ttft={best['mean_ttft_s']*1000:.1f} ms, "
        f"ttlt={best['mean_ttlt_s']:.2f} s, shed={best['mean_shed']:.1f}"
    )
    # Also show spec row for honest comparison
    spec_row = next(
        (r for r in rows if r["loss_floor"] == 0.005 and r["burst_mult"] == 1.5 and r["buf_low_ms"] == 150.0 and r["buf_high_ms"] == 400.0 and r["k_max"] == 10),
        None,
    )
    if spec_row:
        print(
            f"Spec default row (tuning seeds): "
            f"stall={spec_row['mean_stall_ratio']*100:.3f}%, red={spec_row['mean_redundancy']:.3f}, "
            f"ttft={spec_row['mean_ttft_s']*1000:.1f} ms, shed={spec_row['mean_shed']:.1f}"
        )
    print(f"Wrote {grid_path}, {spec_path}, {cfg_path} in {time.perf_counter()-t0:.1f}s")


if __name__ == "__main__":
    main()
