"""Tune AdaptiveController thresholds on a disjoint set of seeds (PDF step 3.5).

Uses tuning seeds 1000..1009 (strictly separate from final evaluation seeds 0..29).

Grid:
    loss_floor   in [0.005, 0.01]
    burst_mult   in [1.0, 1.5, 2.0]
    (buf_low, buf_high) in [(100, 300), (150, 400), (200, 500)]
    k_max        in [6, 9]

Conditions: [1, 4, 6, 7, 10, 11] (6 representative conditions).
Selection rule: lowest mean stall_ratio subject to mean redundancy <= fixed4
baseline mean redundancy on the same tuning seeds (tie-break: lower redundancy,
then lower ttft_s).

Outputs:
    results/tuning_grid.csv
    configs/tuned_controller.json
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
TUNE_SEEDS = list(range(1000, 1010))

LOSS_FLOORS = [0.005, 0.01]
BURST_MULTS = [1.0, 1.5, 2.0]
BUF_PAIRS = [(100.0, 300.0), (150.0, 400.0), (200.0, 500.0)]
K_MAXS = [6, 9]


def main() -> None:
    t0 = time.perf_counter()
    tdir = ROOT / "traces" if any((ROOT / "traces").glob("*.json")) else ROOT / "traces_synthetic"
    traces = [t for t in T.load_dir(tdir) if t.length_class == "medium"]
    if not traces:
        raise SystemExit(f"no medium traces in {tdir}")
    conds = [N.condition_by_id(cid) for cid in TUNE_CONDS]
    print(f"Tuning on {tdir} ({len(traces)} medium traces, seeds {TUNE_SEEDS[0]}..{TUNE_SEEDS[-1]})")

    # Baseline redundancy budget: fixed4 on identical tuning conditions & seeds
    base_cfg = C.ControllerConfig()
    f4_stalls, f4_reds, f4_ttfts, f4_underruns = [], [], [], []
    for cond in conds:
        for s in TUNE_SEEDS:
            tr = traces[s % len(traces)]
            m = S.run_udp_v2(tr, cond, s, "fixed4", cfg=base_cfg).metrics()
            f4_stalls.append(m["stall_ratio"])
            f4_reds.append(m["redundancy"])
            f4_ttfts.append(m["ttft_s"])
            f4_underruns.append(m.get("underrun_ratio", 0.0))
    fixed4_mean_stall = sum(f4_stalls) / len(f4_stalls)
    fixed4_mean_red = sum(f4_reds) / len(f4_reds)
    print(f"Baseline fixed4 (tuning seeds): mean stall={fixed4_mean_stall*100:.3f}%, mean red={fixed4_mean_red:.3f}")

    # Baseline eloquent for reference
    el_stalls, el_reds = [], []
    for cond in conds:
        for s in TUNE_SEEDS:
            tr = traces[s % len(traces)]
            m = S.run_udp_v2(tr, cond, s, "eloquent", cfg=base_cfg).metrics()
            el_stalls.append(m["stall_ratio"])
            el_reds.append(m["redundancy"])
    print(f"Baseline eloquent (tuning seeds): mean stall={sum(el_stalls)/len(el_stalls)*100:.3f}%, mean red={sum(el_reds)/len(el_reds):.3f}")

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
        stalls, underruns, reds, ttfts, qoes, qoes_p = [], [], [], [], [], []
        for cond in conds:
            for s in TUNE_SEEDS:
                tr = traces[s % len(traces)]
                m = S.run_udp_v2(tr, cond, s, "full", cfg=cfg).metrics()
                stalls.append(m["stall_ratio"])
                underruns.append(m.get("underrun_ratio", 0.0))
                reds.append(m["redundancy"])
                ttfts.append(m["ttft_s"])
                qoes.append(m["qoe"])
                qoes_p.append(m["qoe_paced"])
        mu_stall = sum(stalls) / len(stalls)
        mu_underrun = sum(underruns) / len(underruns)
        mu_red = sum(reds) / len(reds)
        mu_ttft = sum(ttfts) / len(ttfts)
        mu_qoe = sum(qoes) / len(qoes)
        mu_qoe_p = sum(qoes_p) / len(qoes_p)
        feasible = mu_red <= fixed4_mean_red
        rows.append(
            dict(
                loss_floor=lf,
                burst_mult=bm,
                buf_low_ms=bl,
                buf_high_ms=bh,
                k_max=km,
                mean_stall_ratio=mu_stall,
                mean_underrun_ratio=mu_underrun,
                mean_redundancy=mu_red,
                mean_ttft_s=mu_ttft,
                mean_qoe=mu_qoe,
                mean_qoe_paced=mu_qoe_p,
                feasible=feasible,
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

    print(f"\nFeasible configs (red <= {fixed4_mean_red:.3f}): {len(feasible_rows)}/{len(rows)}")
    print(f"Selected config -> {cfg_path}:")
    print(
        f"  loss_floor={best['loss_floor']}, burst_mult={best['burst_mult']}, "
        f"buf=({best['buf_low_ms']:.0f}, {best['buf_high_ms']:.0f}) ms, k_max={best['k_max']}"
    )
    print(
        f"  tuning mean stall={best['mean_stall_ratio']*100:.3f}%, "
        f"underrun={best['mean_underrun_ratio']*100:.3f}%, "
        f"red={best['mean_redundancy']:.3f}, ttft={best['mean_ttft_s']*1000:.1f} ms"
    )
    print(f"Top 5 configs:")
    for r in pool[:5]:
        print(
            f"  lf={r['loss_floor']} bm={r['burst_mult']} buf=({r['buf_low_ms']:.0f},{r['buf_high_ms']:.0f}) "
            f"km={r['k_max']}  stall={r['mean_stall_ratio']*100:.3f}%  red={r['mean_redundancy']:.3f}  "
            f"ttft={r['mean_ttft_s']*1000:.1f}ms  feas={r['feasible']}"
        )
    print(f"Wrote {grid_path} and {cfg_path} in {time.perf_counter()-t0:.1f}s")


if __name__ == "__main__":
    main()
