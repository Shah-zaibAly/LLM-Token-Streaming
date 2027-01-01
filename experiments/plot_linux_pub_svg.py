"""Generate clean vector SVG publication figures directly from real Linux results_pub/*.csv (stdlib only)."""
from __future__ import annotations

import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PUB = ROOT / "results_pub"


def _load(name: str) -> list[dict[str, str]]:
    with open(PUB / name, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _svg_wrap(w: int, h: int, body: list[str]) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">\n'
        '<style>text{font-family:Inter,DejaVu Sans,Arial,sans-serif;fill:#1c1b18;}</style>\n'
        f'<rect width="{w}" height="{h}" fill="#ffffff"/>\n'
        + "\n".join(body)
        + "\n</svg>\n"
    )


def plot_pareto_a5() -> None:
    w, h = 640, 400
    ml, mr, mt, mb = 70, 30, 45, 58
    pw, ph = w - ml - mr, h - mt - mb
    a5 = [r for r in _load("a5_k_sweep_summary.csv") if int(r["cond"]) == 10 and r["display_mode"] == "paced"]
    t1 = {r["protocol"]: r for r in _load("tier1_matrix_summary.csv") if int(r["cond"]) == 10 and r["display_mode"] == "paced"}
    a3 = {r["protocol"]: r for r in _load("a3_quic_summary.csv") if int(r["cond"]) == 10 and r["display_mode"] == "paced"}

    xmax, ymax = 9.5, 5.5
    sx = lambda x: ml + (min(x, xmax) / xmax) * pw
    sy = lambda y: mt + ph - (min(y, ymax) / ymax) * ph

    b = [
        f'<text x="{w/2}" y="24" text-anchor="middle" font-size="14" font-weight="bold">Real Linux Cond #10 (200 ms RTT, Paced): Fixed-k Pareto Frontier vs Adaptive</text>',
        f'<line x1="{ml}" y1="{mt+ph}" x2="{ml+pw}" y2="{mt+ph}" stroke="#333" stroke-width="1.2"/>',
        f'<line x1="{ml}" y1="{mt}" x2="{ml}" y2="{mt+ph}" stroke="#333" stroke-width="1.2"/>',
    ]
    for gx in range(0, 10):
        x = sx(gx)
        b.append(f'<line x1="{x:.1f}" y1="{mt}" x2="{x:.1f}" y2="{mt+ph}" stroke="#eee"/>')
        b.append(f'<text x="{x:.1f}" y="{mt+ph+18}" text-anchor="middle" font-size="11">{gx}x</text>')
    for gy in (0, 1, 2, 3, 4, 5):
        y = sy(gy)
        b.append(f'<line x1="{ml}" y1="{y:.1f}" x2="{ml+pw}" y2="{y:.1f}" stroke="#eee"/>')
        b.append(f'<text x="{ml-8}" y="{y+4:.1f}" text-anchor="end" font-size="11">{gy}%</text>')

    b.append(f'<text x="{ml+pw/2}" y="{h-12}" text-anchor="middle" font-size="12">Redundancy (extra copies per token)</text>')
    b.append(f'<text x="18" y="{mt+ph/2}" text-anchor="middle" font-size="12" transform="rotate(-90 18 {mt+ph/2})">Mean Stall Ratio (%)</text>')

    pts = [(float(r["redundancy"]), float(r["stall_mean_pct"]), int(r["k"])) for r in sorted(a5, key=lambda r: int(r["k"]))]
    poly = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y, _ in pts)
    b.append(f'<polyline points="{poly}" fill="none" stroke="#666" stroke-width="2" stroke-dasharray="5,3"/>')
    for x, y, k in pts:
        b.append(f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="4" fill="#666"/>')
        b.append(f'<text x="{sx(x)+6:.1f}" y="{sy(y)-5:.1f}" font-size="10" fill="#555">k={k}</text>')

    markers = [
        ("b1_tuned", t1["b1_tuned"], "#b83227", 7, (8, -6)),
        ("b1 (k10)", t1["b1"], "#d9534f", 6, (8, 12)),
        ("dup 2x", t1["dup"], "#2a6f97", 5, (8, -6)),
        ("quic_cubic", a3["quic_cubic"], "#6a4c93", 5, (8, -4)),
        ("tcp_bbr", t1["tcp_bbr"], "#2d6a4f", 5, (8, 4)),
        ("tcp_cubic", t1["tcp_cubic"], "#111111", 5, (8, 4)),
        ("eloquent", t1["eloquent"], "#888888", 5, (-45, -8)),
    ]
    for label, row, col, rad, (dx, dy) in markers:
        x, y = float(row["redundancy"]), float(row["stall_mean_pct"])
        b.append(f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="{rad}" fill="{col}" stroke="#fff" stroke-width="1"/>')
        b.append(f'<text x="{sx(x)+dx:.1f}" y="{sy(y)+dy:.1f}" font-size="11" font-weight="bold" fill="{col}">{label}</text>')

    (PUB / "fig_linux_pareto_a5.svg").write_text(_svg_wrap(w, h, b), encoding="utf-8")


def plot_rtt_c2() -> None:
    w, h = 640, 380
    ml, mr, mt, mb = 68, 30, 42, 54
    pw, ph = w - ml - mr, h - mt - mb
    rows = [r for r in _load("c2_rtt_sweep_linux_summary.csv") if r["display_mode"] == "paced"]
    xmax, ymax = 420.0, 28.0
    sx = lambda x: ml + (x / xmax) * pw
    sy = lambda y: mt + ph - (min(y, ymax) / ymax) * ph

    b = [
        f'<text x="{w/2}" y="24" text-anchor="middle" font-size="14" font-weight="bold">Real Linux RTT Sweep (C2, 5% GE Burst 4, Paced, n=20)</text>',
        f'<line x1="{ml}" y1="{mt+ph}" x2="{ml+pw}" y2="{mt+ph}" stroke="#333" stroke-width="1.2"/>',
        f'<line x1="{ml}" y1="{mt}" x2="{ml}" y2="{mt+ph}" stroke="#333" stroke-width="1.2"/>',
    ]
    for gx in (10, 50, 100, 200, 300, 400):
        x = sx(gx)
        b.append(f'<line x1="{x:.1f}" y1="{mt}" x2="{x:.1f}" y2="{mt+ph}" stroke="#eee"/>')
        b.append(f'<text x="{x:.1f}" y="{mt+ph+18}" text-anchor="middle" font-size="11">{gx}</text>')
    for gy in (0, 5, 10, 15, 20, 25):
        y = sy(gy)
        b.append(f'<line x1="{ml}" y1="{y:.1f}" x2="{ml+pw}" y2="{y:.1f}" stroke="#eee"/>')
        b.append(f'<text x="{ml-8}" y="{y+4:.1f}" text-anchor="end" font-size="11">{gy}%</text>')
    b.append(f'<text x="{ml+pw/2}" y="{h-12}" text-anchor="middle" font-size="12">Base RTT (ms)</text>')
    b.append(f'<text x="18" y="{mt+ph/2}" text-anchor="middle" font-size="12" transform="rotate(-90 18 {mt+ph/2})">Mean Stall Ratio (%)</text>')

    styles = [
        ("tcp_cubic", "#222222", "4,3", "TCP CUBIC"),
        ("tcp_bbr", "#2d6a4f", "6,3", "TCP BBR"),
        ("dup", "#2a6f97", "2,2", "Dup 2x"),
        ("b1_tuned", "#b83227", "", "b1_tuned (ours)"),
    ]
    for idx, (pr, col, dash, name) in enumerate(styles):
        pts = sorted(((int(r["rtt_ms"]), float(r["stall_mean_pct"])) for r in rows if r["protocol"] == pr))
        poly = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in pts)
        da = f' stroke-dasharray="{dash}"' if dash else ""
        b.append(f'<polyline points="{poly}" fill="none" stroke="{col}" stroke-width="2.4"{da}/>')
        for x, y in pts:
            b.append(f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="3.5" fill="{col}"/>')
        ly = mt + 16 + idx * 18
        b.append(f'<line x1="{ml+pw-150}" y1="{ly-4}" x2="{ml+pw-125}" y2="{ly-4}" stroke="{col}" stroke-width="2.4"{da}/>')
        b.append(f'<text x="{ml+pw-120}" y="{ly}" font-size="11" fill="{col}" font-weight="bold">{name}</text>')

    (PUB / "fig_linux_rtt_c2.svg").write_text(_svg_wrap(w, h, b), encoding="utf-8")


def plot_fairness_g1() -> None:
    w, h = 640, 380
    ml, mr, mt, mb = 68, 30, 42, 54
    pw, ph = w - ml - mr, h - mt - mb
    rows = _load("g1_multistream_fairness.csv")
    xmax, ymax = 21.0, 1.05
    sx = lambda x: ml + (x / xmax) * pw
    sy = lambda y: mt + ph - (min(y, ymax) / ymax) * ph

    b = [
        f'<text x="{w/2}" y="24" text-anchor="middle" font-size="14" font-weight="bold">Real Linux Multi-Stream Fairness (G1, 1 Mbps Bottleneck, 60 s)</text>',
        f'<line x1="{ml}" y1="{mt+ph}" x2="{ml+pw}" y2="{mt+ph}" stroke="#333" stroke-width="1.2"/>',
        f'<line x1="{ml}" y1="{mt}" x2="{ml}" y2="{mt+ph}" stroke="#333" stroke-width="1.2"/>',
    ]
    for gx in (0, 1, 5, 10, 15, 20):
        x = sx(gx)
        b.append(f'<line x1="{x:.1f}" y1="{mt}" x2="{x:.1f}" y2="{mt+ph}" stroke="#eee"/>')
        b.append(f'<text x="{x:.1f}" y="{mt+ph+18}" text-anchor="middle" font-size="11">{gx}</text>')
    for gy in (0.0, 0.2, 0.4, 0.6, 0.8, 1.0):
        y = sy(gy)
        b.append(f'<line x1="{ml}" y1="{y:.1f}" x2="{ml+pw}" y2="{y:.1f}" stroke="#eee"/>')
        b.append(f'<text x="{ml-8}" y="{y+4:.1f}" text-anchor="end" font-size="11">{gy:.1f}</text>')
    b.append(f'<text x="{ml+pw/2}" y="{h-12}" text-anchor="middle" font-size="12">Concurrent Token Streams</text>')
    b.append(f'<text x="18" y="{mt+ph/2}" text-anchor="middle" font-size="12" transform="rotate(-90 18 {mt+ph/2})">Competing TCP Throughput (Mbps)</text>')

    series = [
        ("cubic", "b1_tuned", "#b83227", "", "CUBIC vs b1_tuned"),
        ("bbr", "b1_tuned", "#2d6a4f", "", "BBR vs b1_tuned"),
        ("cubic", "eloquent", "#666666", "5,3", "CUBIC vs Eloquent"),
        ("bbr", "eloquent", "#2a6f97", "5,3", "BBR vs Eloquent"),
    ]
    for idx, (cc, up, col, dash, label) in enumerate(series):
        solos = [float(r["tcp_mbps"]) for r in rows if r["bw_mbps"] == "1" and r["tcp_cc"] == cc and r["udp_proto"] == "solo"]
        pts = [(0, sum(solos) / len(solos))]
        for ns in (1, 5, 10, 20):
            m = [float(r["tcp_mbps"]) for r in rows if r["bw_mbps"] == "1" and r["tcp_cc"] == cc and r["udp_proto"] == up and int(r["n_streams"]) == ns]
            if m:
                pts.append((ns, sum(m) / len(m)))
        poly = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in pts)
        da = f' stroke-dasharray="{dash}"' if dash else ""
        b.append(f'<polyline points="{poly}" fill="none" stroke="{col}" stroke-width="2.4"{da}/>')
        for x, y in pts:
            b.append(f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="3.5" fill="{col}"/>')
        ly = mt + 16 + idx * 18
        b.append(f'<line x1="{ml+pw-165}" y1="{ly-4}" x2="{ml+pw-140}" y2="{ly-4}" stroke="{col}" stroke-width="2.4"{da}/>')
        b.append(f'<text x="{ml+pw-135}" y="{ly}" font-size="11" fill="{col}" font-weight="bold">{label}</text>')

    (PUB / "fig_linux_fairness_g1.svg").write_text(_svg_wrap(w, h, b), encoding="utf-8")


def plot_outage_c7() -> None:
    if not (PUB / "c7_outage_linux_summary.csv").exists():
        return
    w, h = 640, 380
    ml, mr, mt, mb = 68, 30, 42, 54
    pw, ph = w - ml - mr, h - mt - mb
    rows = [r for r in _load("c7_outage_linux_summary.csv") if r["display_mode"] == "paced"]
    xmax, ymax = 5.2, 70.0
    sx = lambda x: ml + (x / xmax) * pw
    sy = lambda y: mt + ph - (min(y, ymax) / ymax) * ph

    b = [
        f'<text x="{w/2}" y="24" text-anchor="middle" font-size="14" font-weight="bold">Real Linux Mid-Stream Blackhole Outages (C7, 0.2-5.0 s, Paced, n=10)</text>',
        f'<line x1="{ml}" y1="{mt+ph}" x2="{ml+pw}" y2="{mt+ph}" stroke="#333" stroke-width="1.2"/>',
        f'<line x1="{ml}" y1="{mt}" x2="{ml}" y2="{mt+ph}" stroke="#333" stroke-width="1.2"/>',
    ]
    for gx in (0.2, 1.0, 2.0, 3.0, 4.0, 5.0):
        x = sx(gx)
        b.append(f'<line x1="{x:.1f}" y1="{mt}" x2="{x:.1f}" y2="{mt+ph}" stroke="#eee"/>')
        b.append(f'<text x="{x:.1f}" y="{mt+ph+18}" text-anchor="middle" font-size="11">{gx:g}s</text>')
    for gy in (0, 15, 30, 45, 60):
        y = sy(gy)
        b.append(f'<line x1="{ml}" y1="{y:.1f}" x2="{ml+pw}" y2="{y:.1f}" stroke="#eee"/>')
        b.append(f'<text x="{ml-8}" y="{y+4:.1f}" text-anchor="end" font-size="11">{gy}%</text>')
    b.append(f'<text x="{ml+pw/2}" y="{h-12}" text-anchor="middle" font-size="12">Outage Duration (seconds)</text>')
    b.append(f'<text x="18" y="{mt+ph/2}" text-anchor="middle" font-size="12" transform="rotate(-90 18 {mt+ph/2})">Mean Stall Ratio (%)</text>')

    styles = [
        ("tcp_cubic", "#222222", "4,3", "TCP CUBIC"),
        ("tcp_bbr", "#2d6a4f", "6,3", "TCP BBR"),
        ("dup", "#2a6f97", "2,2", "Dup 2x"),
        ("b1_tuned", "#b83227", "", "b1_tuned (ours)"),
    ]
    for idx, (pr, col, dash, name) in enumerate(styles):
        pts = sorted(((int(r["outage_ms"]) / 1000.0, float(r["stall_mean_pct"])) for r in rows if r["protocol"] == pr))
        poly = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in pts)
        da = f' stroke-dasharray="{dash}"' if dash else ""
        b.append(f'<polyline points="{poly}" fill="none" stroke="{col}" stroke-width="2.4"{da}/>')
        for x, y in pts:
            b.append(f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="3.5" fill="{col}"/>')
        ly = mt + 16 + idx * 18
        b.append(f'<line x1="{ml+20}" y1="{ly-4}" x2="{ml+45}" y2="{ly-4}" stroke="{col}" stroke-width="2.4"{da}/>')
        b.append(f'<text x="{ml+50}" y="{ly}" font-size="11" fill="{col}" font-weight="bold">{name}</text>')

    (PUB / "fig_linux_outage_c7.svg").write_text(_svg_wrap(w, h, b), encoding="utf-8")


def plot_mahimahi_c5() -> None:
    if not (PUB / "c5_mahimahi_linux_summary.csv").exists():
        return
    w, h = 680, 390
    ml, mr, mt, mb = 68, 28, 44, 64
    pw, ph = w - ml - mr, h - mt - mb
    rows = [r for r in _load("c5_mahimahi_linux_summary.csv") if r["display_mode"] == "paced"]
    traces = [("att_lte_driving", "AT&T LTE"), ("tmobile_lte_driving", "T-Mobile LTE"), ("verizon_lte_short", "Verizon LTE")]
    protos = [
        ("tcp_cubic", "#222222", "CUBIC"),
        ("tcp_bbr", "#2d6a4f", "BBR"),
        ("dup", "#2a6f97", "Dup 2x"),
        ("eloquent", "#888888", "Eloquent"),
        ("b1_tuned", "#b83227", "b1_tuned"),
        ("b1_tfrc", "#d97706", "b1_tfrc"),
    ]
    by_k = {(r["cond_name"], r["protocol"]): float(r["stall_mean_pct"]) for r in rows}
    ymax = max(10.0, max(by_k.values(), default=10.0) * 1.18)
    sy = lambda y: mt + ph - (min(y, ymax) / ymax) * ph

    b = [
        f'<text x="{w/2}" y="24" text-anchor="middle" font-size="14" font-weight="bold">Real Linux Mahimahi Cellular LTE Trace Replay (C5, Paced, n=15)</text>',
        f'<line x1="{ml}" y1="{mt+ph}" x2="{ml+pw}" y2="{mt+ph}" stroke="#333" stroke-width="1.2"/>',
        f'<line x1="{ml}" y1="{mt}" x2="{ml}" y2="{mt+ph}" stroke="#333" stroke-width="1.2"/>',
    ]
    step = max(2, int(round(ymax / 5.0)))
    for gy in range(0, int(ymax) + 1, step):
        y = sy(gy)
        b.append(f'<line x1="{ml}" y1="{y:.1f}" x2="{ml+pw}" y2="{y:.1f}" stroke="#eee"/>')
        b.append(f'<text x="{ml-8}" y="{y+4:.1f}" text-anchor="end" font-size="11">{gy}%</text>')
    b.append(f'<text x="18" y="{mt+ph/2}" text-anchor="middle" font-size="12" transform="rotate(-90 18 {mt+ph/2})">Mean Stall Ratio (%)</text>')

    gw = pw / len(traces)
    bw = (gw - 32) / len(protos)
    for ti, (tkey, tlabel) in enumerate(traces):
        gx0 = ml + ti * gw + 16
        b.append(f'<text x="{gx0 + (gw-32)/2:.1f}" y="{mt+ph+20}" text-anchor="middle" font-size="12" font-weight="bold">{tlabel}</text>')
        for pi, (pkey, col, plabel) in enumerate(protos):
            val = by_k.get((tkey, pkey), 0.0)
            x = gx0 + pi * bw
            y = sy(val)
            bh = max(1.0, (mt + ph) - y)
            b.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw-3:.1f}" height="{bh:.1f}" fill="{col}" rx="2"/>')
            b.append(f'<text x="{x+(bw-3)/2:.1f}" y="{y-4:.1f}" text-anchor="middle" font-size="9" fill="{col}">{val:.1f}%</text>')

    for pi, (_, col, plabel) in enumerate(protos):
        lx = ml + pi * 96
        ly = h - 14
        b.append(f'<rect x="{lx}" y="{ly-9}" width="10" height="10" fill="{col}" rx="1"/>')
        b.append(f'<text x="{lx+14}" y="{ly}" font-size="10.5">{plabel}</text>')

    (PUB / "fig_linux_c5_mahimahi.svg").write_text(_svg_wrap(w, h, b), encoding="utf-8")


def main() -> int:
    plot_pareto_a5()
    plot_rtt_c2()
    plot_fairness_g1()
    plot_outage_c7()
    plot_mahimahi_c5()
    print("Generated SVG figures in", PUB)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
