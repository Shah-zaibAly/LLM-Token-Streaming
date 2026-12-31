"""Generate Swiss-Lab-Report publication figures from `results_sim/*.csv`.

Uses Pillow (PIL) so figures render identically in headless/offline environments
without requiring matplotlib, while strictly following the project's Swiss Lab
Report visual discipline:
  - Flat white surface, thin 1px borders, no gradients or emoji
  - Red (#b83227) strictly reserved for our adaptive protocol (b1 / b1_tuned)
  - Monospace/clean numeric labels taken directly from CSVs (never hardcoded)

Outputs (under `results_sim/`):
  - `results_sim/fig_b1_pareto.png`
  - `results_sim/fig_c1_heatmap.png`
  - `results_sim/fig_c2_rtt_sweep.png`
  - `results_sim/fig_d1_d2_rates.png`
"""
from __future__ import annotations

import csv
import math
from pathlib import Path
from typing import Dict, List, Tuple

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
SIM_DIR = ROOT / "results_sim"

BG = (255, 255, 255)
INK = (26, 26, 26)
MUTED = (110, 110, 110)
GRID = (228, 228, 228)
BORDER = (180, 180, 180)
RED = (184, 50, 39)      # #b83227 -- strictly reserved for our adaptive protocol (b1)
DARK = (40, 44, 52)
BLUE = (45, 95, 154)
TEAL = (42, 128, 116)
AMBER = (176, 122, 34)
GRAY = (135, 135, 135)
SLATE = (92, 102, 118)

PROTO_COLORS = {
    "b1_tuned": RED,
    "b1": RED,
    "full": (198, 108, 96),
    "dup": BLUE,
    "fixed2": TEAL,
    "eloquent": AMBER,
    "retx_only": SLATE,
    "tcp": DARK,
}


def _load_font(size: int) -> ImageFont.ImageFont:
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
    ):
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                pass
    return ImageFont.load_default()


def _read_csv(path: Path) -> List[Dict[str, str]]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def plot_b1_pareto() -> None:
    rows = _read_csv(SIM_DIR / "b1_heldout_summary.csv")
    if not rows:
        return
    W, H = 1280, 560
    im = Image.new("RGB", (W, H), BG)
    dr = ImageDraw.Draw(im)
    f_title = _load_font(18)
    f_sub = _load_font(13)
    f_sm = _load_font(11)

    dr.text((36, 20), "B1 HELD-OUT EVALUATION: STALL RATIO VS. REDUNDANCY (PACED, n=30)", fill=INK, font=f_title)
    dr.text((36, 44), "Held-out seeds 0..29 | Red = b1_tuned (frozen from disjoint tuning/val seeds) | Error bars = 95% bootstrap CI", fill=MUTED, font=f_sub)

    panels = [(6, "Cond #6: 5% Bursty Loss, 50 ms RTT"), (10, "Cond #10: 5% Bursty Loss, 200 ms RTT")]
    protos = ["tcp", "retx_only", "dup", "fixed2", "eloquent", "full", "b1", "b1_tuned"]

    for pidx, (cid, ptitle) in enumerate(panels):
        x0 = 70 + pidx * 610
        y0 = 95
        pw, ph = 520, 380
        dr.rectangle([x0, y0, x0 + pw, y0 + ph], outline=BORDER, width=1)
        dr.text((x0, y0 - 22), ptitle, fill=INK, font=f_sub)

        sub = {r["protocol"]: r for r in rows if int(r["cond"]) == cid and r["display_mode"] == "paced"}
        if not sub:
            continue
        max_x = max(1.5, max(float(sub[p]["redundancy_mean"]) for p in protos if p in sub) * 1.15)
        max_y = max(1.0, max(float(sub[p]["stall_ci_hi_pct"]) for p in protos if p in sub) * 1.15)

        for g in range(5):
            gy = y0 + ph - int(ph * g / 4)
            dr.line([(x0, gy), (x0 + pw, gy)], fill=GRID, width=1)
            dr.text((x0 - 48, gy - 6), f"{max_y * g / 4:.1f}%", fill=MUTED, font=f_sm)
            gx = x0 + int(pw * g / 4)
            dr.line([(gx, y0), (gx, y0 + ph)], fill=GRID, width=1)
            dr.text((gx - 12, y0 + ph + 8), f"{max_x * g / 4:.1f}x", fill=MUTED, font=f_sm)

        dr.text((x0 + pw // 2 - 70, y0 + ph + 28), "Extra copies / token", fill=MUTED, font=f_sm)
        dr.text((x0 - 58, y0 - 20), "Stall %", fill=MUTED, font=f_sm)

        for p in protos:
            if p not in sub:
                continue
            r = sub[p]
            rx = float(r["redundancy_mean"])
            sy = float(r["stall_mean_pct"])
            slo = float(r["stall_ci_lo_pct"])
            shi = float(r["stall_ci_hi_pct"])
            px = x0 + int((rx / max_x) * pw)
            py = y0 + ph - int((sy / max_y) * ph)
            py_lo = y0 + ph - int((slo / max_y) * ph)
            py_hi = y0 + ph - int((shi / max_y) * ph)
            col = PROTO_COLORS.get(p, GRAY)
            dr.line([(px, py_lo), (px, py_hi)], fill=col, width=2)
            rad = 6 if p in ("b1_tuned", "b1") else 4
            dr.ellipse([px - rad, py - rad, px + rad, py + rad], fill=col, outline=INK if p == "b1_tuned" else col)
            dr.text((px + 8, py - 6), p, fill=col, font=f_sm)

    im.save(SIM_DIR / "fig_b1_pareto.png")


def plot_c1_heatmap() -> None:
    rows = _read_csv(SIM_DIR / "c1_loss_burst_winners.csv")
    if not rows:
        return
    losses = sorted({float(r["loss_pct"]) for r in rows})
    bursts = sorted({float(r["mean_burst"]) for r in rows})
    lookup = {(float(r["loss_pct"]), float(r["mean_burst"])): r for r in rows}

    W, H = 980, 620
    im = Image.new("RGB", (W, H), BG)
    dr = ImageDraw.Draw(im)
    f_title = _load_font(18)
    f_sub = _load_font(13)
    f_sm = _load_font(11)

    dr.text((36, 20), "C1: LOSS x BURST LENGTH HEATMAP (PACED, 50 ms RTT, n=15/cell)", fill=INK, font=f_title)
    dr.text((36, 44), "Cell label = winning protocol (lowest stall, tie-break lowest redundancy within 0.05%) + B1 stall%", fill=MUTED, font=f_sub)

    x0, y0 = 110, 95
    cw, ch = 155, 72
    fills = {
        "b1": (245, 224, 222),
        "full": (248, 234, 230),
        "dup": (222, 234, 246),
        "fixed2": (220, 240, 236),
        "eloquent": (248, 238, 214),
        "tcp": (232, 234, 238),
    }

    for ci, b in enumerate(bursts):
        dr.text((x0 + ci * cw + 42, y0 - 22), f"burst={b:g}", fill=INK, font=f_sub)
    for ri, lp in enumerate(losses):
        dr.text((36, y0 + ri * ch + 28), f"{lp:g}% loss", fill=INK, font=f_sub)
        for ci, b in enumerate(bursts):
            rx0 = x0 + ci * cw
            ry0 = y0 + ri * ch
            r = lookup.get((lp, b))
            if not r:
                continue
            bp = r["best_protocol"]
            dr.rectangle([rx0, ry0, rx0 + cw - 4, ry0 + ch - 4], fill=fills.get(bp, BG), outline=BORDER, width=1)
            col = PROTO_COLORS.get(bp, INK)
            dr.text((rx0 + 10, ry0 + 10), f"WIN: {bp}", fill=col, font=f_sub)
            dr.text((rx0 + 10, ry0 + 30), f"win={float(r['best_stall_pct']):.2f}%", fill=INK, font=f_sm)
            dr.text((rx0 + 10, ry0 + 46), f"b1={float(r['b1_stall_pct']):.2f}% ({float(r['b1_redundancy']):.2f}x)", fill=MUTED, font=f_sm)

    im.save(SIM_DIR / "fig_c1_heatmap.png")


def plot_c2_rtt_sweep() -> None:
    rows = _read_csv(SIM_DIR / "c2_rtt_sweep.csv")
    if not rows:
        return
    rtts = sorted({float(r["rtt_ms"]) for r in rows})
    protos = ["tcp", "retx_only", "dup", "fixed2", "eloquent", "full", "b1"]
    by_p: Dict[str, List[Tuple[float, float]]] = {p: [] for p in protos}
    for r in rows:
        p = r["protocol"]
        if p in by_p:
            by_p[p].append((float(r["rtt_ms"]), float(r["stall_mean_pct"])))
    for p in by_p:
        by_p[p].sort()

    W, H = 1040, 560
    im = Image.new("RGB", (W, H), BG)
    dr = ImageDraw.Draw(im)
    f_title = _load_font(18)
    f_sub = _load_font(13)
    f_sm = _load_font(11)

    dr.text((36, 20), "C2: RTT SWEEP AT 5% BURSTY LOSS (b=4, PACED, n=30)", fill=INK, font=f_title)
    dr.text((36, 44), "Identifies the RTT threshold where k > 1 proactive redundancy becomes necessary", fill=MUTED, font=f_sub)

    x0, y0, pw, ph = 80, 95, 760, 390
    dr.rectangle([x0, y0, x0 + pw, y0 + ph], outline=BORDER, width=1)
    max_x = max(rtts)
    max_y = max(5.0, max(v for pts in by_p.values() for _, v in pts) * 1.1)

    for g in range(6):
        gy = y0 + ph - int(ph * g / 5)
        dr.line([(x0, gy), (x0 + pw, gy)], fill=GRID, width=1)
        dr.text((22, gy - 6), f"{max_y * g / 5:.1f}%", fill=MUTED, font=f_sm)
    for rtt in rtts:
        gx = x0 + int((rtt / max_x) * pw)
        dr.line([(gx, y0), (gx, y0 + ph)], fill=GRID, width=1)
        dr.text((gx - 12, y0 + ph + 8), f"{int(rtt)}", fill=MUTED, font=f_sm)
    dr.text((x0 + pw // 2 - 40, y0 + ph + 28), "RTT (ms)", fill=MUTED, font=f_sub)

    for idx, p in enumerate(protos):
        pts = by_p[p]
        if not pts:
            continue
        col = PROTO_COLORS.get(p, GRAY)
        w = 3 if p == "b1" else 2
        coords = [(x0 + int((x / max_x) * pw), y0 + ph - int((y / max_y) * ph)) for x, y in pts]
        if len(coords) >= 2:
            dr.line(coords, fill=col, width=w)
        for cx, cy in coords:
            rad = 4 if p == "b1" else 3
            dr.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], fill=col)
        # Legend on right
        ly = y0 + 20 + idx * 28
        dr.line([(x0 + pw + 24, ly + 6), (x0 + pw + 50, ly + 6)], fill=col, width=w)
        dr.text((x0 + pw + 58, ly), p, fill=col, font=f_sub)

    im.save(SIM_DIR / "fig_c2_rtt_sweep.png")


def plot_d1_d2_rates() -> None:
    rows = _read_csv(SIM_DIR / "d1_d2_summary.csv")
    if not rows:
        return
    rates = ["20tps", "35tps", "50tps", "native"]
    protos = ["tcp", "dup", "eloquent", "b1"]

    W, H = 1120, 560
    im = Image.new("RGB", (W, H), BG)
    dr = ImageDraw.Draw(im)
    f_title = _load_font(18)
    f_sub = _load_font(13)
    f_sm = _load_font(11)

    dr.text((36, 20), "D1 & D2: REALISTIC TOKEN RATES & ONLINE PACER (COND #10, 200 ms RTT, n=30)", fill=INK, font=f_title)
    dr.text((36, 44), "Solid bar = known-rate pacer | Hatched/outline bar = strictly causal online-rate pacer (D2)", fill=MUTED, font=f_sub)

    x0, y0, pw, ph = 80, 95, 960, 380
    dr.rectangle([x0, y0, x0 + pw, y0 + ph], outline=BORDER, width=1)

    sub = {(r["rate_label"], r["protocol"], r["pacer_mode"]): float(r["stall_mean_pct"])
           for r in rows if int(r["cond"]) == 10}
    if not sub:
        return
    max_y = max(2.0, max(sub.values()) * 1.15)
    for g in range(5):
        gy = y0 + ph - int(ph * g / 4)
        dr.line([(x0, gy), (x0 + pw, gy)], fill=GRID, width=1)
        dr.text((22, gy - 6), f"{max_y * g / 4:.1f}%", fill=MUTED, font=f_sm)

    grp_w = pw // len(rates)
    bw = 20
    for ri, rl in enumerate(rates):
        gx = x0 + ri * grp_w + 24
        dr.text((gx + 55, y0 + ph + 12), rl, fill=INK, font=f_sub)
        for pi, p in enumerate(protos):
            col = PROTO_COLORS.get(p, GRAY)
            v_k = sub.get((rl, p, "known_rate"), 0.0)
            v_o = sub.get((rl, p, "online_rate"), 0.0)
            bx = gx + pi * (bw * 2 + 8)
            hk = int((v_k / max_y) * ph)
            ho = int((v_o / max_y) * ph)
            dr.rectangle([bx, y0 + ph - hk, bx + bw - 2, y0 + ph], fill=col)
            dr.rectangle([bx + bw, y0 + ph - ho, bx + 2 * bw - 2, y0 + ph], fill=BG, outline=col, width=2)

    for pi, p in enumerate(protos):
        lx = x0 + pi * 150
        col = PROTO_COLORS.get(p, GRAY)
        dr.rectangle([lx, y0 + ph + 44, lx + 14, y0 + ph + 56], fill=col)
        dr.text((lx + 20, y0 + ph + 43), p, fill=INK, font=f_sm)

    im.save(SIM_DIR / "fig_d1_d2_rates.png")


def main() -> int:
    plot_b1_pareto()
    plot_c1_heatmap()
    plot_c2_rtt_sweep()
    plot_d1_d2_rates()
    print("Generated publication figures under results_sim/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
