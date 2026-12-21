"""Evaluate all protocols and Phase 3 ablations on held-out seeds 0..N-1.

    python experiments/eval_phase3.py --seeds 30

Uses configs/tuned_controller.json (if present, else default ControllerConfig).
Every UDP protocol runs through the shared Sender + Receiver + packet.py codec
(run_udp_v2), while TCP uses the virtual-time TCP+SACK model (run_tcp).

Outputs (in results/):
    phase3_runs.csv             one row per run
    phase3_summary.csv          mean and 95% CI per condition x protocol
    phase3_ablation.csv         4-row ablation table across key conditions
    fig_k_over_time.png         loss bursts, buffer level, k, and delay vs ideal
    fig_phase3_comparison.png   bar charts with 95% CI (stall ratio & redundancy)
"""
from __future__ import annotations

import argparse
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

PROTOCOLS = [
    ("tcp", "tcp"),
    ("eloquent", "v2_eloquent"),
    ("fixed2", "v2_fixed2"),
    ("fixed4", "v2_fixed4"),
    ("fixed8", "v2_fixed8"),
    ("dup", "dup"),
    ("adaptive_only", "adaptive_only"),
    ("pacing_only", "pacing_only"),
    ("full", "full"),
]
PROTO_NAMES = [name for name, _ in PROTOCOLS]

LABELS = {
    "tcp": "TCP + SSE (model)",
    "eloquent": "Eloquent-style",
    "fixed2": "Fixed k=2",
    "fixed4": "Fixed k=4",
    "fixed8": "Fixed k=8",
    "dup": "Packet dup (2x)",
    "adaptive_only": "Adaptive only",
    "pacing_only": "Pacing only (k=4)",
    "full": "Full (ours)",
}

METRICS = [
    "stall_ratio",
    "underrun_ratio",
    "stall_count",
    "max_stall_s",
    "qoe",
    "qoe_paced",
    "late_share",
    "ttft_s",
    "jitter_ms",
    "redundancy",
    "wire_bytes_per_token",
    "delivered_fraction",
]

COL = {
    "tcp": "#257de0",
    "eloquent": "#f47230",
    "fixed4": "#7f8c8d",
    "adaptive_only": "#8e44ad",
    "pacing_only": "#16a085",
    "full": "#00b894",
}
INK, QUIET, GRID = "#191919", "#666666", "#e3e3e3"


def style(ax):
    ax.grid(True, axis="y", color=GRID, lw=0.8)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color("#bdbdbd")
    ax.tick_params(colors=QUIET, labelsize=8.5)


def make_fig_k_over_time(store, seeds: int, out_path: Path) -> None:
    """Plot loss bursts, receiver buffer level, controller k, and delay vs ideal."""
    # Prefer a Condition 7 or 6 run where TCP stalls noticeably and full saw bursts
    pick_cid, pick_seed = 6, 0
    best_score = -1.0
    for cid in (7, 6):
        for s in range(seeds):
            res_f = store[(cid, "full", s)]
            res_t = store[(cid, "tcp", s)]
            lost_cnt = sum(1 for _, _, was_lost in res_f.traces["lost_events"] if was_lost)
            max_k = max((e.chosen_k for e in res_f.traces["k_log"]), default=0)
            score = (100 if max_k >= 4 else 0) + res_t.metrics()["stall_count"] * 10 + lost_cnt
            if score > best_score:
                best_score = score
                pick_cid, pick_seed = cid, s

    rf = store[(pick_cid, "full", pick_seed)]
    rt = store[(pick_cid, "tcp", pick_seed)]
    re = store[(pick_cid, "eloquent", pick_seed)]
    cond = N.condition_by_id(pick_cid)

    k_log = rf.traces["k_log"]
    ts = [e.t for e in k_log]
    ks = [e.chosen_k for e in k_log]
    actual_r = [e.actual_redundant for e in k_log]
    buf_ts = [t for t, _ in rf.traces["buffer_trace"]]
    buf_ms = [b for _, b in rf.traces["buffer_trace"]]
    lost_ts = [t for t, _, was_lost in rf.traces["lost_events"] if was_lost]

    fig, axes = plt.subplots(3, 1, figsize=(9.6, 6.8), dpi=170, sharex=True)

    # Panel 1: controller k (and actual redundant tokens sent) + loss bursts
    ax = axes[0]
    style(ax)
    for lt in lost_ts:
        ax.axvline(lt, color="#e74c3c", alpha=0.22, lw=1.1, zorder=1)
    ax.step(ts, ks, where="post", color="#00b894", lw=1.8, label="Chosen k (controller)", zorder=3)
    ax.plot(ts, actual_r, color="#257de0", lw=1.0, alpha=0.65, label="Actual older tokens sent", zorder=2)
    ax.set_ylabel("Tokens repeated (k)", color=INK, fontsize=9)
    ax.set_ylim(-0.4, 10.2)
    ax.set_title(
        f"Controller reaction to bursty loss ({cond.label()}, seed {pick_seed})",
        loc="left",
        fontsize=11,
        fontweight="bold",
        color=INK,
    )
    ax.legend(frameon=False, fontsize=8, loc="upper right", labelcolor=INK)

    # Panel 2: receiver playout buffer level (ms)
    ax = axes[1]
    style(ax)
    for lt in lost_ts:
        ax.axvline(lt, color="#e74c3c", alpha=0.22, lw=1.1, zorder=1)
    if buf_ts:
        ax.step(buf_ts, buf_ms, where="post", color="#f39c12", lw=1.6, label="Playout buffer (ms)", zorder=3)
    ax.axhline(150, color="#c0392b", lw=0.9, ls="--", label="Low threshold (double k)")
    ax.axhline(400, color="#2980b9", lw=0.9, ls="--", label="High threshold (halve k)")
    ax.set_ylabel("Buffer level (ms)", color=INK, fontsize=9)
    ax.legend(frameon=False, fontsize=8, loc="upper right", labelcolor=INK)

    # Panel 3: extra display delay vs ideal timeline
    ax = axes[2]
    style(ax)
    for proto, res, col in (("tcp", rt, COL["tcp"]), ("eloquent", re, COL["eloquent"]), ("full", rf, COL["full"])):
        extra_ms = [(d - i) * 1000.0 for d, i in zip(res.log.display_t, res.ideal_t)]
        ax.plot(res.log.gen_t, extra_ms, color=col, lw=1.4, label=LABELS[proto], zorder=3)
    ax.axhline(200, color="#9c9c9c", lw=0.9, ls=(0, (4, 3)))
    ax.set_ylabel("Extra delay vs ideal (ms)", color=INK, fontsize=9)
    ax.set_xlabel("Session time (s)", color=INK, fontsize=9)
    ax.legend(frameon=False, fontsize=8, loc="upper right", labelcolor=INK)

    fig.text(
        0.01,
        0.005,
        "Red vertical bars mark dropped forward DATA packets (loss bursts). Paced display rate = 0.8x trace rate.",
        fontsize=8,
        color=QUIET,
    )
    fig.tight_layout(rect=(0, 0.025, 1, 1))
    fig.savefig(out_path)
    plt.close(fig)


def make_fig_comparison(summ, out_path: Path, seeds: int, src_label: str) -> None:
    show = [1, 4, 6, 7, 10, 11]
    xl = {
        1: "Clean\nRTT 50",
        4: "Bern 5%\nRTT 50",
        6: "GE 5% b=4\nRTT 50",
        7: "GE 5% b=8\nRTT 50",
        10: "GE 5% b=4\nRTT 200",
        11: "GE 5% b=4\n1 Mbps",
    }
    compare = ["tcp", "eloquent", "fixed4", "adaptive_only", "pacing_only", "full"]
    n_p = len(compare)
    width = 0.13

    fig, axes = plt.subplots(1, 2, figsize=(13.0, 4.6), dpi=170)
    for ax, key, title, unit in (
        (axes[0], "stall_ratio", "Stall ratio (lower is better)", 100.0),
        (axes[1], "redundancy", "Extra token copies per token (cost)", 1.0),
    ):
        style(ax)
        for j, proto in enumerate(compare):
            xs, ys, es = [], [], []
            for i, cid in enumerate(show):
                d = next(x for x in summ if x["cond"] == cid and x["protocol"] == proto)
                offset = (j - (n_p - 1) / 2.0) * (width + 0.01)
                xs.append(i + offset)
                ys.append(d[key] * unit)
                es.append(d[key + "_ci"] * unit)
            ax.bar(
                xs,
                ys,
                width,
                yerr=es,
                color=COL[proto],
                label=LABELS[proto],
                error_kw=dict(ecolor="#444444", lw=0.8, capsize=1.5),
                zorder=3,
            )
        ax.set_xticks(range(len(show)))
        ax.set_xticklabels([xl[c] for c in show], fontsize=8)
        ax.set_title(title, loc="left", fontsize=11, fontweight="bold", color=INK)
        ax.set_ylabel("% of session time" if key == "stall_ratio" else "copies per token", color=INK, fontsize=9)

    axes[0].legend(frameon=False, fontsize=7.8, loc="upper left", ncol=2, labelcolor=INK)
    fig.text(
        0.01,
        0.005,
        f"Simulator (v2 shared state machines), {seeds} held-out seeds (0..{seeds-1}), 95% CI error bars; traces: {src_label}.",
        fontsize=8,
        color=QUIET,
    )
    fig.tight_layout(rect=(0, 0.03, 1, 1))
    fig.savefig(out_path)
    plt.close(fig)


def _pil_font(size: int):
    for name in ("arial.ttf", "DejaVuSans.ttf", "C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/segoeui.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default()


def _hex(h: str):
    h = h.lstrip("#")
    return tuple(int(h[i : i + 2], 16) for i in (0, 2, 4))


def _make_fig_k_over_time_pil(store, seeds: int, out_path: Path) -> None:
    pick_cid, pick_seed = 6, 0
    best_score = -1.0
    for cid in (7, 6):
        for s in range(seeds):
            res_f = store[(cid, "full", s)]
            res_t = store[(cid, "tcp", s)]
            lost_cnt = sum(1 for _, _, was_lost in res_f.traces["lost_events"] if was_lost)
            max_k = max((e.chosen_k for e in res_f.traces["k_log"]), default=0)
            score = (100 if max_k >= 4 else 0) + res_t.metrics()["stall_count"] * 10 + lost_cnt
            if score > best_score:
                best_score = score
                pick_cid, pick_seed = cid, s

    rf = store[(pick_cid, "full", pick_seed)]
    rt = store[(pick_cid, "tcp", pick_seed)]
    re = store[(pick_cid, "eloquent", pick_seed)]
    cond = N.condition_by_id(pick_cid)

    W, H = 1400, 960
    img = Image.new("RGB", (W, H), (255, 255, 255))
    dr = ImageDraw.Draw(img)
    f_title = _pil_font(22)
    f_lbl = _pil_font(15)
    f_sm = _pil_font(13)

    k_log = rf.traces["k_log"]
    ts = [e.t for e in k_log]
    ks = [e.chosen_k for e in k_log]
    actual_r = [e.actual_redundant for e in k_log]
    buf_ts = [t for t, _ in rf.traces["buffer_trace"]]
    buf_ms = [b for _, b in rf.traces["buffer_trace"]]
    lost_ts = [t for t, _, was_lost in rf.traces["lost_events"] if was_lost]

    t_max = max(ts[-1] if ts else 1.0, max(rt.log.gen_t[-1], 1.0))
    ml, mr = 85, 35
    pw = W - ml - mr
    panels = [(68, 300), (355, 585), (640, 880)]

    def draw_box(y0, y1, ymax, yticks, ylabel):
        dr.rectangle([ml, y0, ml + pw, y1], outline=(190, 190, 190), width=1)
        for yt in yticks:
            yy = y1 - (yt / ymax) * (y1 - y0) if ymax > 0 else y1
            dr.line([(ml, yy), (ml + pw, yy)], fill=(230, 230, 230), width=1)
            dr.text((ml - 10, yy - 7), f"{yt:g}", fill=(90, 90, 90), font=f_sm, anchor="ra")
        dr.text((16, (y0 + y1) // 2), ylabel, fill=(25, 25, 25), font=f_lbl, anchor="lm")

    def x_of(t):
        return ml + (t / t_max) * pw

    def y_of(v, y0, y1, ymax):
        v = max(0.0, min(ymax, v))
        return y1 - (v / ymax) * (y1 - y0)

    # Title
    dr.text((ml, 24), f"Controller reaction to bursty loss ({cond.label()}, seed {pick_seed})", fill=(25, 25, 25), font=f_title)

    # Panel 1: k over time + lost packet vertical bars
    y0, y1 = panels[0]
    draw_box(y0, y1, 10.0, [0, 2, 4, 6, 8, 10], "k / red")
    for lt in lost_ts:
        xx = x_of(lt)
        dr.line([(xx, y0), (xx, y1)], fill=(245, 190, 190), width=2)
    pts_a = [(x_of(t), y_of(r, y0, y1, 10.0)) for t, r in zip(ts, actual_r)]
    if len(pts_a) > 1:
        dr.line(pts_a, fill=_hex("#257de0"), width=2)
    pts_k = []
    for i in range(len(ts)):
        xx = x_of(ts[i])
        yy = y_of(ks[i], y0, y1, 10.0)
        if i > 0:
            pts_k.append((xx, pts_k[-1][1]))
        pts_k.append((xx, yy))
    if len(pts_k) > 1:
        dr.line(pts_k, fill=_hex("#00b894"), width=3)
    dr.text((ml + pw - 10, y0 + 10), "green=chosen k   blue=actual older tokens   pink=dropped DATA", fill=(60, 60, 60), font=f_sm, anchor="ra")

    # Panel 2: buffer level (ms)
    y0, y1 = panels[1]
    bmax = max(500.0, max(buf_ms, default=0.0) * 1.1)
    bmax = float(int((bmax + 99) // 100) * 100)
    yticks = [0, 100, 150, 300, 400, bmax] if bmax >= 500 else [0, 150, 300, 400]
    draw_box(y0, y1, bmax, sorted(set(yticks)), "Buf ms")
    for lt in lost_ts:
        xx = x_of(lt)
        dr.line([(xx, y0), (xx, y1)], fill=(245, 190, 190), width=2)
    for thr, col in ((150.0, (192, 57, 43)), (400.0, (41, 128, 185))):
        if thr <= bmax:
            yy = y_of(thr, y0, y1, bmax)
            dr.line([(ml, yy), (ml + pw, yy)], fill=col, width=1)
    pts_b = []
    for i in range(len(buf_ts)):
        xx = x_of(buf_ts[i])
        yy = y_of(buf_ms[i], y0, y1, bmax)
        if i > 0:
            pts_b.append((xx, pts_b[-1][1]))
        pts_b.append((xx, yy))
    if len(pts_b) > 1:
        dr.line(pts_b, fill=_hex("#f39c12"), width=3)
    dr.text((ml + pw - 10, y0 + 10), "orange=buffer ms   red=150 ms   blue=400 ms", fill=(60, 60, 60), font=f_sm, anchor="ra")

    # Panel 3: extra display delay vs ideal
    y0, y1 = panels[2]
    all_ext = []
    series = []
    for proto, res, col in (("tcp", rt, COL["tcp"]), ("eloquent", re, COL["eloquent"]), ("full", rf, COL["full"])):
        ext = [(d - i) * 1000.0 for d, i in zip(res.log.display_t, res.ideal_t)]
        all_ext.extend(ext)
        series.append((proto, res.log.gen_t, ext, col))
    dmax = max(250.0, max(all_ext, default=250.0) * 1.1)
    dmax = float(int((dmax + 49) // 50) * 50)
    yticks = [dmax * k / 4.0 for k in range(5)]
    if 200.0 < dmax and all(abs(200.0 - y) > dmax * 0.08 for y in yticks):
        yticks.append(200.0)
    draw_box(y0, y1, dmax, sorted(yticks), "Delay ms")
    yy200 = y_of(200.0, y0, y1, dmax)
    dr.line([(ml, yy200), (ml + pw, yy200)], fill=(150, 150, 150), width=1)
    for proto, gx, ext, col in series:
        pts = [(x_of(t), y_of(v, y0, y1, dmax)) for t, v in zip(gx, ext)]
        if len(pts) > 1:
            dr.line(pts, fill=_hex(col), width=2)
    for k in range(0, 6):
        tv = t_max * k / 5.0
        dr.text((x_of(tv), y1 + 12), f"{tv:.1f}s", fill=(90, 90, 90), font=f_sm, anchor="ma")
    dr.text((ml + pw // 2, y1 + 35), "Session time (s)", fill=(25, 25, 25), font=f_lbl, anchor="ma")
    dr.text((ml + pw - 10, y0 + 10), "blue=TCP   orange=Eloquent   green=Full (ours)", fill=(60, 60, 60), font=f_sm, anchor="ra")

    dr.text((ml, H - 28), "Rendered with Pillow fallback (install matplotlib for vector/publication plots). Paced display rate = 0.8x trace rate.", fill=(100, 100, 100), font=f_sm)
    img.save(out_path)


def _make_fig_comparison_pil(summ, out_path: Path, seeds: int, src_label: str) -> None:
    show = [1, 4, 6, 7, 10, 11]
    xl = {1: "Clean", 4: "Bern5", 6: "GE5 b4", 7: "GE5 b8", 10: "RTT200", 11: "1Mbps"}
    compare = ["tcp", "eloquent", "fixed4", "adaptive_only", "pacing_only", "full"]

    W, H = 1480, 580
    img = Image.new("RGB", (W, H), (255, 255, 255))
    dr = ImageDraw.Draw(img)
    f_title = _pil_font(20)
    f_lbl = _pil_font(14)
    f_sm = _pil_font(13)

    def draw_panel(x0, x1, key, title, unit):
        y0, y1 = 78, 460
        vals = [next(x for x in summ if x["cond"] == cid and x["protocol"] == p) for cid in show for p in compare]
        ymax = max((v[key] + v[key + "_ci"]) * unit for v in vals) * 1.15
        ymax = max(ymax, 1.0)
        dr.text((x0, 32), title, fill=(25, 25, 25), font=f_title)
        dr.rectangle([x0, y0, x1, y1], outline=(190, 190, 190), width=1)
        for k in range(5):
            yv = ymax * k / 4.0
            yy = y1 - (yv / ymax) * (y1 - y0)
            dr.line([(x0, yy), (x1, yy)], fill=(230, 230, 230), width=1)
            dr.text((x0 - 8, yy - 7), f"{yv:.1f}", fill=(90, 90, 90), font=f_sm, anchor="ra")
        gw = (x1 - x0) / len(show)
        bw = (gw * 0.8) / len(compare)
        for i, cid in enumerate(show):
            gx = x0 + i * gw + gw * 0.1
            for j, proto in enumerate(compare):
                d = next(x for x in summ if x["cond"] == cid and x["protocol"] == proto)
                val = d[key] * unit
                ci = d[key + "_ci"] * unit
                bx0 = gx + j * bw + 1
                bx1 = bx0 + bw - 2
                by1 = y1
                by0 = y1 - (val / ymax) * (y1 - y0)
                dr.rectangle([bx0, by0, bx1, by1], fill=_hex(COL[proto]))
                # error bar
                mid = (bx0 + bx1) / 2.0
                ey0 = max(y0, y1 - ((val + ci) / ymax) * (y1 - y0))
                ey1 = min(y1, y1 - ((max(0.0, val - ci)) / ymax) * (y1 - y0))
                dr.line([(mid, ey0), (mid, ey1)], fill=(40, 40, 40), width=1)
                dr.line([(mid - 3, ey0), (mid + 3, ey0)], fill=(40, 40, 40), width=1)
                dr.line([(mid - 3, ey1), (mid + 3, ey1)], fill=(40, 40, 40), width=1)
            dr.text((x0 + (i + 0.5) * gw, y1 + 14), xl[cid], fill=(40, 40, 40), font=f_sm, anchor="ma")

    draw_panel(80, 710, "stall_ratio", "Stall ratio % (lower is better)", 100.0)
    draw_panel(800, 1440, "redundancy", "Extra token copies / token (cost)", 1.0)

    # Legend
    lx = 80
    for proto in compare:
        dr.rectangle([lx, 505, lx + 18, 520], fill=_hex(COL[proto]))
        dr.text((lx + 24, 504), LABELS[proto], fill=(35, 35, 35), font=f_lbl)
        lx += 195

    dr.text((80, 545), f"Simulator (v2 shared state machines), {seeds} held-out seeds (0..{seeds-1}), 95% CI error bars; traces: {src_label}.", fill=(100, 100, 100), font=f_sm)
    img.save(out_path)


def main() -> None:
    t0 = time.perf_counter()
    ap = argparse.ArgumentParser()
    ap.add_argument("--traces", default=None)
    ap.add_argument("--config", default=str(ROOT / "configs" / "tuned_controller.json"))
    ap.add_argument("--seeds", type=int, default=30)
    ap.add_argument("--out", default=str(ROOT / "results"))
    a = ap.parse_args()

    tdir = Path(a.traces) if a.traces else (ROOT / "traces" if any((ROOT / "traces").glob("*.json")) else ROOT / "traces_synthetic")
    traces = [t for t in T.load_dir(tdir) if t.length_class == "medium"]
    if not traces:
        raise SystemExit(f"no medium traces in {tdir}")
    src_label = ", ".join(sorted({t.source for t in traces}))

    cfg_path = Path(a.config)
    if cfg_path.exists():
        cfg = C.ControllerConfig.from_json(cfg_path)
        print(f"Loaded config: {cfg_path}")
    else:
        cfg = C.ControllerConfig()
        print(f"Config {cfg_path} not found; using default ControllerConfig")
    print(f"Config values: lf={cfg.loss_floor}, bm={cfg.burst_mult}, buf=({cfg.buf_low_ms},{cfg.buf_high_ms}), k_max={cfg.k_max}")
    print(f"Traces: {tdir} ({len(traces)} medium, source={src_label}), seeds: 0..{a.seeds-1}")

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    rows, store = [], {}
    for cond in N.CONDITIONS:
        for proto_name, proto_key in PROTOCOLS:
            f = S.make_protocol(proto_key, cfg=cfg)
            for seed in range(a.seeds):
                tr = traces[seed % len(traces)]
                res = f(tr, cond, seed)
                m = res.metrics()
                row = dict(
                    cond=cond.id,
                    cond_label=cond.label(),
                    protocol=proto_name,
                    seed=seed,
                    trace=f"{tr.model}_{tr.length_class}_{tr.run}",
                )
                for k in METRICS:
                    row[k] = m.get(k, 0.0)
                rows.append(row)
                if cond.id in (6, 7) and proto_name in ("tcp", "eloquent", "full"):
                    store[(cond.id, proto_name, seed)] = res
        print(f"  condition {cond.id:2d} done ({time.perf_counter()-t0:.1f}s)", flush=True)

    with open(out / "phase3_runs.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    grp = defaultdict(list)
    for r in rows:
        grp[(r["cond"], r["protocol"])].append(r)

    summ = []
    for (cid, proto), rs in grp.items():
        d = dict(cond=cid, cond_label=rs[0]["cond_label"], protocol=proto, n=len(rs))
        for k in ("stall_ratio", "underrun_ratio", "qoe", "qoe_paced", "redundancy", "max_stall_s", "stall_count", "wire_bytes_per_token", "ttft_s", "jitter_ms", "late_share", "delivered_fraction"):
            mu, hw = M.mean_ci95([r[k] for r in rs])
            d[k] = mu
            d[k + "_ci"] = hw
        summ.append(d)
    summ.sort(key=lambda d: (d["cond"], PROTO_NAMES.index(d["protocol"])))
    with open(out / "phase3_summary.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(summ[0]))
        w.writeheader()
        w.writerows(summ)

    # ---- Ablation table (4 modes across key conditions)
    abl_modes = ["eloquent", "adaptive_only", "pacing_only", "full"]
    abl_conds = [1, 4, 6, 7, 10, 11]
    abl_rows = []
    for proto in abl_modes:
        ar = dict(
            mode=proto,
            adaptive_redundancy="Yes" if proto in ("adaptive_only", "full") else "No",
            pacing_buffer="Yes" if proto in ("pacing_only", "full") else "No",
        )
        for cid in abl_conds:
            d = next(x for x in summ if x["cond"] == cid and x["protocol"] == proto)
            ar[f"c{cid}_stall_pct"] = f"{d['stall_ratio']*100:.2f}±{d['stall_ratio_ci']*100:.2f}"
            ar[f"c{cid}_red"] = f"{d['redundancy']:.2f}±{d['redundancy_ci']:.2f}"
            ar[f"c{cid}_ttft_ms"] = f"{d['ttft_s']*1000:.1f}"
        abl_rows.append(ar)
    with open(out / "phase3_ablation.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(abl_rows[0]))
        w.writeheader()
        w.writerows(abl_rows)

    # ---- Print summary table for key protocols
    show_protos = ["tcp", "eloquent", "fixed4", "dup", "adaptive_only", "pacing_only", "full"]
    print("\nMean stall ratio % (+/- 95% CI) | redundancy (extra token copies/token)")
    print(f"{'condition':34s}" + "".join(f"{LABELS[p][:16]:>21s}" for p in show_protos))
    for cond in N.CONDITIONS:
        line = f"{cond.label():34s}"
        for p in show_protos:
            d = next(x for x in summ if x["cond"] == cond.id and x["protocol"] == p)
            line += f"{d['stall_ratio']*100:6.2f}±{d['stall_ratio_ci']*100:4.2f} r{d['redundancy']:4.2f}  "
        print(line)

    # ---- Print ablation table
    print("\nAblation table (stall% | red):")
    print(f"{'mode':16s} {'adapt':6s} {'pace':5s}" + "".join(f"{'c'+str(c):>18s}" for c in abl_conds))
    for ar in abl_rows:
        line = f"{ar['mode']:16s} {ar['adaptive_redundancy']:6s} {ar['pacing_buffer']:5s}"
        for cid in abl_conds:
            s_val = ar[f"c{cid}_stall_pct"].split("±")[0]
            r_val = ar[f"c{cid}_red"].split("±")[0]
            line += f"{s_val:>7s}% | r{r_val:<5s}  "
        print(line)

    # ---- Plots
    if HAS_MPL:
        make_fig_k_over_time(store, a.seeds, out / "fig_k_over_time.png")
        make_fig_comparison(summ, out / "fig_phase3_comparison.png", a.seeds, src_label)
    else:
        _make_fig_k_over_time_pil(store, a.seeds, out / "fig_k_over_time.png")
        _make_fig_comparison_pil(summ, out / "fig_phase3_comparison.png", a.seeds, src_label)
    print(
        f"\nWrote {out}/phase3_runs.csv, phase3_summary.csv, phase3_ablation.csv, "
        f"fig_k_over_time.png, fig_phase3_comparison.png in {time.perf_counter()-t0:.1f}s"
    )


if __name__ == "__main__":
    main()
