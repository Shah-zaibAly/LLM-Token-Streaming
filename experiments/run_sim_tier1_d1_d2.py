"""Simulator evaluation for Tier 1 Experiments D1 (Realistic Token Rates) & D2 (Online Pacer).

D1: Evaluates 20, 35, 50 tok/s plus native (~87-99 tok/s) across conditions #6, #7, #10
    for 6 protocols (tcp, retx_only, dup, eloquent, full, b1) on held-out EVAL_SEEDS (0..29, n=30).
D2: Compares strictly causal `pace_timeline_online()` (estimates arrival rate online without
    knowing `trace_rate`) against the oracle-rate `pace_timeline()` on the exact same arrivals,
    with paired Wilcoxon signed-rank tests + Holm-Bonferroni correction and bootstrap 95% CIs.

Outputs (under `results_sim/`):
  - `results_sim/d1_d2_runs.csv`
  - `results_sim/d1_d2_summary.csv`
  - `results_sim/d2_online_vs_known_wilcoxon.csv`
"""
from __future__ import annotations

import csv
import sys
import time
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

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
D1_CONDS = [6, 7, 10]
D1_RATES = [20.0, 35.0, 50.0, 0.0]  # 0.0 = native trace rate (~87-99 tok/s)
D1_PROTOS = ["tcp", "retx_only", "dup", "eloquent", "full", "b1"]


def _load_medium_traces() -> List[T.TokenTrace]:
    paths = sorted((ROOT / "traces").glob("*medium*.json"))
    if not paths:
        paths = sorted((ROOT / "traces_synthetic").glob("*medium*.json"))
    return [T.load_trace(p) for p in paths]


def main() -> int:
    t0 = time.perf_counter()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    traces = _load_medium_traces()
    cfg = C.ControllerConfig.from_json(str(ROOT / "configs" / "pub_controller.json"))

    runs: List[Dict[str, object]] = []
    # key: (rate_label, cond_id, proto, pacer_mode) -> list of metric dicts
    grouped: Dict[Tuple[str, int, str, str], List[Dict[str, float]]] = {}

    for target_rate in D1_RATES:
        rate_label = "native" if target_rate <= 0 else f"{int(target_rate)}tps"
        for cid in D1_CONDS:
            cond = N.condition_by_id(cid)
            for proto in D1_PROTOS:
                for idx, seed in enumerate(C.EVAL_SEEDS):
                    tr = traces[idx % len(traces)]
                    native_rate = tr.mean_rate_tps()
                    speed = 1.0 if target_rate <= 0 else (target_rate / max(1.0, native_rate))
                    eff_rate = native_rate * speed

                    # Run raw to obtain exact in-order arrival timeline, then apply both pacers identically
                    if proto == "tcp":
                        res_raw = S.run_tcp(tr, cond, seed=seed, speed=speed, cfg=cfg, paced=False)
                        res_paced = S.run_tcp(tr, cond, seed=seed, speed=speed, cfg=cfg, paced=True)
                    else:
                        res_raw = S.run_udp_v2(tr, cond, seed=seed, mode=proto, cfg=cfg, speed=speed, paced=False)
                        res_paced = S.run_udp_v2(tr, cond, seed=seed, mode=proto, cfg=cfg, speed=speed, paced=True)

                    m_known = res_paced.metrics()
                    arrivals = res_raw.log.display_t
                    pr_online = pacer.pace_timeline_online(
                        arrivals,
                        display_rate_ratio=cfg.display_rate_ratio,
                        prebuf_ms=cfg.prebuf_ms,
                    )
                    log_online = M.SessionLog(
                        request_t=res_raw.log.request_t,
                        gen_t=res_raw.log.gen_t,
                        display_t=pr_online.display_t,
                        bytes_sent=res_raw.log.bytes_sent,
                        unique_bytes=res_raw.log.unique_bytes,
                    )
                    m_online = M.compute_metrics(log_online, res_raw.ideal_t)

                    for pmode, m_dict in (("known_rate", m_known), ("online_rate", m_online)):
                        row = {
                            "rate_label": rate_label,
                            "target_tps": round(eff_rate, 2),
                            "cond": cid,
                            "cond_label": cond.label(),
                            "protocol": proto,
                            "pacer_mode": pmode,
                            "seed": seed,
                            "stall_ratio": float(m_dict["stall_ratio"]),
                            "any_stall": float(m_dict["any_stall"]),
                            "gap_p95_ms": float(m_dict["gap_p95_ms"]),
                            "gap_p99_ms": float(m_dict["gap_p99_ms"]),
                            "ttft_s": float(m_dict["ttft_s"]),
                            "ttlt_s": float(m_dict["ttlt_s"]),
                            "redundancy": float(m_known["redundancy"]),
                            "wire_bpt": float(m_known["wire_bytes_per_token"]),
                            "qoe": float(m_dict["qoe"]),
                        }
                        runs.append(row)
                        grouped.setdefault((rate_label, cid, proto, pmode), []).append(row)

    with open(OUT_DIR / "d1_d2_runs.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(runs[0].keys()))
        w.writeheader()
        w.writerows(runs)

    # Summary with bootstrap 95% CIs
    summary: List[Dict[str, object]] = []
    for target_rate in D1_RATES:
        rate_label = "native" if target_rate <= 0 else f"{int(target_rate)}tps"
        for cid in D1_CONDS:
            cond = N.condition_by_id(cid)
            for proto in D1_PROTOS:
                for pmode in ("known_rate", "online_rate"):
                    rs = grouped[(rate_label, cid, proto, pmode)]
                    st_m, st_lo, st_hi = ST.bootstrap_ci95([r["stall_ratio"] for r in rs], n_boot=3000, seed=11 + cid)
                    rd_m, rd_lo, rd_hi = ST.bootstrap_ci95([r["redundancy"] for r in rs], n_boot=3000, seed=22 + cid)
                    ttft_m, _, _ = ST.bootstrap_ci95([r["ttft_s"] for r in rs], n_boot=1000, seed=33 + cid)
                    ttlt_m, _, _ = ST.bootstrap_ci95([r["ttlt_s"] for r in rs], n_boot=1000, seed=44 + cid)
                    p99_m, _, _ = ST.bootstrap_ci95([r["gap_p99_ms"] for r in rs], n_boot=1000, seed=55 + cid)
                    k_stalled = sum(1 for r in rs if r["any_stall"] > 0.5)
                    summary.append({
                        "rate_label": rate_label,
                        "cond": cid,
                        "cond_label": cond.label(),
                        "protocol": proto,
                        "pacer_mode": pmode,
                        "n": len(rs),
                        "stall_mean_pct": round(st_m * 100.0, 4),
                        "stall_ci_lo_pct": round(st_lo * 100.0, 4),
                        "stall_ci_hi_pct": round(st_hi * 100.0, 4),
                        "stalled_runs": k_stalled,
                        "any_stall_ub95_pct": round(ST.zero_event_upper_bound_95(len(rs), k_stalled) * 100.0, 2),
                        "redundancy_mean": round(rd_m, 4),
                        "redundancy_ci_lo": round(rd_lo, 4),
                        "redundancy_ci_hi": round(rd_hi, 4),
                        "ttft_s": round(ttft_m, 4),
                        "ttlt_s": round(ttlt_m, 3),
                        "gap_p99_ms": round(p99_m, 2),
                    })

    with open(OUT_DIR / "d1_d2_summary.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(summary[0].keys()))
        w.writeheader()
        w.writerows(summary)

    # D2 paired Wilcoxon: online_rate vs known_rate
    wilc_rows: List[Dict[str, object]] = []
    for rate_label in [f"{int(r)}tps" if r > 0 else "native" for r in D1_RATES]:
        for proto in D1_PROTOS:
            p_vals = []
            tmp = []
            for cid in D1_CONDS:
                x = [r["stall_ratio"] for r in grouped[(rate_label, cid, proto, "online_rate")]]
                y = [r["stall_ratio"] for r in grouped[(rate_label, cid, proto, "known_rate")]]
                wres = ST.wilcoxon_signed_rank(x, y)
                p_vals.append(wres["p_value"])
                tmp.append((cid, wres))
            adj = ST.holm_bonferroni(p_vals)
            for (cid, wres), p_adj in zip(tmp, adj):
                wilc_rows.append({
                    "rate_label": rate_label,
                    "cond": cid,
                    "protocol": proto,
                    "metric": "stall_ratio",
                    "online_minus_known_pct": round(wres["mean_diff"] * 100.0, 4),
                    "p_raw": round(wres["p_value"], 6),
                    "p_holm": round(p_adj, 6),
                    "sig_05": "yes" if p_adj < 0.05 else "no",
                })

    with open(OUT_DIR / "d2_online_vs_known_wilcoxon.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(wilc_rows[0].keys()))
        w.writeheader()
        w.writerows(wilc_rows)

    print(f"D1 & D2 complete in {time.perf_counter() - t0:.1f}s ({len(runs)} rows)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
