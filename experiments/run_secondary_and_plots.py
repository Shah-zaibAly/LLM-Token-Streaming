"""Secondary trace-length experiment (short & long) + burst-length sweep plot.

Uses spec defaults (configs/spec_controller.json) and held-out seeds 0..9 in
BOTH raw and paced modes so comparisons stay strictly fair.

Outputs:
    results/secondary_lengths_summary.csv
    results/fig_burst_sweep.png
"""
from __future__ import annotations

import csv
import math
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import List

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

from PIL import Image, ImageDraw, ImageFont

import controller as C
import metrics as M
import netmodel as N
import sim as S
import tokentrace as T

SEC_CONDS = [1, 6, 7]
SEC_PROTOS = [
    ("tcp", "tcp"),
    ("eloquent", "eloquent"),
    ("fixed4", "fixed4"),
    ("full_k10", "full"),
]
SEEDS = list(range(10))

PAPER = (251, 250, 247)
GRID = (230, 227, 218)
BORDER = (216, 212, 202)
INK = (28, 27, 24)
INK2 = (74, 72, 66)
MUTED = (99, 96, 88)
VERMILION = (184, 50, 39)

COL = {
    "tcp": INK,
    "eloquent": (96, 92, 84),
    "fixed4": (158, 154, 145),
    "full_k10": VERMILION,
}
LABELS = {
    "tcp": "TCP (paced)",
    "eloquent": "Eloquent (paced)",
    "fixed4": "Fixed k=4 (paced)",
    "full_k10": "Full k_max=10 (paced)",
}


def _font(size: int):
    for name in ("arial.ttf", "DejaVuSans.ttf", "C:/Windows/Fonts/consola.ttf", "C:/Windows/Fonts/arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default()


def _nice_ticks(ymax: float, max_ticks: int = 5) -> List[float]:
    if ymax <= 0:
        return [0.0, 2.0, 4.0]
    raw = ymax / max_ticks
    mag = 10 ** math.floor(math.log10(raw))
    for mult in (1, 2, 5, 10):
        step = mult * mag
        if ymax / step <= max_ticks:
            break
    top = math.ceil(ymax / step) * step
    out, v = [], 0.0
    while v <= top + 1e-9:
        out.append(round(v, 4))
        v += step
    return out


def make_burst_sweep_plot(summ_csv: Path, out_path: Path) -> None:
    """Numeric x-axis (1, 2, 4, 8), round y-ticks, offset error bars, direct end labels."""
    with open(summ_csv, "r", newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    cond_to_b = [(4, 1), (5, 2), (6, 4), (7, 8)]
    protos = ["eloquent", "fixed4", "tcp", "full_k10"]

    W, H = 1380, 520
    img = Image.new("RGB", (W, H), PAPER)
    dr = ImageDraw.Draw(img)
    ft = _font(20)
    fs = _font(12)

    def draw_panel(x0, x1, key, title, unit):
        y0, y1 = 74, 412
        vals = [
            (float(next(x for x in rows if int(x["cond"]) == cid and x["protocol"] == p and x["display_mode"] == "paced")[key])
             + float(next(x for x in rows if int(x["cond"]) == cid and x["protocol"] == p and x["display_mode"] == "paced")[key + "_ci"])) * unit
            for cid, _ in cond_to_b for p in protos
        ]
        ticks = _nice_ticks(max(vals, default=1.0) * 1.12, 5)
        ymax = ticks[-1]
        dr.text((x0, 26), title, fill=INK, font=ft)
        dr.rectangle([x0, y0, x1, y1], fill=PAPER, outline=BORDER, width=1)
        for tv in ticks:
            yy = y1 - (tv / ymax) * (y1 - y0)
            dr.line([(x0, yy), (x1, yy)], fill=GRID, width=1)
            dr.text((x0 - 8, yy), f"{tv:g}", fill=MUTED, font=fs, anchor="rm")

        def x_num(bv, j):
            # True numeric scale 0.6..8.4 with small jitter offset to separate overlapping error bars
            return x0 + 24 + ((bv - 0.6) / 7.8) * (x1 - x0 - 150) + (j - 1.5) * 4.5

        for bv, lbl in ((1, "1 (Bern)"), (2, "2"), (4, "4"), (8, "8")):
            xx = x_num(bv, 1.5)
            dr.text((xx, y1 + 12), lbl, fill=INK2, font=fs, anchor="ma")
        dr.text(((x0 + x1 - 120) // 2, y1 + 34), "Burst length (packets; x=1 is independent Bernoulli 5%)", fill=MUTED, font=fs, anchor="ma")

        end_labels = []
        for j, p in enumerate(protos):
            pts = []
            for cid, bv in cond_to_b:
                r = next(x for x in rows if int(x["cond"]) == cid and x["protocol"] == p and x["display_mode"] == "paced")
                val = float(r[key]) * unit
                ci = float(r[key + "_ci"]) * unit
                xx = x_num(bv, j)
                yy = y1 - (val / ymax) * (y1 - y0)
                ey0 = max(y0, y1 - ((val + ci) / ymax) * (y1 - y0))
                ey1 = min(y1, y1 - ((max(0.0, val - ci)) / ymax) * (y1 - y0))
                dr.line([(xx, ey0), (xx, ey1)], fill=COL[p], width=1)
                dr.line([(xx - 3, ey0), (xx + 3, ey0)], fill=COL[p], width=1)
                dr.line([(xx - 3, ey1), (xx + 3, ey1)], fill=COL[p], width=1)
                r_pt = 4 if p == "full_k10" else 3
                dr.ellipse([xx - r_pt, yy - r_pt, xx + r_pt, yy + r_pt], fill=COL[p])
                pts.append((xx, yy))
            dr.line(pts, fill=COL[p], width=3 if p == "full_k10" else 2)
            end_labels.append((pts[-1][1], p, LABELS[p]))

        end_labels.sort()
        for i in range(1, len(end_labels)):
            if end_labels[i][0] - end_labels[i - 1][0] < 16:
                end_labels[i] = (end_labels[i - 1][0] + 16, end_labels[i][1], end_labels[i][2])
        for yy, p, lbl in end_labels:
            dr.text((x1 - 118, min(y1 - 4, yy)), lbl, fill=COL[p], font=fs, anchor="lm")

    draw_panel(76, 656, "stall_ratio", "Stall ratio % vs burst length (paced)", 100.0)
    draw_panel(740, 1320, "redundancy", "Extra copies / token vs burst length", 1.0)
    dr.text((76, 488), "Held-out seeds 0..29 (n=30, disjoint from tuning 1000..1009) | 5% avg loss, RTT 50 ms, 10 Mbps | Shared pacer (0.8x, prebuf 50 ms) | 95% CI.", fill=MUTED, font=fs)
    img.save(out_path)


def main() -> int:
    t0 = time.perf_counter()
    spec_path = ROOT / "configs" / "spec_controller.json"
    cfg = C.ControllerConfig.from_json(spec_path) if spec_path.exists() else C.ControllerConfig()
    tdir = ROOT / "traces" if any((ROOT / "traces").glob("*.json")) else ROOT / "traces_synthetic"
    all_traces = T.load_dir(tdir)

    rows = []
    for lc in ("short", "long"):
        trs = [t for t in all_traces if t.length_class == lc]
        if not trs:
            continue
        for cid in SEC_CONDS:
            cond = N.condition_by_id(cid)
            for dmode in ("raw", "paced"):
                is_paced = dmode == "paced"
                for pname, pkey in SEC_PROTOS:
                    vals = defaultdict(list)
                    for s in SEEDS:
                        tr = trs[s % len(trs)]
                        if pkey == "tcp":
                            m = S.run_tcp(tr, cond, s, paced=is_paced, cfg=cfg).metrics()
                        else:
                            m = S.run_udp_v2(tr, cond, s, pkey, cfg=cfg, paced=is_paced).metrics()
                        for k in ("stall_ratio", "ttft_s", "ttlt_s", "redundancy", "delivered_fraction"):
                            vals[k].append(m.get(k, 0.0))
                    d = dict(
                        length_class=lc,
                        cond=cid,
                        protocol=pname,
                        display_mode=dmode,
                        seed_set="held_out_0_9",
                        n=len(SEEDS),
                    )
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

    burst_png = out_dir / "fig_burst_sweep.png"
    make_burst_sweep_plot(out_dir / "phase3_summary.csv", burst_png)
    print(f"Wrote {out_csv} and {burst_png} in {time.perf_counter()-t0:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
