"""Validate the network model: does measured loss / burst length match what
was configured? 100,000 packets per run, 5 seeds per setting.

    python analysis/validate_netmodel.py
Writes analysis/validation_netmodel.png and analysis/validation_netmodel.csv
"""
import csv, os, random, statistics, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import netmodel as N

N_PKTS, SEEDS = 100_000, 5
BLUE, ORANGE, INK, QUIET, GRID = "#257de0", "#f47230", "#191919", "#666666", "#e3e3e3"


def run(model):
    flags = [model.lost() for _ in range(N_PKTS)]
    bursts, run_len = [], 0
    for f in flags:
        if f: run_len += 1
        elif run_len: bursts.append(run_len); run_len = 0
    if run_len: bursts.append(run_len)
    return sum(flags) / N_PKTS, (sum(bursts) / len(bursts) if bursts else 0.0)


def sweep(make):
    rs, bs = zip(*[run(make(s)) for s in range(SEEDS)])
    return (statistics.mean(rs), statistics.stdev(rs), statistics.mean(bs), statistics.stdev(bs))


rows = []
# (a) loss rate sweep: Bernoulli and GE with burst 4
P_LIST = [0.01, 0.02, 0.03, 0.05, 0.08, 0.10]
for p in P_LIST:
    for name, mk in (("Bernoulli", lambda s, p=p: N.Bernoulli(p, random.Random(s))),
                     ("Gilbert-Elliott (burst 4)", lambda s, p=p: N.GilbertElliott(p, 4, random.Random(s)))):
        r, rsd, b, bsd = sweep(mk)
        rows.append(dict(model=name, config_loss=p, config_burst=(1 / (1 - p) if name == "Bernoulli" else 4),
                         measured_loss=r, loss_sd=rsd, measured_burst=b, burst_sd=bsd))
# (b) burst-length sweep at 5% loss
B_LIST = [2, 3, 4, 6, 8]
for L in B_LIST:
    r, rsd, b, bsd = sweep(lambda s, L=L: N.GilbertElliott(0.05, L, random.Random(s)))
    rows.append(dict(model="GE burst sweep (5% loss)", config_loss=0.05, config_burst=L,
                     measured_loss=r, loss_sd=rsd, measured_burst=b, burst_sd=bsd))

with open(os.path.join(HERE, "validation_netmodel.csv"), "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)

fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4.4), dpi=160)
for ax in (ax1, ax2):
    ax.grid(True, color=GRID, lw=0.8); ax.set_axisbelow(True)
    for s in ("top", "right"): ax.spines[s].set_visible(False)
    for s in ("left", "bottom"): ax.spines[s].set_color("#bdbdbd")
    ax.tick_params(colors=QUIET, labelsize=9)

# (a)
lim = 0.105 * 100
ax1.plot([0, lim], [0, lim], color="#9c9c9c", lw=1.2, ls=(0, (4, 3)), zorder=1)
ax1.text(7.2, 7.9, "perfect match", color=QUIET, fontsize=9, rotation=36, ha="center")
for name, col in (("Bernoulli", BLUE), ("Gilbert-Elliott (burst 4)", ORANGE)):
    sel = [r for r in rows if r["model"] == name]
    ax1.errorbar([r["config_loss"] * 100 for r in sel], [r["measured_loss"] * 100 for r in sel],
                 yerr=[2 * r["loss_sd"] * 100 for r in sel], color=col, lw=2, marker="o", ms=7,
                 mec="white", mew=1.5, capsize=3, label=name, zorder=3)
ax1.set_xlabel("Configured loss rate (%)", color=INK); ax1.set_ylabel("Measured loss rate (%)", color=INK)
ax1.set_xlim(0, lim); ax1.set_ylim(0, lim)
ax1.set_title("Loss rate matches the setting", loc="left", fontsize=11, fontweight="bold", color=INK)
ax1.legend(frameon=False, fontsize=9, loc="upper left", labelcolor=INK)

# (b)
ax2.plot([0, 9], [0, 9], color="#9c9c9c", lw=1.2, ls=(0, (4, 3)), zorder=1)
sel = [r for r in rows if r["model"].startswith("GE burst")]
ax2.errorbar([r["config_burst"] for r in sel], [r["measured_burst"] for r in sel],
             yerr=[2 * r["burst_sd"] for r in sel], color=ORANGE, lw=2, marker="o", ms=7,
             mec="white", mew=1.5, capsize=3, label="Gilbert-Elliott, 5% loss", zorder=3)
sel = [r for r in rows if r["model"] == "Bernoulli" and r["config_loss"] == 0.05][0]
ax2.errorbar([sel["config_burst"]], [sel["measured_burst"]], yerr=[2 * sel["burst_sd"]], color=BLUE,
             marker="o", ms=7, mec="white", mew=1.5, capsize=3, lw=2, label="Bernoulli, 5% loss", zorder=3)
ax2.set_xlabel("Configured mean burst length (packets)", color=INK)
ax2.set_ylabel("Measured mean burst length (packets)", color=INK)
ax2.set_xlim(0, 9); ax2.set_ylim(0, 9)
ax2.set_title("Bursts match; Bernoulli has almost none", loc="left", fontsize=11, fontweight="bold", color=INK)
ax2.legend(frameon=False, fontsize=9, loc="upper left", labelcolor=INK)

fig.text(0.01, 0.005, f"{N_PKTS:,} packets per run, mean of {SEEDS} seeds; bars show +/- 2 standard deviations.",
         fontsize=8.5, color=QUIET)
fig.tight_layout(rect=(0, 0.03, 1, 1))
fig.savefig(os.path.join(HERE, "validation_netmodel.png"))

print(f"{'model':28s} {'cfg loss':>8s} {'meas loss':>9s} {'cfg burst':>9s} {'meas burst':>10s}")
for r in rows:
    print(f"{r['model']:28s} {r['config_loss']*100:7.1f}% {r['measured_loss']*100:8.2f}% {r['config_burst']:9.2f} {r['measured_burst']:10.2f}")
