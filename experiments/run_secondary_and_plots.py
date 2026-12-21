"""Secondary trace-length experiment (short & long) + burst-length sweep plot (PDF §9.2, §8 step 4.4).

Outputs:
    results/secondary_lengths_summary.csv
    results/fig_burst_sweep.png
"""
from __future__ import annotations

import csv
import sys
import time
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    HAS_MPL = True
except ImportError:
    HAS_MPL = False
    from PIL import Image, ImageDraw, ImageFont

import controller as C
import metrics as M
import netmodel as N
import sim as S
import tokentrace as T

SEC_CONDS = [1, 6, 7]
SEC_PROTOS = [
    ("tcp", "tcp"),
    ("eloquent", "v2_eloquent"),
    ("fixed4", "v2_fixed4"),
    ("adaptive_only", "adaptive_only"),
    ("pacing_only", "pacing_only"),
    ("full", "full"),
]
SEEDS = list(range(10))

COL = {
    "tcp": "#257de0",
    "eloquent": "#f47230",
    "fixed4": "#7f8c8d",
    "adaptive_only": "#8e44ad",
    "full": "#00b894",
}
LABELS = {
    "tcp": "TCP + SSE (model)",
    "eloquent": "Eloquent-style",
    "fixed4": "Fixed k=4",
    "adaptive_only": "Adaptive only",
    "full": "Full (ours)",
}


def _pil_font(size: int):
    for name in ("arial.ttf", "DejaVuSans.ttf", "C:/Windows/Fonts/arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default()


def _hex(h: str):
    h = h.lstrip("#")
    return tuple(int(h[i : i + 2], 16) for i in (0, 2, 4))


def make_burst_sweep_plot(summ_csv: Path, out_path: Path) -> None:
    """Plot stall ratio % and redundancy vs burst length b in {1 (Bern 5%), 2, 4, 8}."""
    with open(summ_csv, "r", newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    cond_to_b = [(4, 1), (5, 2), (6, 4), (7, 8)]
    protos = ["tcp", "eloquent", "fixed4", "adaptive_only", "full"]

    if HAS_MPL:
        fig, axes = plt.subplots(1, 2, figsize=(10.8, 4.2), dpi=170)
        for ax, key, title, unit in (
            (axes[0], "stall_ratio", "Stall ratio vs burst length (5% avg loss, RTT 50 ms)", 100.0),
            (axes[1], "redundancy", "Redundancy vs burst length (extra copies/token)", 1.0),
        ):
            ax.grid(True, axis="y", color="#e3e3e3", lw=0.8)
            for s in ("top", "right"):
                ax.spines[s].set_visible(False)
            for p in protos:
                xs, ys, es = [], [], []
                for cid, b in cond_to_b:
                    r = next(x for x in rows if int(x["cond"]) == cid and x["protocol"] == p)
                    xs.append(b)
                    ys.append(float(r[key]) * unit)
                    es.append(float(r[key + "_ci"]) * unit)
                ax.errorbar(xs, ys, yerr=es, marker="o", lw=1.9, capsize=3, color=COL[p], label=LABELS[p])
            ax.set_xticks([1, 2, 4, 8])
            ax.set_xticklabels(["1\n(Bern 5%)", "2", "4", "8"])
            ax.set_xlabel("Mean burst length (packets)", fontsize=9)
            ax.set_ylabel("% of session time" if key == "stall_ratio" else "copies per token", fontsize=9)
            ax.set_title(title, loc="left", fontsize=10.5, fontweight="bold")
        axes[0].legend(frameon=False, fontsize=8, loc="upper left")
        fig.tight_layout()
        fig.savefig(out_path)
        plt.close(fig)
        return

    # Pillow fallback
    W, H = 1420, 560
    img = Image.new("RGB", (W, H), (255, 255, 255))
    dr = ImageDraw.Draw(img)
    f_title = _pil_font(20)
    f_lbl = _pil_font(14)
    f_sm = _pil_font(13)
    b_vals = [1, 2, 4, 8]
    b_labels = ["1 (Bern)", "2", "4", "8"]

    def draw_panel(x0, x1, key, title, unit):
        y0, y1 = 78, 440
        ymax = max(
            (float(next(x for x in rows if int(x["cond"]) == cid and x["protocol"] == p)[key])
             + float(next(x for x in rows if int(x["cond"]) == cid and x["protocol"] == p)[key + "_ci"])) * unit
            for cid, _ in cond_to_b
            for p in protos
        ) * 1.15
        ymax = max(ymax, 1.0)
        dr.text((x0, 32), title, fill=(25, 25, 25), font=f_title)
        dr.rectangle([x0, y0, x1, y1], outline=(190, 190, 190), width=1)
        for k in range(5):
            yv = ymax * k / 4.0
            yy = y1 - (yv / ymax) * (y1 - y0)
            dr.line([(x0, yy), (x1, yy)], fill=(230, 230, 230), width=1)
            dr.text((x0 - 8, yy - 7), f"{yv:.1f}", fill=(90, 90, 90), font=f_sm, anchor="ra")
        xs_px = [x0 + 55 + i * ((x1 - x0 - 110) / 3.0) for i in range(4)]
        for i, lbl in enumerate(b_labels):
            dr.text((xs_px[i], y1 + 12), lbl, fill=(50, 50, 50), font=f_sm, anchor="ma")
        dr.text(((x0 + x1) // 2, y1 + 36), "Mean burst length (packets)", fill=(25, 25, 25), font=f_lbl, anchor="ma")
        for j, p in enumerate(protos):
            pts = []
            off = (j - 2) * 3.0  # tiny x-offset so error bars stay readable
            for i, (cid, _b) in enumerate(cond_to_b):
                r = next(x for x in rows if int(x["cond"]) == cid and x["protocol"] == p)
                val = float(r[key]) * unit
                ci = float(r[key + "_ci"]) * unit
                xx = xs_px[i] + off
                yy = y1 - (val / ymax) * (y1 - y0)
                ey0 = max(y0, y1 - ((val + ci) / ymax) * (y1 - y0))
                ey1 = min(y1, y1 - ((max(0.0, val - ci)) / ymax) * (y1 - y0))
                dr.line([(xx, ey0), (xx, ey1)], fill=_hex(COL[p]), width=1)
                dr.line([(xx - 3, ey0), (xx + 3, ey0)], fill=_hex(COL[p]), width=1)
                dr.line([(xx - 3, ey1), (xx + 3, ey1)], fill=_hex(COL[p]), width=1)
                dr.ellipse([xx - 4, yy - 4, xx + 4, yy + 4], fill=_hex(COL[p]))
                pts.append((xx, yy))
            dr.line(pts, fill=_hex(COL[p]), width=3)

    draw_panel(80, 680, "stall_ratio", "Stall ratio % vs burst length (5% loss)", 100.0)
    draw_panel(780, 1380, "redundancy", "Redundancy vs burst length (copies/tok)", 1.0)

    lx = 80
    for p in protos:
        dr.line([(lx, 508), (lx + 24, 508)], fill=_hex(COL[p]), width=3)
        dr.ellipse([lx + 8, 504, lx + 16, 512], fill=_hex(COL[p]))
        dr.text((lx + 32, 500), LABELS[p], fill=(35, 35, 35), font=f_lbl)
        lx += 225
    dr.text((80, 535), "30 held-out seeds (0..29), 95% CI error bars; RTT 50 ms, 10 Mbps; real Ollama medium traces (Pillow fallback).", fill=(100, 100, 100), font=f_sm)
    img.save(out_path)


def main() -> int:
    t0 = time.perf_counter()
    cfg = C.ControllerConfig.from_json(ROOT / "configs" / "tuned_controller.json")
    tdir = ROOT / "traces" if any((ROOT / "traces").glob("*.json")) else ROOT / "traces_synthetic"
    all_traces = T.load_dir(tdir)

    rows = []
    for lc in ("short", "long"):
        trs = [t for t in all_traces if t.length_class == lc]
        if not trs:
            continue
        print(f"Secondary length={lc} ({len(trs)} traces) ...")
        for cid in SEC_CONDS:
            cond = N.condition_by_id(cid)
            for pname, pkey in SEC_PROTOS:
                f = S.make_protocol(pkey, cfg=cfg)
                vals = defaultdict(list)
                for s in SEEDS:
                    tr = trs[s % len(trs)]
                    m = f(tr, cond, s).metrics()
                    for k in ("stall_ratio", "underrun_ratio", "redundancy", "ttft_s", "qoe", "qoe_paced", "delivered_fraction"):
                        vals[k].append(m.get(k, 0.0))
                d = dict(length_class=lc, cond=cid, cond_label=cond.label(), protocol=pname, n=len(SEEDS), n_traces=len(trs))
                for k, vs in vals.items():
                    mu, hw = M.mean_ci95(vs)
                    d[k] = mu
                    d[k + "_ci"] = hw
                rows.append(d)

    out_dir = ROOT / "results"
    out_csv = out_dir / "secondary_lengths_summary.csv"
    with open(out_csv, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    print(f"\nSecondary trace lengths (10 seeds, stall% | red):")
    for lc in ("short", "long"):
        print(f"--- {lc.upper()} ---")
        for cid in SEC_CONDS:
            line = f"  c{cid}: "
            for pname, _ in SEC_PROTOS:
                r = next(x for x in rows if x["length_class"] == lc and x["cond"] == cid and x["protocol"] == pname)
                line += f"{pname[:5]}={r['stall_ratio']*100:4.2f}%/r{r['redundancy']:4.2f}  "
            print(line)

    burst_png = out_dir / "fig_burst_sweep.png"
    make_burst_sweep_plot(out_dir / "phase3_summary.csv", burst_png)
    print(f"\nWrote {out_csv} and {burst_png} in {time.perf_counter()-t0:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
