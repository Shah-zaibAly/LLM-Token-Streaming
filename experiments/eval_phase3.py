"""Fair Phase 3 evaluation: EVERY protocol in BOTH raw and paced modes on held-out seeds 0..29.

    python experiments/eval_phase3.py --seeds 30

Writes (in results/):
    phase3_runs.csv             one row per run (11 conds x 8 protos x 2 modes x N seeds)
    phase3_summary.csv          mean & 95% CI per cond x protocol x display_mode
    phase3_ablation.csv         ablation table (Eloquent, Redundancy only, Pacing only, Full k_max=10, Full k_max=6)
    fig_k_over_time.png         lost-packet strip + k(t) + buffer level + delay (round ticks, seed-set caption)
    fig_phase3_comparison.png   comparison across key conditions (round ticks, seed-set caption)
    fig_ablation.png            dedicated 4-mode (+ k_max=6) ablation chart
"""
from __future__ import annotations

import argparse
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

DISPLAY_MODES = ["raw", "paced"]
PROTO_SPECS = [
    ("tcp", "tcp", 0),
    ("eloquent", "eloquent", 10),
    ("fixed2", "fixed2", 2),
    ("fixed4", "fixed4", 4),
    ("fixed8", "fixed8", 8),
    ("dup", "dup", 0),
    ("full_k10", "full", 10),
    ("full_k6", "full", 6),
]
PROTO_NAMES = [p[0] for p in PROTO_SPECS]

METRICS = [
    "stall_ratio",
    "underrun_ratio",
    "stall_count",
    "max_stall_s",
    "ttft_s",
    "ttlt_s",
    "jitter_ms",
    "redundancy",
    "wire_bytes_per_token",
    "qoe",
    "qoe_paced",
    "late_share",
    "delivered_fraction",
    "redundancy_dropped_by_bucket",
    "peak_buffer_ms",
    "mean_k",
]

# Swiss lab-report neutral palette + single vermilion accent for Full (ours)
PAPER = (251, 250, 247)
GRID = (230, 227, 218)
BORDER = (216, 212, 202)
INK = (28, 27, 24)
INK2 = (74, 72, 66)
MUTED = (99, 96, 88)
VERMILION = (184, 50, 39)
VERM_SOFT = (226, 185, 179)

COL = {
    "tcp": INK,
    "eloquent": (96, 92, 84),
    "fixed4": (158, 154, 145),
    "adaptive_only": (122, 118, 110),
    "pacing_only": (184, 180, 170),
    "full_k10": VERMILION,
    "full_k6": (132, 36, 28),
}


def _font(size: int):
    for name in ("arial.ttf", "DejaVuSans.ttf", "C:/Windows/Fonts/consola.ttf", "C:/Windows/Fonts/arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default()


def _nice_ticks(ymax: float, max_ticks: int = 6) -> List[float]:
    if ymax <= 0:
        return [0.0, 2.0, 4.0]
    raw_step = ymax / max_ticks
    mag = 10 ** math.floor(math.log10(raw_step))
    for mult in (1, 2, 5, 10):
        step = mult * mag
        if ymax / step <= max_ticks:
            break
    top = math.ceil(ymax / step) * step
    ticks = []
    v = 0.0
    while v <= top + 1e-9:
        ticks.append(round(v, 4))
        v += step
    return ticks


def _make_fig_k_over_time(store, seeds: int, seed_label: str, out_path: Path, cfg: C.ControllerConfig) -> None:
    pick_cid, pick_seed = 7, 1
    if (pick_cid, "full_k10", "paced", pick_seed) not in store:
        pick_cid, pick_seed = next((c, s) for c in (7, 6) for s in range(seeds) if (c, "full_k10", "paced", s) in store)
    rf = store[(pick_cid, "full_k10", "paced", pick_seed)]
    rt = store[(pick_cid, "tcp", "paced", pick_seed)]
    re = store[(pick_cid, "eloquent", "paced", pick_seed)]
    cond = N.condition_by_id(pick_cid)

    W, H = 1400, 900
    img = Image.new("RGB", (W, H), PAPER)
    dr = ImageDraw.Draw(img)
    ft = _font(22)
    fl = _font(14)
    fs = _font(12)

    k_log = rf.traces["k_log"]
    ts = [e.t for e in k_log]
    ks = [e.chosen_k for e in k_log]
    buf_ts = [t for t, _ in rf.traces["buffer_trace"]]
    buf_ms = [b for _, b in rf.traces["buffer_trace"]]
    lost_ts = [t for t, _, was_lost in rf.traces["lost_events"] if was_lost]

    t_max = max(ts[-1] if ts else 1.0, buf_ts[-1] if buf_ts else 1.0, 1.0)
    ml, mr = 86, 100
    pw = W - ml - mr

    def x_of(t):
        return ml + (max(0.0, min(t_max, t)) / t_max) * pw

    dr.text((ml, 22), f"Controller k(t), buffer level, and packet drops — {cond.label()}, seed {pick_seed} (paced)", fill=INK, font=ft)

    # Top strip: dropped packets
    sy0, sy1 = 68, 108
    dr.rectangle([ml, sy0, ml + pw, sy1], fill=(241, 239, 233), outline=BORDER, width=1)
    for lt in lost_ts:
        xx = x_of(lt)
        dr.line([(xx, sy0 + 2), (xx, sy1 - 2)], fill=VERMILION, width=2)
    dr.text((ml - 10, (sy0 + sy1) // 2), "Drops", fill=INK2, font=fs, anchor="rm")
    dr.text((ml + pw + 10, (sy0 + sy1) // 2), f"{len(lost_ts)} pkts", fill=VERMILION, font=fs, anchor="lm")

    # Main panel: k(t) + buffer level
    my0, my1 = 128, 498
    k_ticks = [0, 2, 4, 6, 8, 10]
    k_top = 10.0
    b_ticks = _nice_ticks(max(500.0, max(buf_ms, default=0.0) * 1.08), 5)
    b_top = b_ticks[-1]

    dr.rectangle([ml, my0, ml + pw, my1], fill=PAPER, outline=BORDER, width=1)
    for kt in k_ticks:
        yy = my1 - (kt / k_top) * (my1 - my0)
        dr.line([(ml, yy), (ml + pw, yy)], fill=GRID, width=1)
        dr.text((ml - 10, yy), f"k={kt}", fill=VERMILION, font=fs, anchor="rm")
    for bt in b_ticks:
        yy = my1 - (bt / b_top) * (my1 - my0)
        dr.text((ml + pw + 10, yy), f"{bt:.0f} ms", fill=INK2, font=fs, anchor="lm")

    for thr, lbl in ((cfg.buf_low_ms, f"low {cfg.buf_low_ms:.0f} ms"), (cfg.buf_high_ms, f"high {cfg.buf_high_ms:.0f} ms")):
        if thr <= b_top:
            yy = my1 - (thr / b_top) * (my1 - my0)
            for dx in range(0, int(pw), 10):
                dr.line([(ml + dx, yy), (min(ml + pw, ml + dx + 5), yy)], fill=(150, 145, 136), width=1)
            dr.text((ml + 8, yy - 13), lbl, fill=MUTED, font=fs)

    # Buffer line
    pts_b = []
    for i in range(len(buf_ts)):
        xx = x_of(buf_ts[i])
        yy = my1 - (max(0.0, min(b_top, buf_ms[i])) / b_top) * (my1 - my0)
        if i > 0:
            pts_b.append((xx, pts_b[-1][1]))
        pts_b.append((xx, yy))
    if len(pts_b) > 1:
        dr.line(pts_b, fill=INK2, width=2)

    # k(t) step line
    pts_k = []
    for i in range(len(ts)):
        xx = x_of(ts[i])
        yy = my1 - (max(0.0, min(k_top, ks[i])) / k_top) * (my1 - my0)
        if i > 0:
            pts_k.append((xx, pts_k[-1][1]))
        pts_k.append((xx, yy))
    if len(pts_k) > 1:
        dr.line(pts_k, fill=VERMILION, width=3)

    dr.text((ml + pw - 10, my0 + 10), "Red = k(t) window (left axis)   Charcoal = playout buffer (right axis)", fill=INK2, font=fs, anchor="ra")

    # Bottom panel: extra delay vs ideal (all 3 paced equally!)
    dy0, dy1 = 540, 825
    ext_series = []
    max_ext = 200.0
    for lbl, res, col, w in (
        ("TCP (paced)", rt, INK, 2),
        ("Eloquent (paced)", re, (110, 106, 98), 2),
        ("Full k_max=10 (paced)", rf, VERMILION, 3),
    ):
        ext = [(d - i) * 1000.0 for d, i in zip(res.log.display_t, res.ideal_t)]
        max_ext = max(max_ext, max(ext, default=0.0))
        ext_series.append((lbl, res.log.gen_t, ext, col, w))
    d_ticks = _nice_ticks(max_ext * 1.05, 5)
    d_top = d_ticks[-1]
    dr.rectangle([ml, dy0, ml + pw, dy1], fill=PAPER, outline=BORDER, width=1)
    for dt in d_ticks:
        yy = dy1 - (dt / d_top) * (dy1 - dy0)
        dr.line([(ml, yy), (ml + pw, yy)], fill=GRID, width=1)
        dr.text((ml - 10, yy), f"{dt:.0f}", fill=MUTED, font=fs, anchor="rm")
    dr.text((ml - 62, (dy0 + dy1) // 2), "Delay ms", fill=INK2, font=fs, anchor="lm")
    for lbl, gx, ext, col, w in ext_series:
        pts = [(x_of(t), dy1 - (max(0.0, min(d_top, v)) / d_top) * (dy1 - dy0)) for t, v in zip(gx, ext)]
        if len(pts) > 1:
            dr.line(pts, fill=col, width=w)
    dr.text((ml + pw - 10, dy0 + 10), "Extra display delay vs ideal (ms) — all protocols paced equally at 0.8x, prebuf 50 ms", fill=INK2, font=fs, anchor="ra")

    for i in range(6):
        tv = t_max * i / 5.0
        dr.text((x_of(tv), dy1 + 10), f"{tv:.1f}s", fill=MUTED, font=fs, anchor="ma")
    dr.text((ml, H - 28), f"{seed_label} | Token-bucket={int(cfg.rate_limit_bps/1000)} kbps | Stall threshold = 200 ms excess over gen gap (>10 ms).", fill=MUTED, font=fs)
    img.save(out_path)


def _make_fig_ablation(abl_rows, seed_label: str, out_path: Path) -> None:
    W, H = 1340, 520
    img = Image.new("RGB", (W, H), PAPER)
    dr = ImageDraw.Draw(img)
    ft = _font(20)
    fl = _font(13)
    fs = _font(12)

    conds = [6, 7, 10]
    clbl = {6: "GE 5% burst 4\nRTT 50 ms", 7: "GE 5% burst 8\nRTT 50 ms", 10: "GE 5% burst 4\nRTT 200 ms"}
    modes = [
        ("eloquent_raw", "Eloquent (raw)", (96, 92, 84)),
        ("redundancy_only", "Redundancy only", (130, 126, 118)),
        ("pacing_only", "Pacing only (k=4)", (180, 176, 166)),
        ("full_k10", "Full k_max=10", VERMILION),
        ("full_k6", "Full k_max=6", (126, 36, 28)),
    ]

    def panel(x0, x1, suffix, title):
        y0, y1 = 76, 408
        vals = []
        for r in abl_rows:
            for c in conds:
                s_val, s_ci = r[f"c{c}_{suffix}_raw"]
                vals.append(s_val + s_ci)
        ticks = _nice_ticks(max(vals, default=1.0) * 1.12, 5)
        ymax = ticks[-1]
        dr.text((x0, 28), title, fill=INK, font=ft)
        dr.rectangle([x0, y0, x1, y1], fill=PAPER, outline=BORDER, width=1)
        for tv in ticks:
            yy = y1 - (tv / ymax) * (y1 - y0)
            dr.line([(x0, yy), (x1, yy)], fill=GRID, width=1)
            dr.text((x0 - 8, yy), f"{tv:g}", fill=MUTED, font=fs, anchor="rm")
        gw = (x1 - x0) / len(conds)
        bw = (gw * 0.78) / len(modes)
        for i, c in enumerate(conds):
            gx = x0 + i * gw + gw * 0.11
            for j, (key, _lbl, col) in enumerate(modes):
                r = next(x for x in abl_rows if x["key"] == key)
                val, ci = r[f"c{c}_{suffix}_raw"]
                bx0 = gx + j * bw + 2
                bx1 = bx0 + bw - 4
                by0 = y1 - (val / ymax) * (y1 - y0)
                dr.rectangle([bx0, by0, bx1, y1], fill=col)
                mid = (bx0 + bx1) / 2.0
                ey0 = max(y0, y1 - ((val + ci) / ymax) * (y1 - y0))
                ey1 = min(y1, y1 - ((max(0.0, val - ci)) / ymax) * (y1 - y0))
                dr.line([(mid, ey0), (mid, ey1)], fill=INK, width=1)
                dr.line([(mid - 3, ey0), (mid + 3, ey0)], fill=INK, width=1)
                dr.line([(mid - 3, ey1), (mid + 3, ey1)], fill=INK, width=1)
            dr.text((x0 + (i + 0.5) * gw, y1 + 12), clbl[c].split("\n")[0], fill=INK2, font=fs, anchor="ma")
            dr.text((x0 + (i + 0.5) * gw, y1 + 28), clbl[c].split("\n")[1], fill=MUTED, font=fs, anchor="ma")

    panel(78, 636, "stall", "Ablation: stall ratio % (lower is better)")
    panel(730, 1288, "red", "Ablation: extra copies per token")

    lx = 78
    for _key, lbl, col in modes:
        dr.rectangle([lx, 466, lx + 14, 480], fill=col)
        dr.text((lx + 20, 465), lbl, fill=INK2, font=fl)
        lx += 210
    dr.text((78, 494), f"{seed_label} | Bars show mean ± 95% CI. Shared pacer (0.8x, prebuf 50 ms) for pacing_only and Full modes.", fill=MUTED, font=fs)
    img.save(out_path)


def _make_fig_comparison(summ, seed_label: str, out_path: Path) -> None:
    """Dot-and-whisker stall plot (sqrt scale so tall RTT 200 stays readable) + redundancy bars (paced mode)."""
    W, H = 1380, 520
    img = Image.new("RGB", (W, H), PAPER)
    dr = ImageDraw.Draw(img)
    ft = _font(20)
    fl = _font(13)
    fs = _font(12)

    show = [1, 4, 6, 7, 10, 11]
    xl = {1: "Clean", 4: "Bern 5%", 6: "GE b=4", 7: "GE b=8", 10: "RTT 200", 11: "1 Mbps"}
    protos = [("tcp", "TCP (paced)"), ("eloquent", "Eloquent (paced)"), ("fixed4", "Fixed k=4 (paced)"), ("full_k10", "Full k_max=10 (paced)")]

    # Left: dot-and-whisker with sqrt scale so low values AND tall RTT 200 remain readable
    x0, x1, y0, y1 = 80, 650, 76, 412
    dr.text((x0, 28), "Stall ratio % — paced mode (sqrt scale, 95% CI)", fill=INK, font=ft)
    dr.rectangle([x0, y0, x1, y1], fill=PAPER, outline=BORDER, width=1)
    y_max = 16.0
    def y_sq(v):
        v = max(0.0, min(y_max, v))
        return y1 - (math.sqrt(v) / math.sqrt(y_max)) * (y1 - y0)
    for tv in (0, 1, 2, 4, 8, 12, 16):
        yy = y_sq(tv)
        dr.line([(x0, yy), (x1, yy)], fill=GRID, width=1)
        dr.text((x0 - 8, yy), f"{tv}%", fill=MUTED, font=fs, anchor="rm")
    gw = (x1 - x0) / len(show)
    for i, cid in enumerate(show):
        cx = x0 + (i + 0.5) * gw
        for j, (p, _lbl) in enumerate(protos):
            d = next(x for x in summ if x["cond"] == cid and x["protocol"] == p and x["display_mode"] == "paced")
            val, ci = d["stall_ratio"] * 100.0, d["stall_ratio_ci"] * 100.0
            xx = cx + (j - 1.5) * 14
            yy = y_sq(val)
            ey0 = y_sq(val + ci)
            ey1 = y_sq(max(0.0, val - ci))
            dr.line([(xx, ey0), (xx, ey1)], fill=COL[p], width=2)
            dr.line([(xx - 3, ey0), (xx + 3, ey0)], fill=COL[p], width=1)
            dr.line([(xx - 3, ey1), (xx + 3, ey1)], fill=COL[p], width=1)
            dr.ellipse([xx - 4, yy - 4, xx + 4, yy + 4], fill=COL[p])
        dr.text((cx, y1 + 12), xl[cid], fill=INK2, font=fs, anchor="ma")

    # Right: redundancy bars (linear, round ticks)
    rx0, rx1 = 740, 1320
    dr.text((rx0, 28), "Extra copies per token — paced mode (95% CI)", fill=INK, font=ft)
    dr.rectangle([rx0, y0, rx1, y1], fill=PAPER, outline=BORDER, width=1)
    r_max_val = max(
        next(x for x in summ if x["cond"] == cid and x["protocol"] == p and x["display_mode"] == "paced")["redundancy"]
        + next(x for x in summ if x["cond"] == cid and x["protocol"] == p and x["display_mode"] == "paced")["redundancy_ci"]
        for cid in show for p, _ in protos
    )
    r_ticks = _nice_ticks(r_max_val * 1.1, 5)
    r_top = r_ticks[-1]
    for tv in r_ticks:
        yy = y1 - (tv / r_top) * (y1 - y0)
        dr.line([(rx0, yy), (rx1, yy)], fill=GRID, width=1)
        dr.text((rx0 - 8, yy), f"{tv:g}", fill=MUTED, font=fs, anchor="rm")
    rgw = (rx1 - rx0) / len(show)
    bw = (rgw * 0.78) / len(protos)
    for i, cid in enumerate(show):
        gx = rx0 + i * rgw + rgw * 0.11
        for j, (p, _lbl) in enumerate(protos):
            d = next(x for x in summ if x["cond"] == cid and x["protocol"] == p and x["display_mode"] == "paced")
            val, ci = d["redundancy"], d["redundancy_ci"]
            bx0 = gx + j * bw + 2
            bx1 = bx0 + bw - 4
            by0 = y1 - (val / r_top) * (y1 - y0)
            dr.rectangle([bx0, by0, bx1, y1], fill=COL[p])
            mid = (bx0 + bx1) / 2.0
            ey0 = max(y0, y1 - ((val + ci) / r_top) * (y1 - y0))
            ey1 = min(y1, y1 - ((max(0.0, val - ci)) / r_top) * (y1 - y0))
            dr.line([(mid, ey0), (mid, ey1)], fill=INK, width=1)
        dr.text((rx0 + (i + 0.5) * rgw, y1 + 12), xl[cid], fill=INK2, font=fs, anchor="ma")

    lx = 80
    for p, lbl in protos:
        dr.rectangle([lx, 464, lx + 14, 478], fill=COL[p])
        dr.text((lx + 20, 463), lbl, fill=INK2, font=fl)
        lx += 210
    dr.text((80, 492), f"{seed_label} | Every protocol uses the identical shared pacer (0.8x, prebuf 50 ms). Overlapping CIs = no clear difference.", fill=MUTED, font=fs)
    img.save(out_path)


def main() -> None:
    t0 = time.perf_counter()
    ap = argparse.ArgumentParser()
    ap.add_argument("--traces", default=None)
    ap.add_argument("--seeds", type=int, default=30)
    ap.add_argument("--out", default=str(ROOT / "results"))
    a = ap.parse_args()

    tdir = Path(a.traces) if a.traces else (ROOT / "traces" if any((ROOT / "traces").glob("*.json")) else ROOT / "traces_synthetic")
    traces = [t for t in T.load_dir(tdir) if t.length_class == "medium"]
    if not traces:
        raise SystemExit(f"no medium traces in {tdir}")
    src_label = ", ".join(sorted({t.source for t in traces}))

    spec_path = ROOT / "configs" / "spec_controller.json"
    cfg_k10 = C.ControllerConfig.from_json(spec_path) if spec_path.exists() else C.ControllerConfig()
    cfg_k10.k_max = 10
    cfg_k6 = C.ControllerConfig(**vars(cfg_k10))
    cfg_k6.k_max = 6

    seed_list = list(range(a.seeds))
    seed_set_id = f"held_out_0_{a.seeds - 1}"
    seed_label = f"Held-out seeds 0..{a.seeds - 1} (n={a.seeds}, disjoint from tuning 1000..1009) | traces: {src_label}"

    print(f"Fair matrix eval: {seed_label}")
    print(f"cfg_k10: lf={cfg_k10.loss_floor}, bm={cfg_k10.burst_mult}, buf=({cfg_k10.buf_low_ms},{cfg_k10.buf_high_ms}), k_max={cfg_k10.k_max}, rate_limit={cfg_k10.rate_limit_bps} bps, prebuf={cfg_k10.prebuf_ms} ms")

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    rows, store = [], {}

    for cond in N.CONDITIONS:
        for dmode in DISPLAY_MODES:
            is_paced = dmode == "paced"
            for pname, pkey, kmax in PROTO_SPECS:
                cfg = cfg_k6 if pname == "full_k6" else cfg_k10
                for seed in seed_list:
                    tr = traces[seed % len(traces)]
                    if pkey == "tcp":
                        res = S.run_tcp(tr, cond, seed, paced=is_paced, cfg=cfg)
                    else:
                        res = S.run_udp_v2(tr, cond, seed, pkey, cfg=cfg, paced=is_paced)
                    m = res.metrics()
                    row = dict(
                        cond=cond.id,
                        cond_label=cond.label(),
                        protocol=pname,
                        display_mode=dmode,
                        k_max=kmax,
                        seed_set=seed_set_id,
                        seed=seed,
                        trace=f"{tr.model}_{tr.length_class}_{tr.run}",
                    )
                    for k in METRICS:
                        row[k] = m.get(k, 0.0)
                    rows.append(row)
                    if cond.id in (6, 7) and dmode == "paced" and pname in ("tcp", "eloquent", "full_k10"):
                        store[(cond.id, pname, dmode, seed)] = res
        print(f"  condition {cond.id:2d} done ({time.perf_counter()-t0:.1f}s)", flush=True)

    with open(out / "phase3_runs.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    grp = defaultdict(list)
    for r in rows:
        grp[(r["cond"], r["protocol"], r["display_mode"])].append(r)

    summ = []
    for (cid, pname, dmode), rs in grp.items():
        d = dict(
            cond=cid,
            cond_label=rs[0]["cond_label"],
            protocol=pname,
            display_mode=dmode,
            k_max=rs[0]["k_max"],
            seed_set=seed_set_id,
            n=len(rs),
        )
        for k in (
            "stall_ratio", "underrun_ratio", "ttft_s", "ttlt_s", "redundancy",
            "max_stall_s", "stall_count", "wire_bytes_per_token", "jitter_ms",
            "late_share", "qoe", "qoe_paced", "delivered_fraction",
            "redundancy_dropped_by_bucket", "peak_buffer_ms", "mean_k",
        ):
            mu, hw = M.mean_ci95([r[k] for r in rs])
            d[k] = mu
            d[k + "_ci"] = hw
        summ.append(d)

    summ.sort(key=lambda d: (d["cond"], DISPLAY_MODES.index(d["display_mode"]), PROTO_NAMES.index(d["protocol"])))
    with open(out / "phase3_summary.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(summ[0]))
        w.writeheader()
        w.writerows(summ)

    # Ablation table: Eloquent (raw), Redundancy only (full_k10 raw), Pacing only (fixed4 paced), Full k_max=10 (paced), Full k_max=6 (paced)
    abl_defs = [
        ("eloquent_raw", "Eloquent-style", "eloquent", "raw", "No", "No"),
        ("redundancy_only", "Redundancy only", "full_k10", "raw", "Yes (k<=10)", "No"),
        ("pacing_only", "Pacing only (fixed k=4)", "fixed4", "paced", "No (k=4)", "Yes"),
        ("full_k10", "Full (k_max=10, spec)", "full_k10", "paced", "Yes (k<=10)", "Yes"),
        ("full_k6", "Full (k_max=6)", "full_k6", "paced", "Yes (k<=6)", "Yes"),
    ]
    abl_conds = [1, 4, 6, 7, 10, 11]
    abl_csv_rows = []
    abl_plot_rows = []
    for key, label, proto, dmode, adapt, pace in abl_defs:
        ar = dict(mode=label, protocol=proto, display_mode=dmode, adaptive_redundancy=adapt, pacing_buffer=pace, seed_set=seed_set_id, n=a.seeds)
        pr = {"key": key}
        for cid in abl_conds:
            d = next(x for x in summ if x["cond"] == cid and x["protocol"] == proto and x["display_mode"] == dmode)
            ar[f"c{cid}_stall_pct"] = f"{d['stall_ratio']*100:.2f}±{d['stall_ratio_ci']*100:.2f}"
            ar[f"c{cid}_red"] = f"{d['redundancy']:.2f}±{d['redundancy_ci']:.2f}"
            ar[f"c{cid}_ttft_ms"] = f"{d['ttft_s']*1000:.1f}"
            ar[f"c{cid}_ttlt_s"] = f"{d['ttlt_s']:.2f}"
            pr[f"c{cid}_stall_raw"] = (d["stall_ratio"] * 100.0, d["stall_ratio_ci"] * 100.0)
            pr[f"c{cid}_red_raw"] = (d["redundancy"], d["redundancy_ci"])
        abl_csv_rows.append(ar)
        abl_plot_rows.append(pr)

    with open(out / "phase3_ablation.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(abl_csv_rows[0]))
        w.writeheader()
        w.writerows(abl_csv_rows)

    # Print key comparison table for conditions #6, #7, #10
    print("\n=== MAIN CONDITIONS (#6, #7, #10): RAW vs PACED (stall% ± CI | TTFT ms | TTLT s | red) ===")
    for cid in (6, 7, 10):
        print(f"\nCondition #{cid} — {N.condition_by_id(cid).label()}:")
        for dmode in ("raw", "paced"):
            print(f"  [{dmode.upper()}]")
            for p in ("tcp", "eloquent", "fixed2", "fixed4", "fixed8", "dup", "full_k10", "full_k6"):
                d = next(x for x in summ if x["cond"] == cid and x["protocol"] == p and x["display_mode"] == dmode)
                print(
                    f"    {p:10s} stall={d['stall_ratio']*100:5.2f}±{d['stall_ratio_ci']*100:4.2f}%  "
                    f"TTFT={d['ttft_s']*1000:5.1f}ms  TTLT={d['ttlt_s']:4.2f}s  "
                    f"r={d['redundancy']:4.2f}  shed={d['redundancy_dropped_by_bucket']:4.1f}"
                )

    _make_fig_k_over_time(store, a.seeds, seed_label, out / "fig_k_over_time.png", cfg_k10)
    _make_fig_ablation(abl_plot_rows, seed_label, out / "fig_ablation.png")
    _make_fig_comparison(summ, seed_label, out / "fig_phase3_comparison.png")
    print(f"\nWrote CSVs and figures to {out}/ in {time.perf_counter()-t0:.1f}s")


if __name__ == "__main__":
    main()
