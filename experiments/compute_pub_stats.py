"""Compute unpaired Mann-Whitney U + Holm-Bonferroni statistics for independent
real-Linux kernel runs (Tier 1 + A3 QUIC), saving results_pub/tier1_unpaired_stats.json.
"""
from __future__ import annotations

import csv
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
PUB = ROOT / "results_pub"
sys.path.insert(0, str(ROOT / "src"))

import stats as ST


def main() -> int:
    by_cell: Dict[Tuple[int, str, str], List[Dict[str, str]]] = defaultdict(list)
    for fname in ("tier1_matrix_runs.csv", "a3_quic_runs.csv"):
        p = PUB / fname
        if not p.exists():
            continue
        with open(p, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                if r.get("stall_ratio") in (None, ""):
                    continue
                by_cell[(int(r["cond"]), r["display_mode"], r["protocol"])].append(r)

    lossy_conds = [6, 7, 10, 11]
    baselines = ["tcp_cubic", "tcp_bbr", "quic_cubic", "quic_bbr", "retx_only", "dup", "eloquent"]
    anchor = "b1_tuned"
    metrics = [
        ("stall_pct", lambda r: float(r["stall_ratio"]) * 100.0),
        ("redundancy", lambda r: float(r["redundancy"])),
        ("wire_bpt", lambda r: float(r["wire_bytes_per_token"])),
    ]

    out_records = []
    for dm in ("paced", "raw"):
        for mname, fn in metrics:
            for base in baselines:
                fam = []
                for cid in lossy_conds:
                    ra = by_cell.get((cid, dm, anchor), [])
                    rb = by_cell.get((cid, dm, base), [])
                    if not ra or not rb:
                        continue
                    xa = [fn(r) for r in ra]
                    xb = [fn(r) for r in rb]
                    mw = ST.mann_whitney_u(xa, xb)
                    fam.append({
                        "cond": cid,
                        "display_mode": dm,
                        "metric": mname,
                        "anchor": anchor,
                        "baseline": base,
                        "n_a": len(xa),
                        "n_b": len(xb),
                        "mean_a": sum(xa) / len(xa),
                        "mean_b": sum(xb) / len(xb),
                        "mean_diff": mw["mean_diff"],
                        "u_stat": mw["stat"],
                        "p_raw": mw["p_value"],
                    })
                adj = ST.holm_bonferroni([x["p_raw"] for x in fam])
                for rec, ph in zip(fam, adj):
                    rec["p_holm_family4"] = ph
                    out_records.append(rec)

    out_path = PUB / "tier1_unpaired_stats.json"
    out_path.write_text(json.dumps(out_records, indent=2), encoding="utf-8")

    print("=== Unpaired Mann-Whitney U: b1_tuned vs Baselines (PACED, Lossy #6/#7/#10/#11) ===")
    for base in baselines:
        print(f"\n--- vs {base} ---")
        for cid in lossy_conds:
            st = next(r for r in out_records if r["display_mode"] == "paced" and r["baseline"] == base and r["cond"] == cid and r["metric"] == "stall_pct")
            wb = next(r for r in out_records if r["display_mode"] == "paced" and r["baseline"] == base and r["cond"] == cid and r["metric"] == "wire_bpt")
            print(
                f"  #{cid:2d} | stall: {st['mean_a']:5.2f}% vs {st['mean_b']:5.2f}% (p_raw={st['p_raw']:.4g}, p_holm={st['p_holm_family4']:.4g}) "
                f"| wire: {wb['mean_a']:5.1f} vs {wb['mean_b']:5.1f} B/tok (p_holm={wb['p_holm_family4']:.3g})"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
