"""Disjoint-seed tuning, validation, and held-out evaluation for Experiment B1.

Strictly follows Section 4 of LLM_Token_Streaming_Experiment_Plan.docx:
  - Tuning seeds:     TUNING_SEEDS (1000..1019, n=20)
  - Validation seeds: VAL_SEEDS    (2000..2019, n=20)
  - Held-out test:    EVAL_SEEDS   (0..29, n=30) -- touched ONLY after freezing winner

Goal of B1:
  Achieve stall no worse than Dup 2x (statistically indistinguishable or lower)
  across conditions #1, #4, #6, #7, #10, #11 at strictly lower redundancy.

Outputs (all under `results_sim/`):
  - `results_sim/b1_tuning_grid.csv`
  - `results_sim/b1_validation.csv`
  - `results_sim/b1_heldout_runs.csv`
  - `results_sim/b1_heldout_summary.csv`
  - `results_sim/b1_wilcoxon_vs_dup.csv`
  - `configs/b1_tuned.json`
"""
from __future__ import annotations

import csv
import json
import math
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import controller as C
import metrics as M
import netmodel as N
import pacer
import sim as S
import stats as ST
import tokentrace as T

OUT_DIR = ROOT / "results_sim"
TIER1_CONDS = [1, 4, 6, 7, 10, 11]
ALL_CONDS = list(range(1, 12))


def _load_medium_traces() -> List[T.TokenTrace]:
    paths = sorted((ROOT / "traces").glob("*medium*.json"))
    if not paths:
        paths = sorted((ROOT / "traces_synthetic").glob("*medium*.json"))
    return [T.load_trace(p) for p in paths]


def _run_protocol(
    proto: str,
    cond_id: int,
    seeds: Sequence[int],
    traces: Sequence[T.TokenTrace],
    cfg: C.ControllerConfig,
    paced: bool,
) -> List[Dict[str, float]]:
    cond = N.condition_by_id(cond_id)
    rows: List[Dict[str, float]] = []
    for idx, seed in enumerate(seeds):
        tr = traces[idx % len(traces)]
        if proto == "tcp":
            res = S.run_tcp(tr, cond, seed=seed, cfg=cfg, paced=paced)
        else:
            res = S.run_udp_v2(tr, cond, seed=seed, mode=proto, cfg=cfg, paced=paced)
        m = res.metrics()
        rows.append({
            "seed": float(seed),
            "stall_ratio": float(m["stall_ratio"]),
            "any_stall": float(m["any_stall"]),
            "redundancy": float(m["redundancy"]),
            "wire_bpt": float(m["wire_bytes_per_token"]),
            "gap_p95_ms": float(m["gap_p95_ms"]),
            "gap_p99_ms": float(m["gap_p99_ms"]),
            "ttft_s": float(m["ttft_s"]),
            "ttlt_s": float(m["ttlt_s"]),
            "qoe": float(m["qoe"]),
        })
    return rows


def main() -> int:
    t_start = time.perf_counter()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    traces = _load_medium_traces()
    base_cfg = C.ControllerConfig.from_json(str(ROOT / "configs" / "pub_controller.json"))

    # 1. Tuning grid on TUNING_SEEDS (1000..1019) in paced mode across TIER1_CONDS
    dup_tune: Dict[int, Tuple[float, float]] = {}
    for cid in TIER1_CONDS:
        rs = _run_protocol("dup", cid, C.TUNING_SEEDS, traces, base_cfg, paced=True)
        dup_tune[cid] = (
            sum(r["stall_ratio"] for r in rs) / len(rs),
            sum(r["redundancy"] for r in rs) / len(rs),
        )

    grid = [
        {"name": "b1_default", "loss_floor": 0.005, "k_max": 10, "rtt_safe_mult": 3.0, "rtt_high_ms": 100.0},
        {"name": "b1_k6_m30_r100", "loss_floor": 0.005, "k_max": 6, "rtt_safe_mult": 3.0, "rtt_high_ms": 100.0},
        {"name": "b1_k6_m25_r100", "loss_floor": 0.005, "k_max": 6, "rtt_safe_mult": 2.5, "rtt_high_ms": 100.0},
        {"name": "b1_k6_m20_r120", "loss_floor": 0.008, "k_max": 6, "rtt_safe_mult": 2.0, "rtt_high_ms": 120.0},
        {"name": "b1_k6_m35_r80", "loss_floor": 0.005, "k_max": 6, "rtt_safe_mult": 3.5, "rtt_high_ms": 80.0},
        {"name": "b1_k8_m25_r90", "loss_floor": 0.005, "k_max": 8, "rtt_safe_mult": 2.5, "rtt_high_ms": 90.0},
        {"name": "b1_k8_m20_r100", "loss_floor": 0.008, "k_max": 8, "rtt_safe_mult": 2.0, "rtt_high_ms": 100.0},
        {"name": "b1_k4_m25_r100", "loss_floor": 0.005, "k_max": 4, "rtt_safe_mult": 2.5, "rtt_high_ms": 100.0},
    ]

    # Helper to run RevisedAdaptiveController with custom rtt_safe_mult / rtt_high_ms
    def _eval_b1_cfg(cand: Dict, seeds: Sequence[int], paced: bool) -> Dict[int, List[Dict[str, float]]]:
        cfg = C.ControllerConfig(**asdict(base_cfg))
        cfg.loss_floor = cand["loss_floor"]
        cfg.k_max = cand["k_max"]
        # Monkey-patch default args on RevisedAdaptiveController cleanly inside local scope
        orig_init = C.RevisedAdaptiveController.__init__

        def _patched_init(self, cfg=None, buffer_aware=True, rtt_safe_mult=3.0, rtt_high_ms=100.0):
            orig_init(
                self,
                cfg=cfg,
                buffer_aware=buffer_aware,
                rtt_safe_mult=cand["rtt_safe_mult"],
                rtt_high_ms=cand["rtt_high_ms"],
            )

        C.RevisedAdaptiveController.__init__ = _patched_init
        try:
            out = {}
            for cid in TIER1_CONDS:
                out[cid] = _run_protocol("b1", cid, seeds, traces, cfg, paced=paced)
            return out
        finally:
            C.RevisedAdaptiveController.__init__ = orig_init

    tune_rows: List[Dict[str, object]] = []
    for cand in grid:
        res_by_c = _eval_b1_cfg(cand, C.TUNING_SEEDS, paced=True)
        mean_stall = sum(sum(r["stall_ratio"] for r in res_by_c[c]) / len(res_by_c[c]) for c in TIER1_CONDS) / len(TIER1_CONDS)
        mean_red = sum(sum(r["redundancy"] for r in res_by_c[c]) / len(res_by_c[c]) for c in TIER1_CONDS) / len(TIER1_CONDS)
        worst_vs_dup = max(
            (sum(r["stall_ratio"] for r in res_by_c[c]) / len(res_by_c[c])) - dup_tune[c][0]
            for c in TIER1_CONDS
        )
        # Composite score: heavily penalize stalling more than Dup 2x, otherwise minimize stall + 0.01 * redundancy
        score = mean_stall + 0.01 * mean_red + 5.0 * max(0.0, worst_vs_dup)
        tune_rows.append({
            **cand,
            "mean_stall_pct": round(mean_stall * 100.0, 4),
            "mean_redundancy": round(mean_red, 4),
            "worst_delta_vs_dup_pct": round(worst_vs_dup * 100.0, 4),
            "score": round(score, 6),
        })

    tune_rows.sort(key=lambda r: float(r["score"]))
    with open(OUT_DIR / "b1_tuning_grid.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(tune_rows[0].keys()))
        w.writeheader()
        w.writerows(tune_rows)

    # 2. Validate top 3 candidates on disjoint VAL_SEEDS (2000..2019)
    top3 = tune_rows[:3]
    dup_val: Dict[int, float] = {}
    for cid in TIER1_CONDS:
        rs = _run_protocol("dup", cid, C.VAL_SEEDS, traces, base_cfg, paced=True)
        dup_val[cid] = sum(r["stall_ratio"] for r in rs) / len(rs)

    val_rows: List[Dict[str, object]] = []
    for cand in top3:
        res_by_c = _eval_b1_cfg(cand, C.VAL_SEEDS, paced=True)
        mean_stall = sum(sum(r["stall_ratio"] for r in res_by_c[c]) / len(res_by_c[c]) for c in TIER1_CONDS) / len(TIER1_CONDS)
        mean_red = sum(sum(r["redundancy"] for r in res_by_c[c]) / len(res_by_c[c]) for c in TIER1_CONDS) / len(TIER1_CONDS)
        worst_vs_dup = max(
            (sum(r["stall_ratio"] for r in res_by_c[c]) / len(res_by_c[c])) - dup_val[c]
            for c in TIER1_CONDS
        )
        score = mean_stall + 0.01 * mean_red + 5.0 * max(0.0, worst_vs_dup)
        val_rows.append({
            "name": cand["name"],
            "loss_floor": cand["loss_floor"],
            "k_max": cand["k_max"],
            "rtt_safe_mult": cand["rtt_safe_mult"],
            "rtt_high_ms": cand["rtt_high_ms"],
            "val_mean_stall_pct": round(mean_stall * 100.0, 4),
            "val_mean_redundancy": round(mean_red, 4),
            "val_worst_delta_vs_dup_pct": round(worst_vs_dup * 100.0, 4),
            "val_score": round(score, 6),
        })
    val_rows.sort(key=lambda r: float(r["val_score"]))
    with open(OUT_DIR / "b1_validation.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(val_rows[0].keys()))
        w.writeheader()
        w.writerows(val_rows)

    winner = val_rows[0]
    frozen_cfg = asdict(base_cfg)
    frozen_cfg["loss_floor"] = float(winner["loss_floor"])
    frozen_cfg["k_max"] = int(winner["k_max"])
    frozen_meta = {
        **frozen_cfg,
        "_b1_tuning_meta": {
            "winner_name": winner["name"],
            "rtt_safe_mult": float(winner["rtt_safe_mult"]),
            "rtt_high_ms": float(winner["rtt_high_ms"]),
            "tuning_seeds": "1000..1019",
            "validation_seeds": "2000..2019",
            "heldout_seeds": "0..29",
        },
    }
    with open(ROOT / "configs" / "b1_tuned.json", "w", encoding="utf-8") as fh:
        json.dump(frozen_meta, fh, indent=2)
        fh.write("\n")

    # 3. Held-out evaluation on EVAL_SEEDS (0..29, n=30) across TIER1_CONDS, raw + paced
    protos = ["tcp", "retx_only", "dup", "fixed2", "eloquent", "full", "b1", "b1_tuned"]
    winner_cfg = C.ControllerConfig(**frozen_cfg)

    orig_init = C.RevisedAdaptiveController.__init__
    heldout_runs: List[Dict[str, object]] = []
    grouped: Dict[Tuple[int, str, str], List[Dict[str, float]]] = {}

    for cid in TIER1_CONDS:
        cond = N.condition_by_id(cid)
        for dm in ("raw", "paced"):
            paced = dm == "paced"
            for proto in protos:
                if proto == "b1_tuned":
                    def _patched_init(self, cfg=None, buffer_aware=True, rtt_safe_mult=3.0, rtt_high_ms=100.0):
                        orig_init(
                            self,
                            cfg=cfg,
                            buffer_aware=buffer_aware,
                            rtt_safe_mult=float(winner["rtt_safe_mult"]),
                            rtt_high_ms=float(winner["rtt_high_ms"]),
                        )
                    C.RevisedAdaptiveController.__init__ = _patched_init
                    try:
                        rs = _run_protocol("b1", cid, C.EVAL_SEEDS, traces, winner_cfg, paced=paced)
                    finally:
                        C.RevisedAdaptiveController.__init__ = orig_init
                else:
                    rs = _run_protocol(proto, cid, C.EVAL_SEEDS, traces, base_cfg, paced=paced)
                grouped[(cid, dm, proto)] = rs
                for r in rs:
                    heldout_runs.append({
                        "cond": cid,
                        "cond_label": cond.label(),
                        "display_mode": dm,
                        "protocol": proto,
                        **r,
                    })

    with open(OUT_DIR / "b1_heldout_runs.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(heldout_runs[0].keys()))
        w.writeheader()
        w.writerows(heldout_runs)

    # Summary table with bootstrap 95% CIs + Clopper-Pearson 95% upper bound for zero-stall
    summary_rows: List[Dict[str, object]] = []
    for cid in TIER1_CONDS:
        cond = N.condition_by_id(cid)
        for dm in ("raw", "paced"):
            for proto in protos:
                rs = grouped[(cid, dm, proto)]
                stalls = [r["stall_ratio"] for r in rs]
                reds = [r["redundancy"] for r in rs]
                p99s = [r["gap_p99_ms"] for r in rs]
                ttlts = [r["ttlt_s"] for r in rs]
                st_m, st_lo, st_hi = ST.bootstrap_ci95(stalls, n_boot=5000, seed=100 + cid)
                rd_m, rd_lo, rd_hi = ST.bootstrap_ci95(reds, n_boot=5000, seed=200 + cid)
                p99_m, _, _ = ST.bootstrap_ci95(p99s, n_boot=2000, seed=300 + cid)
                ttlt_m, _, _ = ST.bootstrap_ci95(ttlts, n_boot=2000, seed=400 + cid)
                k_stalled = sum(1 for r in rs if r["any_stall"] > 0.5)
                ub95 = ST.zero_event_upper_bound_95(len(rs), k_stalled)
                summary_rows.append({
                    "cond": cid,
                    "cond_label": cond.label(),
                    "display_mode": dm,
                    "protocol": proto,
                    "n": len(rs),
                    "stall_mean_pct": round(st_m * 100.0, 4),
                    "stall_ci_lo_pct": round(st_lo * 100.0, 4),
                    "stall_ci_hi_pct": round(st_hi * 100.0, 4),
                    "stalled_runs": k_stalled,
                    "any_stall_ub95_pct": round(ub95 * 100.0, 2),
                    "redundancy_mean": round(rd_m, 4),
                    "redundancy_ci_lo": round(rd_lo, 4),
                    "redundancy_ci_hi": round(rd_hi, 4),
                    "gap_p99_ms": round(p99_m, 2),
                    "ttlt_s": round(ttlt_m, 3),
                })

    with open(OUT_DIR / "b1_heldout_summary.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(summary_rows[0].keys()))
        w.writeheader()
        w.writerows(summary_rows)

    # Paired Wilcoxon tests with Holm-Bonferroni correction: b1_tuned vs dup, full, tcp
    wilc_rows: List[Dict[str, object]] = []
    for dm in ("raw", "paced"):
        for baseline in ("dup", "full", "tcp", "retx_only"):
            for metric in ("stall_ratio", "redundancy"):
                p_vals = []
                tmp = []
                for cid in TIER1_CONDS:
                    x = [r[metric] for r in grouped[(cid, dm, "b1_tuned")]]
                    y = [r[metric] for r in grouped[(cid, dm, baseline)]]
                    wres = ST.wilcoxon_signed_rank(x, y)
                    p_vals.append(wres["p_value"])
                    tmp.append((cid, wres))
                adj = ST.holm_bonferroni(p_vals)
                for (cid, wres), p_adj in zip(tmp, adj):
                    wilc_rows.append({
                        "display_mode": dm,
                        "metric": metric,
                        "test_proto": "b1_tuned",
                        "baseline": baseline,
                        "cond": cid,
                        "cond_label": N.condition_by_id(cid).label(),
                        "mean_diff": round(wres["mean_diff"], 6),
                        "median_diff": round(wres["median_diff"], 6),
                        "p_raw": round(wres["p_value"], 6),
                        "p_holm": round(p_adj, 6),
                        "sig_05": "yes" if p_adj < 0.05 else "no",
                    })

    with open(OUT_DIR / "b1_wilcoxon_vs_dup.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(wilc_rows[0].keys()))
        w.writeheader()
        w.writerows(wilc_rows)

    elapsed = time.perf_counter() - t_start
    print(f"B1 tuning + validation + held-out evaluation complete in {elapsed:.1f}s")
    print(f"Frozen winner: {winner['name']} (val stall={winner['val_mean_stall_pct']}%, red={winner['val_mean_redundancy']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
