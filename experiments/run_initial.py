"""Initial experiments for the milestone: baselines only.

    python experiments/run_initial.py                    # uses traces/ if it has files, else traces_synthetic/
    python experiments/run_initial.py --traces traces_synthetic --seeds 10

For every network condition (11) x protocol (5) x seed (10) it replays one MEDIUM
trace through the simulator (trace chosen as seed mod number of medium traces, so
every protocol sees the same trace and the same loss pattern for a given seed)
and writes:
    results/initial_runs.csv      one row per run
    results/initial_summary.csv   mean and 95% CI per condition x protocol
    results/fig1_stall_redundancy.png
    results/fig2_timeline.png
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

import metrics as M
import netmodel as N
import sim as S
import tokentrace as T

PROTOCOLS = ["tcp", "eloquent", "fixed2", "fixed4", "fixed8"]
LABELS = {"tcp": "TCP + SSE (model)", "eloquent": "Eloquent-style", "fixed2": "Fixed k=2",
          "fixed4": "Fixed k=4", "fixed8": "Fixed k=8"}
METRICS = ["stall_ratio", "stall_count", "max_stall_s", "qoe", "late_share", "ttft_s",
           "jitter_ms", "redundancy", "wire_bytes_per_token", "delivered_fraction"]

# categorical slots 1-3 of the reference palette (blue, orange, aqua)
COL = {"tcp": "#257de0", "eloquent": "#f47230", "fixed4": "#00b894"}
INK, QUIET, GRID = "#191919", "#666666", "#e3e3e3"


def load_medium(trace_dir: Path):
    trs = [t for t in T.load_dir(trace_dir) if t.length_class == "medium"]
    if not trs:
        raise SystemExit(f"no medium traces in {trace_dir}")
    return trs


def style(ax):
    ax.grid(True, axis="y", color=GRID, lw=0.8); ax.set_axisbelow(True)
    for s in ("top", "right"): ax.spines[s].set_visible(False)
    for s in ("left", "bottom"): ax.spines[s].set_color("#bdbdbd")
    ax.tick_params(colors=QUIET, labelsize=8.5)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--traces", default=None)
    ap.add_argument("--seeds", type=int, default=10)
    ap.add_argument("--out", default=str(ROOT / "results"))
    a = ap.parse_args()

    tdir = Path(a.traces) if a.traces else (ROOT / "traces" if any((ROOT / "traces").glob("*.json")) else ROOT / "traces_synthetic")
    traces = load_medium(tdir)
    src = {t.source for t in traces}
    print(f"traces: {tdir} ({len(traces)} medium, source={src})")
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)

    rows, store = [], {}
    for cond in N.CONDITIONS:
        for proto in PROTOCOLS:
            f = S.make_protocol(proto)
            for seed in range(a.seeds):
                tr = traces[seed % len(traces)]
                res = f(tr, cond, seed)
                m = res.metrics()
                rows.append(dict(cond=cond.id, cond_label=cond.label(), protocol=proto, seed=seed,
                                 trace=f"{tr.model}_{tr.length_class}_{tr.run}", **{k: m[k] for k in METRICS}))
                store[(cond.id, proto, seed)] = res
        print(f"  condition {cond.id} done", flush=True)

    with open(out / "initial_runs.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)

    # ---- summary: mean and 95% CI over seeds
    grp = defaultdict(list)
    for r in rows:
        grp[(r["cond"], r["protocol"])].append(r)
    summ = []
    for (cid, proto), rs in grp.items():
        d = dict(cond=cid, cond_label=rs[0]["cond_label"], protocol=proto, n=len(rs))
        for k in ("stall_ratio", "qoe", "redundancy", "max_stall_s", "stall_count", "wire_bytes_per_token", "late_share"):
            mu, hw = M.mean_ci95([r[k] for r in rs]); d[k] = mu; d[k + "_ci"] = hw
        summ.append(d)
    summ.sort(key=lambda d: (d["cond"], PROTOCOLS.index(d["protocol"])))
    with open(out / "initial_summary.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(summ[0])); w.writeheader(); w.writerows(summ)

    print("\nMean stall ratio % (+/- 95% CI) | redundancy (extra token copies per token)")
    print(f"{'condition':38s}" + "".join(f"{LABELS[p][:16]:>22s}" for p in PROTOCOLS))
    for cond in N.CONDITIONS:
        line = f"{cond.label():38s}"
        for p in PROTOCOLS:
            d = next(x for x in summ if x["cond"] == cond.id and x["protocol"] == p)
            line += f"{d['stall_ratio']*100:7.2f}±{d['stall_ratio_ci']*100:4.2f} r{d['redundancy']:4.2f}  "
        print(line)

    # ---- Figure 1: stall ratio and redundancy for the lossy conditions
    show = [4, 6, 7, 9, 10]
    xl = {4: "Bernoulli 5%\nRTT 50", 6: "GE 5% burst 4\nRTT 50", 7: "GE 5% burst 8\nRTT 50",
          9: "GE 5% burst 4\nRTT 100", 10: "GE 5% burst 4\nRTT 200"}
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.3), dpi=170)
    for ax, key, title, unit in ((axes[0], "stall_ratio", "Stall ratio (lower is better)", 100.0),
                                 (axes[1], "redundancy", "Extra token copies sent per token (cost)", 1.0)):
        style(ax)
        width = 0.26
        for j, proto in enumerate(("tcp", "eloquent", "fixed4")):
            xs, ys, es = [], [], []
            for i, cid in enumerate(show):
                d = next(x for x in summ if x["cond"] == cid and x["protocol"] == proto)
                xs.append(i + (j - 1) * (width + 0.02)); ys.append(d[key] * unit); es.append(d[key + "_ci"] * unit)
            ax.bar(xs, ys, width, yerr=es, color=COL[proto], label=LABELS[proto],
                   error_kw=dict(ecolor="#444444", lw=1, capsize=2), zorder=3)
        ax.set_xticks(range(len(show))); ax.set_xticklabels([xl[c] for c in show], fontsize=8)
        ax.set_title(title, loc="left", fontsize=11, fontweight="bold", color=INK)
        ax.set_ylabel("% of session time" if key == "stall_ratio" else "copies per token", color=INK, fontsize=9)
    axes[0].legend(frameon=False, fontsize=8.5, loc="upper left", labelcolor=INK)
    fig.text(0.01, 0.005, f"Simulator, {a.seeds} seeds per bar, bars show 95% confidence intervals; traces: {', '.join(sorted(src))}.",
             fontsize=8, color=QUIET)
    fig.tight_layout(rect=(0, 0.03, 1, 1)); fig.savefig(out / "fig1_stall_redundancy.png"); plt.close(fig)

    # ---- Figure 2: per-token extra delay over one run (condition 6): where the freezes are
    cid = 6
    pick = next((s for s in range(a.seeds) if store[(cid, "tcp", s)].metrics()["stall_count"] >= 3), 0)
    fig, ax = plt.subplots(figsize=(8.6, 3.3), dpi=170)
    style(ax)
    for proto in ("tcp", "eloquent"):
        r = store[(cid, proto, pick)]
        extra_ms = [(d - i) * 1000 for d, i in zip(r.log.display_t, r.ideal_t)]
        ax.plot(range(len(extra_ms)), extra_ms, color=COL[proto], lw=1.6, label=LABELS[proto])
    ax.axhline(200, color="#9c9c9c", lw=1, ls=(0, (4, 3)))
    ax.text(100, 212, "200 ms stall threshold", color=QUIET, fontsize=8)
    ax.set_xlabel("Token index", color=INK, fontsize=9); ax.set_ylabel("Extra delay vs ideal (ms)", color=INK, fontsize=9)
    ax.set_title("Same loss pattern: TCP freezes last longer; Eloquent-style recovers sooner", loc="left",
                 fontsize=10.5, fontweight="bold", color=INK)
    ax.legend(frameon=False, fontsize=8.5, loc="upper right", labelcolor=INK)
    fig.text(0.01, 0.005, f"One run: GE 5% loss, burst 4, RTT 50 ms, seed {pick}.", fontsize=8, color=QUIET)
    fig.tight_layout(rect=(0, 0.04, 1, 1)); fig.savefig(out / "fig2_timeline.png"); plt.close(fig)
    print(f"\nwrote {out}/initial_runs.csv, initial_summary.csv, fig1_stall_redundancy.png, fig2_timeline.png")


if __name__ == "__main__":
    main()
