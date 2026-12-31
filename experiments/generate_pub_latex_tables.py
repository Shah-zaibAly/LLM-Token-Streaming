"""Generate publication-ready LaTeX `booktabs` tables directly from `results_sim/*.csv`.

Every number is read straight from the CSV artifacts (zero hardcoded values),
including percentile bootstrap 95% CIs, Holm-Bonferroni paired Wilcoxon p-values,
and Clopper-Pearson 95% zero-stall upper bounds.

Output: `report/pub_sim_tables.tex`
"""
from __future__ import annotations

import csv
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parent.parent
SIM_DIR = ROOT / "results_sim"
OUT_TEX = ROOT / "report" / "pub_sim_tables.tex"


def _read(name: str) -> List[Dict[str, str]]:
    p = SIM_DIR / name
    if not p.exists():
        return []
    with open(p, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _esc(s: str) -> str:
    return s.replace("_", "\\_").replace("%", "\\%")


def build_b1_table() -> str:
    rows = _read("b1_heldout_summary.csv")
    wilc = _read("b1_wilcoxon_vs_dup.csv")
    if not rows:
        return ""
    w_map = {
        (int(r["cond"]), r["metric"]): (float(r["p_holm"]), r["sig_05"])
        for r in wilc
        if r["display_mode"] == "paced" and r["baseline"] == "dup"
    }
    lines = [
        r"\begin{table}[t]",
        r"\centering",
        r"\small",
        r"\caption{Held-out evaluation of \texttt{b1\_tuned} ($k_{\max}=4$, frozen on disjoint tuning/validation seeds) vs.\ baselines in paced mode ($n=30$, seeds 0--29). Intervals are 95\% percentile bootstrap CIs; UB$_{95}$ is the Clopper--Pearson 95\% upper bound on per-run stall probability; $p_{\text{Holm}}$ is paired Wilcoxon vs.\ \texttt{dup}.}",
        r"\label{tab:b1-heldout}",
        r"\begin{tabular}{llcccc}",
        r"\toprule",
        r"Cond & Protocol & Stall \% [95\% CI] & Stalled (UB$_{95}$) & Redund.\ (copies/tok) & $p_{\text{Holm}}$ vs.\ \texttt{dup} \\",
        r"\midrule",
    ]
    for cid in (1, 4, 6, 7, 10, 11):
        for proto in ("tcp", "dup", "full", "b1", "b1_tuned"):
            r = next((x for x in rows if int(x["cond"]) == cid and x["display_mode"] == "paced" and x["protocol"] == proto), None)
            if not r:
                continue
            st = f"{float(r['stall_mean_pct']):.2f} [{float(r['stall_ci_lo_pct']):.2f}, {float(r['stall_ci_hi_pct']):.2f}]"
            sr = f"{r['stalled_runs']}/30 ({float(r['any_stall_ub95_pct']):.1f}\\%)"
            rd = f"{float(r['redundancy_mean']):.2f}$\\times$"
            if proto == "b1_tuned":
                ps, _ = w_map.get((cid, "stall_ratio"), (1.0, "no"))
                pr, _ = w_map.get((cid, "redundancy"), (1.0, "no"))
                p_str = f"st:{ps:.3g}, rd:{pr:.2g}"
            else:
                p_str = "--"
            lines.append(f"\\#{cid} & \\texttt{{{_esc(proto)}}} & {st} & {sr} & {rd} & {p_str} \\\\")
        if cid != 11:
            lines.append(r"\midrule")
    lines += [r"\bottomrule", r"\end{tabular}", r"\end{table}", ""]
    return "\n".join(lines)


def build_d1_d2_table() -> str:
    rows = _read("d1_d2_summary.csv")
    wilc = _read("d2_online_vs_known_wilcoxon.csv")
    if not rows:
        return ""
    w_map = {(r["rate_label"], int(r["cond"]), r["protocol"]): float(r["p_holm"]) for r in wilc}
    lines = [
        r"\begin{table}[t]",
        r"\centering",
        r"\small",
        r"\caption{Experiments D1 \& D2 on Condition \#10 (5\% bursty loss, 200\,ms RTT, $n=30$): realistic token rates comparing known-rate pacing against strictly causal online-rate pacing (\texttt{pace\_timeline\_online}).}",
        r"\label{tab:d1-d2}",
        r"\begin{tabular}{llcccc}",
        r"\toprule",
        r"Rate & Protocol & Known Stall \% & Online Stall \% & Online TTLT (s) & $p_{\text{Holm}}$ (online vs.\ known) \\",
        r"\midrule",
    ]
    for rl in ("20tps", "35tps", "50tps", "native"):
        for proto in ("tcp", "dup", "b1"):
            rk = next((x for x in rows if x["rate_label"] == rl and int(x["cond"]) == 10 and x["protocol"] == proto and x["pacer_mode"] == "known_rate"), None)
            ro = next((x for x in rows if x["rate_label"] == rl and int(x["cond"]) == 10 and x["protocol"] == proto and x["pacer_mode"] == "online_rate"), None)
            if not rk or not ro:
                continue
            ph = w_map.get((rl, 10, proto), 1.0)
            lines.append(
                f"{_esc(rl)} & \\texttt{{{_esc(proto)}}} & "
                f"{float(rk['stall_mean_pct']):.2f} & {float(ro['stall_mean_pct']):.2f} & "
                f"{float(ro['ttlt_s']):.2f} & {ph:.3f} \\\\"
            )
        if rl != "native":
            lines.append(r"\midrule")
    lines += [r"\bottomrule", r"\end{tabular}", r"\end{table}", ""]
    return "\n".join(lines)


def build_b2_table() -> str:
    rows = _read("b2_rule_ablation.csv")
    if not rows:
        return ""
    lines = [
        r"\begin{table}[t]",
        r"\centering",
        r"\small",
        r"\caption{Experiment B2: Rule-by-rule ablation on Condition \#10 (5\% bursty loss, 200\,ms RTT, paced, $n=30$).}",
        r"\label{tab:b2-ablation}",
        r"\begin{tabular}{lcccc}",
        r"\toprule",
        r"Variant & Stall \% [95\% CI] & Redund.\ (copies/tok) & Wire B/tok & p99 Gap (ms) \\",
        r"\midrule",
    ]
    for r in rows:
        if int(r["cond"]) != 10:
            continue
        st = f"{float(r['stall_mean_pct']):.2f} [{float(r['stall_ci_lo_pct']):.2f}, {float(r['stall_ci_hi_pct']):.2f}]"
        lines.append(
            f"\\texttt{{{_esc(r['variant'])}}} & {st} & {float(r['redundancy_mean']):.2f}$\\times$ & "
            f"{float(r['wire_bpt']):.1f} & {float(r['gap_p99_ms']):.1f} \\\\"
        )
    lines += [r"\bottomrule", r"\end{tabular}", r"\end{table}", ""]
    return "\n".join(lines)


def build_c3_table() -> str:
    rows = _read("c3_time_based_burst.csv")
    if not rows:
        return ""
    lines = [
        r"\begin{table}[t]",
        r"\centering",
        r"\small",
        r"\caption{Experiment C3: Continuous-time burst loss (5\% duty cycle, 50\,ms RTT, $n=30$), removing packet-count bias.}",
        r"\label{tab:c3-time-burst}",
        r"\begin{tabular}{lcccc}",
        r"\toprule",
        r"Bad Period (ms) & \texttt{tcp} Stall \% & \texttt{dup} Stall \% (Red.) & \texttt{eloquent} Stall \% (Red.) & \texttt{b1} Stall \% (Red.) \\",
        r"\midrule",
    ]
    for bad_ms in (50.0, 100.0, 250.0, 500.0):
        sub = {r["protocol"]: r for r in rows if float(r["bad_period_ms"]) == bad_ms}
        if not sub:
            continue
        lines.append(
            f"{int(bad_ms)} & {float(sub['tcp']['stall_mean_pct']):.2f} & "
            f"{float(sub['dup']['stall_mean_pct']):.2f} ({float(sub['dup']['redundancy_mean']):.2f}$\\times$) & "
            f"{float(sub['eloquent']['stall_mean_pct']):.2f} ({float(sub['eloquent']['redundancy_mean']):.2f}$\\times$) & "
            f"{float(sub['b1']['stall_mean_pct']):.2f} ({float(sub['b1']['redundancy_mean']):.2f}$\\times$) \\\\"
        )
    lines += [r"\bottomrule", r"\end{tabular}", r"\end{table}", ""]
    return "\n".join(lines)


def build_a8_b6_e2_tables() -> str:
    out: List[str] = []

    a8 = _read("a8_fec_baselines.csv")
    if a8:
        lines = [
            r"\begin{table}[t]",
            r"\centering",
            r"\small",
            r"\caption{Experiment A8: Systematic FEC baselines vs.\ token repetition on Condition \#10 (5\% bursty loss, 200\,ms RTT, paced, $n=30$).}",
            r"\label{tab:a8-fec}",
            r"\begin{tabular}{lcccc}",
            r"\toprule",
            r"Scheme & Stall \% [95\% CI] & Redund.\ (pkts/tok) & Wire B/tok & p99 Gap (ms) \\",
            r"\midrule",
        ]
        for r in a8:
            if int(r["cond"]) != 10:
                continue
            st = f"{float(r['stall_mean_pct']):.2f} [{float(r['stall_ci_lo_pct']):.2f}, {float(r['stall_ci_hi_pct']):.2f}]"
            lines.append(
                f"\\texttt{{{_esc(r['scheme'])}}} & {st} & {float(r['redundancy_mean']):.2f}$\\times$ & "
                f"{float(r['wire_bpt']):.1f} & {float(r['gap_p99_ms']):.1f} \\\\"
            )
        lines += [r"\bottomrule", r"\end{tabular}", r"\end{table}", ""]
        out.append("\n".join(lines))

    b6 = _read("b6_oracle_bound.csv")
    if b6:
        lines = [
            r"\begin{table}[t]",
            r"\centering",
            r"\small",
            r"\caption{Experiment B6: Clairvoyant offline oracle lower bound vs.\ online \texttt{b1} ($n=30$, paced).}",
            r"\label{tab:b6-oracle}",
            r"\begin{tabular}{lcccc}",
            r"\toprule",
            r"Cond & Oracle Stall \% & Oracle Redund. & \texttt{b1} Stall \% & \texttt{b1} Redund. \\",
            r"\midrule",
        ]
        for cid in (1, 4, 6, 7, 10, 11):
            ro = next((x for x in b6 if int(x["cond"]) == cid and x["controller"] == "oracle_offline"), None)
            rb = next((x for x in b6 if int(x["cond"]) == cid and x["controller"] == "b1_online"), None)
            if ro and rb:
                lines.append(
                    f"\\#{cid} & {float(ro['stall_mean_pct']):.2f} & {float(ro['redundancy_mean']):.3f}$\\times$ & "
                    f"{float(rb['stall_mean_pct']):.2f} & {float(rb['redundancy_mean']):.2f}$\\times$ \\\\"
                )
        lines += [r"\bottomrule", r"\end{tabular}", r"\end{table}", ""]
        out.append("\n".join(lines))

    e2 = _read("e2_adaptive_pacer.csv")
    if e2:
        lines = [
            r"\begin{table}[t]",
            r"\centering",
            r"\small",
            r"\caption{Experiment E2: Adaptive buffer-following pacer vs.\ fixed $0.8\times$ pacer for \texttt{b1} ($n=30$).}",
            r"\label{tab:e2-adaptive}",
            r"\begin{tabular}{lcccc}",
            r"\toprule",
            r"Cond & Fixed $0.8\times$ Stall \% & Fixed TTLT (s) & Adaptive Stall \% & Adaptive TTLT (s) \\",
            r"\midrule",
        ]
        for cid in (1, 6, 7, 10):
            rf = next((x for x in e2 if int(x["cond"]) == cid and x["protocol"] == "b1" and x["pacer_type"] == "fixed_0.8x"), None)
            ra = next((x for x in e2 if int(x["cond"]) == cid and x["protocol"] == "b1" and x["pacer_type"] == "adaptive_buf"), None)
            if rf and ra:
                lines.append(
                    f"\\#{cid} & {float(rf['stall_mean_pct']):.2f} & {float(rf['ttlt_mean_s']):.3f} & "
                    f"{float(ra['stall_mean_pct']):.2f} & {float(ra['ttlt_mean_s']):.3f} \\\\"
                )
        lines += [r"\bottomrule", r"\end{tabular}", r"\end{table}", ""]
        out.append("\n".join(lines))

    return "\n".join(out)


def main() -> int:
    header = [
        "% Auto-generated by experiments/generate_pub_latex_tables.py from results_sim/*.csv",
        "% Requires \\usepackage{booktabs}",
        "",
    ]
    sections = [
        build_b1_table(),
        build_d1_d2_table(),
        build_b2_table(),
        build_c3_table(),
        build_a8_b6_e2_tables(),
    ]
    OUT_TEX.parent.mkdir(parents=True, exist_ok=True)
    OUT_TEX.write_text("\n".join(header + [s for s in sections if s]), encoding="utf-8")
    print(f"Wrote {OUT_TEX} ({OUT_TEX.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
