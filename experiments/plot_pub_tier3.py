"""Generate Swiss-Lab-Report 2x2 summary figure for Tier 3 simulator experiments.

Panels:
  (A) A8: FEC baselines vs token repetition on Cond #10 (stall %)
  (B) B6: Clairvoyant offline oracle vs online b1 redundancy across conditions
  (C) C7: Mid-stream link outage recovery (0.2s .. 5.0s)
  (D) E2: Adaptive buffer-following pacer vs fixed 0.8x pacer TTLT (s)

Output: `results_sim/fig_tier3_summary.png`
"""
from __future__ import annotations

import csv
from pathlib import Path
from typing import Dict, List

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
SIM_DIR = ROOT / "results_sim"

BG = (255, 255, 255)
INK = (26, 26, 26)
MUTED = (110, 110, 110)
GRID = (228, 228, 228)
BORDER = (180, 180, 180)
RED = (184, 50, 39)
BLUE = (45, 95, 154)
DARK = (40, 44, 52)
TEAL = (42, 128, 116)
AMBER = (176, 122, 34)


def _load_font(size: int) -> ImageFont.ImageFont:
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                pass
    return ImageFont.load_default()


def _read(name: str) -> List[Dict[str, str]]:
    p = SIM_DIR / name
    if not p.exists():
        return []
    with open(p, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def main() -> int:
    W, H = 1320, 900
    im = Image.new("RGB", (W, H), BG)
    dr = ImageDraw.Draw(im)
    ft = _load_font(17)
    fs = _load_font(12)
    fxs = _load_font(10)

    dr.text((34, 18), "TIER 3 SIMULATOR SUITE SUMMARY (SWISS LAB REPORT)", fill=INK, font=ft)
    dr.text((34, 42), "Red (#b83227) = our adaptive controller (b1) | All values read directly from results_sim/*.csv", fill=MUTED, font=fs)

    # Panel A: A8 FEC vs Repetition on Cond #10
    a8 = [r for r in _read("a8_fec_baselines.csv") if int(r["cond"]) == 10]
    x0, y0, pw, ph = 70, 95, 550, 320
    dr.rectangle([x0, y0, x0 + pw, y0 + ph], outline=BORDER, width=1)
    dr.text((x0, y0 - 20), "A. A8 FEC Baselines vs. Repetition (Cond #10, Stall %)", fill=INK, font=fs)
    if a8:
        max_y = max(2.0, max(float(r["stall_mean_pct"]) for r in a8) * 1.15)
        bw = pw // max(1, len(a8))
        for i, r in enumerate(a8):
            val = float(r["stall_mean_pct"])
            bh = int((val / max_y) * (ph - 25))
            bx = x0 + i * bw + 12
            col = RED if r["scheme"] == "b1" else (BLUE if r["scheme"] == "dup" else TEAL)
            dr.rectangle([bx, y0 + ph - bh, bx + bw - 24, y0 + ph], fill=col)
            dr.text((bx, y0 + ph - bh - 14), f"{val:.2f}%", fill=INK, font=fxs)
            dr.text((bx, y0 + ph + 6), r["scheme"][:9], fill=MUTED, font=fxs)

    # Panel B: B6 Oracle vs B1 Redundancy
    b6 = _read("b6_oracle_bound.csv")
    x0, y0 = 700, 95
    dr.rectangle([x0, y0, x0 + pw, y0 + ph], outline=BORDER, width=1)
    dr.text((x0, y0 - 20), "B. B6 Offline Oracle vs. Online b1 (Redundancy x)", fill=INK, font=fs)
    conds = [1, 4, 6, 7, 10, 11]
    if b6:
        max_y = max(1.0, max(float(r["redundancy_mean"]) for r in b6) * 1.15)
        gw = pw // len(conds)
        for i, cid in enumerate(conds):
            ro = next((x for x in b6 if int(x["cond"]) == cid and x["controller"] == "oracle_offline"), None)
            rb = next((x for x in b6 if int(x["cond"]) == cid and x["controller"] == "b1_online"), None)
            gx = x0 + i * gw + 14
            if ro:
                ho = int((float(ro["redundancy_mean"]) / max_y) * (ph - 25))
                dr.rectangle([gx, y0 + ph - ho, gx + 24, y0 + ph], fill=DARK)
            if rb:
                hb = int((float(rb["redundancy_mean"]) / max_y) * (ph - 25))
                dr.rectangle([gx + 28, y0 + ph - hb, gx + 52, y0 + ph], fill=RED)
                dr.text((gx + 22, y0 + ph - hb - 14), f"{float(rb['redundancy_mean']):.2f}", fill=RED, font=fxs)
            dr.text((gx + 16, y0 + ph + 6), f"#{cid}", fill=MUTED, font=fxs)

    # Panel C: C7 Outage recovery (Stall % vs Outage s)
    c7 = _read("c7_outage_recovery.csv")
    x0, y0 = 70, 495
    dr.rectangle([x0, y0, x0 + pw, y0 + ph], outline=BORDER, width=1)
    dr.text((x0, y0 - 20), "C. C7 Mid-Stream Outage Recovery (0.2s..5.0s, Stall %)", fill=INK, font=fs)
    if c7:
        outs = sorted({float(r["outage_s"]) for r in c7})
        max_x = max(outs)
        max_y = max(10.0, max(float(r["stall_mean_pct"]) for r in c7) * 1.1)
        pcols = {"tcp": DARK, "dup": BLUE, "eloquent": AMBER, "b1": RED}
        for proto, col in pcols.items():
            pts = sorted([(float(r["outage_s"]), float(r["stall_mean_pct"])) for r in c7 if r["protocol"] == proto])
            coords = [(x0 + int((x / max_x) * (pw - 30)) + 15, y0 + ph - int((y / max_y) * (ph - 20))) for x, y in pts]
            if len(coords) >= 2:
                dr.line(coords, fill=col, width=3 if proto == "b1" else 2)
            for cx, cy in coords:
                dr.ellipse([cx - 3, cy - 3, cx + 3, cy + 3], fill=col)
        for o in outs:
            gx = x0 + int((o / max_x) * (pw - 30)) + 15
            dr.text((gx - 10, y0 + ph + 6), f"{o:g}s", fill=MUTED, font=fxs)

    # Panel D: E2 Adaptive vs Fixed Pacer TTLT (s) for b1
    e2 = [r for r in _read("e2_adaptive_pacer.csv") if r["protocol"] == "b1"]
    x0, y0 = 700, 495
    dr.rectangle([x0, y0, x0 + pw, y0 + ph], outline=BORDER, width=1)
    dr.text((x0, y0 - 20), "D. E2 Adaptive vs. Fixed 0.8x Pacer Completion Time (TTLT s, b1)", fill=INK, font=fs)
    e2_conds = [1, 6, 7, 10]
    if e2:
        max_y = max(4.5, max(float(r["ttlt_mean_s"]) for r in e2) * 1.15)
        gw = pw // len(e2_conds)
        for i, cid in enumerate(e2_conds):
            rf = next((x for x in e2 if int(x["cond"]) == cid and x["pacer_type"] == "fixed_0.8x"), None)
            ra = next((x for x in e2 if int(x["cond"]) == cid and x["pacer_type"] == "adaptive_buf"), None)
            gx = x0 + i * gw + 24
            if rf:
                hf = int((float(rf["ttlt_mean_s"]) / max_y) * (ph - 25))
                dr.rectangle([gx, y0 + ph - hf, gx + 36, y0 + ph], fill=BLUE)
                dr.text((gx, y0 + ph - hf - 14), f"{float(rf['ttlt_mean_s']):.2f}s", fill=BLUE, font=fxs)
            if ra:
                ha = int((float(ra["ttlt_mean_s"]) / max_y) * (ph - 25))
                dr.rectangle([gx + 42, y0 + ph - ha, gx + 78, y0 + ph], fill=RED)
                dr.text((gx + 42, y0 + ph - ha - 14), f"{float(ra['ttlt_mean_s']):.2f}s", fill=RED, font=fxs)
            dr.text((gx + 26, y0 + ph + 6), f"Cond #{cid}", fill=MUTED, font=fxs)

    im.save(SIM_DIR / "fig_tier3_summary.png")
    print("Wrote results_sim/fig_tier3_summary.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
