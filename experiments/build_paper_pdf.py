"""Build a clean, camera-ready two-column IEEE-style PDF (`report/paper_draft.pdf`)
from our verified real-Linux (`results_pub/`) and simulator (`results_sim/`) datasets,
embedding all vector SVG figures directly, rendered via headless Firefox.
"""
from __future__ import annotations

import base64
import csv
import html
import json
import subprocess
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parent.parent
PUB = ROOT / "results_pub"
SIM = ROOT / "results_sim"
REP = ROOT / "report"


def _load(path: Path) -> List[Dict[str, str]]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _svg_inline(name: str) -> str:
    p = PUB / name
    if not p.exists():
        return ""
    txt = p.read_text(encoding="utf-8")
    # Make responsive inside two-column / full-width figure boxes
    return txt.replace("<svg ", '<svg style="width:100%;height:auto;display:block;" ', 1)


def _png_data_uri(path: Path) -> str:
    if not path.exists():
        return ""
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def _build_html() -> str:
    t1 = _load(PUB / "tier1_matrix_summary.csv")
    a3 = _load(PUB / "a3_quic_summary.csv")
    a5 = _load(PUB / "a5_k_sweep_summary.csv")
    a6 = _load(PUB / "a6_tuned_tcp_summary.csv")
    b2 = _load(PUB / "b2_ablation_linux_summary.csv")
    c5 = _load(PUB / "c5_mahimahi_linux_summary.csv")
    c6_rg = _load(PUB / "c6_reorder_guard_verify_summary.csv")
    g1 = _load(PUB / "g1_multistream_fairness.csv")
    g2 = _load(PUB / "g2_tfrc_fairness_linux.csv")
    g2s = _load(PUB / "g2_tfrc_split_verify_linux.csv")
    h1 = _load(PUB / "h1_server_scalability_linux.csv")
    h3 = _load(PUB / "h3_encryption_overhead_linux.csv")
    eduroam = json.loads((PUB / "f1_eduroam_wifi_probe.json").read_text(encoding="utf-8")) if (PUB / "f1_eduroam_wifi_probe.json").exists() else {}

    merged = {}
    for src in (t1, a3):
        for r in src:
            merged[(int(r["cond"]), r["display_mode"], r["protocol"])] = r

    # Table 1: Key real-Linux paced matrix (#6, #7, #10, #11)
    t1_rows_html = []
    for cid in (6, 7, 10, 11):
        for pr in ("tcp_cubic", "tcp_bbr", "quic_cubic", "quic_bbr", "retx_only", "dup", "eloquent", "b1_tuned"):
            r = merged.get((cid, "paced", pr))
            if not r:
                continue
            hi = ' class="hl"' if pr == "b1_tuned" else ""
            ttft = float(r.get("ttft_ms", "nan"))
            ttft_s = "&mdash;" if (ttft != ttft or ttft > 1e6) else f"{ttft:.0f}"
            t1_rows_html.append(
                f"<tr{hi}><td>#{cid}</td><td><code>{html.escape(pr)}</code></td>"
                f"<td>{float(r['stall_mean_pct']):.2f} [{float(r['stall_ci_lo_pct']):.2f}, {float(r['stall_ci_hi_pct']):.2f}]</td>"
                f"<td>{r['stalled_runs']}/{r['n']} ({float(r['stall_prob_ub95_pct']):.1f}%)</td>"
                f"<td>{ttft_s}</td><td>{float(r['redundancy']):.2f}&times;</td><td>{float(r['wire_bytes_per_token']):.1f}</td></tr>"
            )

    # Table 2: B2 Linux ablation (paced)
    b2_rows_html = []
    for cid in (7, 10):
        for pr in ("b1_tuned", "b1_no_burst", "b1_no_buf", "b1_no_holes", "b1_no_bucket", "b1_tfrc"):
            rs = [x for x in b2 if int(x["cond"]) == cid and x["display_mode"] == "paced" and x["protocol"] == pr]
            if not rs:
                continue
            r = rs[0]
            hi = ' class="hl"' if pr == "b1_tuned" else ""
            b2_rows_html.append(
                f"<tr{hi}><td>#{cid}</td><td><code>{html.escape(pr)}</code></td>"
                f"<td>{float(r['stall_mean_pct']):.2f} [{float(r['stall_ci_lo_pct']):.2f}, {float(r['stall_ci_hi_pct']):.2f}]</td>"
                f"<td>{r['stalled_runs']}/{r['n']}</td><td>{float(r['redundancy']):.2f}&times;</td><td>{float(r['wire_bytes_per_token']):.1f}</td></tr>"
            )

    # Table 3: C5 Mahimahi LTE (paced)
    c5_rows_html = []
    c5_by = {(r["cond_name"], r["display_mode"], r["protocol"]): r for r in c5}
    for tk, tl in (("att_lte_driving", "AT&amp;T LTE"), ("tmobile_lte_driving", "T-Mobile LTE"), ("verizon_lte_short", "Verizon LTE")):
        for pr in ("tcp_cubic", "tcp_bbr", "dup", "eloquent", "b1_tuned", "b1_tfrc"):
            r = c5_by.get((tk, "paced", pr))
            if not r:
                continue
            hi = ' class="hl"' if pr in ("b1_tuned", "b1_tfrc") else ""
            c5_rows_html.append(
                f"<tr{hi}><td>{tl}</td><td><code>{html.escape(pr)}</code></td>"
                f"<td>{float(r['stall_mean_pct']):.2f}%</td>"
                f"<td>{float(r['red_mean']):.2f}&times;</td><td>{float(r['wire_bpt_mean']):.1f}</td></tr>"
            )

    # Table 4: G2 TFRC vs Split-Budget TFRC vs Fixed Cap vs Eloquent
    g2_all = g2 + g2s
    g2_solo = {(r["bw_mbps"], r["tcp_cc"]): float(r["tcp_mbps"]) for r in g2 if r["udp_proto"] == "solo"}
    g2_rows_html = []
    for bw in ("0.5", "1"):
        for cc in ("cubic", "bbr"):
            sm = g2_solo.get((bw, cc), 1.0)
            for up in ("b1_tfrc_split", "b1_tfrc", "b1_tuned", "eloquent"):
                m = [x for x in g2_all if x["bw_mbps"] == bw and x["tcp_cc"] == cc and x["udp_proto"] == up and int(x["n_streams"]) == 20]
                if not m:
                    continue
                r = m[0]
                tm = float(r["tcp_mbps"])
                hi = ' class="hl"' if up in ("b1_tuned", "b1_tfrc_split") else ""
                g2_rows_html.append(
                    f"<tr{hi}><td>{bw}M / {cc.upper()}</td><td>20&times; <code>{html.escape(up)}</code></td>"
                    f"<td>{tm:.3f} ({100.0*tm/sm:.0f}%)</td><td>{float(r['udp_total_mbps']):.3f}</td>"
                    f"<td>{float(r['udp_mean_stall_pct']):.2f}%</td></tr>"
                )

    # Table 5: Reorder guard verification (C6 + #7/#10)
    rg_rows_html = []
    for sc in ("jitter_20ms", "jitter_50ms", "cond7_burst8", "cond10_rtt200"):
        for pr in ("b1_tuned", "b1_tuned_rg", "b1_tfrc_split"):
            m = [x for x in c6_rg if x["scenario"] == sc and x["protocol"] == pr]
            if not m:
                continue
            r = m[0]
            hi = ' class="hl"' if pr == "b1_tuned_rg" else ""
            rg_rows_html.append(
                f"<tr{hi}><td><code>{html.escape(sc)}</code></td><td><code>{html.escape(pr)}</code></td>"
                f"<td>{float(r['stall_mean_pct']):.2f}%</td><td>{float(r['redundancy']):.2f}&times;</td>"
                f"<td>{float(r['wire_bytes_per_token']):.1f}</td></tr>"
            )

    # Eduroam probe summary
    ed_rows_html = []
    for prb in eduroam.get("probes", []):
        ed_rows_html.append(
            f"<tr><td><code>{html.escape(prb['target'])}</code></td>"
            f"<td>{prb['loss_pct']:.2f}%</td>"
            f"<td>{prb['rtt_med_ms']} / {prb['rtt_p95_ms']} / {prb['rtt_max_ms']}</td>"
            f"<td>{prb['mean_jitter_ms']} / {prb['p95_jitter_ms']}</td></tr>"
        )

    wifi_meta = eduroam.get("wifi", {})
    wifi_desc = f"{wifi_meta.get('ssid', 'eduroam')} ({wifi_meta.get('freq_mhz', '2472')} MHz, {wifi_meta.get('signal_dbm', '-42')} dBm)"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>Buffer-Aware Adaptive Redundancy for Interactive LLM Token Streaming</title>
<style>
  @page {{ size: letter; margin: 0.6in 0.58in; }}
  * {{ box-sizing: border-box; }}
  body {{
    font-family: "Liberation Serif", "Times New Roman", Georgia, serif;
    font-size: 9.2pt;
    line-height: 1.32;
    color: #111;
    margin: 0;
  }}
  header {{ text-align: center; margin-bottom: 12pt; }}
  h1 {{ font-size: 16pt; margin: 0 0 5pt 0; line-height: 1.18; }}
  .authors {{ font-size: 10pt; margin: 0 0 2pt 0; }}
  .repo {{ font-size: 8.5pt; color: #444; font-family: monospace; }}
  .cols {{ column-count: 2; column-gap: 0.24in; }}
  .abstract {{
    background: #f8f7f4;
    border-left: 2.5pt solid #b83227;
    padding: 7pt 9pt;
    margin-bottom: 10pt;
    font-size: 8.8pt;
  }}
  h2 {{
    font-size: 10.5pt;
    text-transform: uppercase;
    letter-spacing: 0.03em;
    border-bottom: 0.7pt solid #bbb;
    padding-bottom: 2pt;
    margin: 10pt 0 5pt 0;
    break-after: avoid;
  }}
  h3 {{ font-size: 9.5pt; margin: 7pt 0 3pt 0; break-after: avoid; }}
  p {{ margin: 0 0 5.5pt 0; text-align: justify; }}
  ul, ol {{ margin: 0 0 5.5pt 0; padding-left: 14pt; }}
  li {{ margin-bottom: 2.5pt; }}
  code {{ font-family: "DejaVu Sans Mono", monospace; font-size: 8.1pt; }}
  .span-all {{ column-span: all; margin: 8pt 0; break-inside: avoid; }}
  .fig {{ margin: 7pt 0; break-inside: avoid; text-align: center; }}
  .fig-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10pt; align-items: start; }}
  .cap {{ font-size: 8.2pt; color: #222; text-align: left; margin-top: 3pt; line-height: 1.25; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 7.7pt; margin: 4pt 0 6pt 0; break-inside: avoid; }}
  th, td {{ border-bottom: 0.5pt solid #d4d4d4; padding: 2.2pt 3.5pt; text-align: left; }}
  th {{ border-top: 1.1pt solid #111; border-bottom: 0.9pt solid #111; font-weight: bold; background: #faf9f7; }}
  tr:last-child td {{ border-bottom: 1.1pt solid #111; }}
  tr.hl {{ background: #fdf3f2; font-weight: 600; }}
  .tcap {{ font-size: 8.1pt; font-weight: bold; margin: 6pt 0 2pt 0; break-after: avoid; }}
  .refs {{ font-size: 8.0pt; }}
  .refs li {{ margin-bottom: 2pt; }}
</style>
</head>
<body>
<header>
  <h1>Buffer-Aware Adaptive Redundancy for Interactive LLM Token Streaming</h1>
  <div class="authors">Muhammad Musa Bin Mansha &nbsp;&nbsp;&middot;&nbsp;&nbsp; Shahzaib Ali</div>
  <div class="repo">https://github.com/Shah-zaibAly/LLM-Token-Streaming</div>
</header>

<div class="cols">
  <div class="abstract">
    <strong>Abstract&mdash;</strong>Interactive large language model (LLM) applications stream responses token by token over TCP via Server-Sent Events (SSE), where bursty loss triggers head-of-line blocking and multi-second exponential retransmission timeouts (RTOs). Prior UDP token streaming (<em>Eloquent</em>) masks drops by piggybacking up to 10 unacknowledged tokens on every packet, incurring heavy always-on redundancy (5.5&ndash;8.9&times;) even on clean paths. We present <code>b1_tuned</code>, an RTT-normalized buffer-aware adaptive redundancy controller with holes-first packing, a strictly causal online playout pacer, a RACK-style reorder guard (<code>b1_tuned_rg</code>), and split-budget RFC&nbsp;5348 TFRC (<code>b1_tfrc_split</code>). Across <strong>17,928 real-Linux evaluation rows (9,006 independent kernel <code>veth</code> socket executions</strong> across all 11 conditions, real <code>aioquic</code> QUIC CUBIC/BBR, tuned Linux TCP, fixed-<em>k</em> Pareto sweeps, RTT/burst/queue/jitter/outage sweeps, live Mahimahi LTE driving traces, plus 289 fairness/scalability/crypto runs and 600 live campus <code>eduroam</code> Wi-Fi probes) alongside 32 simulator studies, we isolate exactly what pacing vs. adaptive redundancy contributes. While shared pacing alone enables retransmission-only UDP and QUIC to match near-zero stalls on mild/moderate loss (no statistically significant stall difference vs. <code>b1_tuned</code> on any single Tier-1 condition, <em>p</em><sub>Holm</sub>&ge;0.33), <code>b1_tuned</code> dominates the real-Linux fixed-<em>k</em> Pareto frontier on high-RTT bursty links (0.26% stall at 1.21&times; / 62.1&nbsp;B/tok vs. best fixed <em>k</em>=7 at 0.49% / 6.92&times;), significantly reduces stalls vs. TCP CUBIC (0.03% vs. 26.65% on #7, Mann&ndash;Whitney <em>p</em><sub>Holm</sub>=0.0010) and raw TCP BBR (<em>p</em><sub>Holm</sub>=0.047 across #6/#7/#10), halves wire bytes relative to blind 2&times; duplication (58&ndash;67 vs. 119&ndash;121&nbsp;B/tok, <em>p</em><sub>Holm</sub>=1.2&times;10<sup>&minus;10</sup>), achieves 0.00% paced stall across three real cellular LTE driving traces using 35% fewer wire bytes than TCP, adds &lt;0.1&nbsp;ms p95 queueing delay, and scales to 1,000 concurrent streams at 1.69&nbsp;ms CPU/stream (vs. 0.62&nbsp;ms for <code>tcp_sse</code>).
  </div>

  <h2>1. Introduction</h2>
  <p>Interactive LLM chat and coding assistants stream responses token by token over HTTPS/TCP using Server-Sent Events (SSE). Tiny 4&ndash;9 byte tokens over wireless networks interact poorly with TCP's ordered byte stream: a single dropped segment stalls all later tokens until retransmission completes, and bursty loss frequently triggers congestion-window collapse and multi-second exponential RTOs.</p>
  <p>Prior work addresses complementary halves of this problem. <em>Eloquent</em> [1] streams tokens over UDP and piggybacks up to 10 unacknowledged tokens onto every outgoing packet, eliminating short-burst stalls at the expense of 5.5&ndash;8.9&times; always-on redundancy even on lossless paths. <em>Andes</em> [2] defines token-streaming QoE and smooths server scheduling jitter via a client-side playout buffer, assuming a reliable network.</p>
  <p>We ask a rigorous, unbiased systems question: <em>once every protocol&mdash;including TCP, QUIC, and retransmission-only UDP&mdash;receives the exact same client playout pacer, where does buffer-aware adaptive redundancy actually win, where does it tie, and where do baselines beat it?</em></p>
  <p><strong>Key Contributions:</strong> (1) <strong>RTT-normalized buffer-aware controller (<code>b1_tuned</code>)</strong> with holes-first cooldown packing, strictly causal online pacing, RACK-style reorder guarding (<code>b1_tuned_rg</code>), and split-budget RFC&nbsp;5348 TFRC (<code>b1_tfrc_split</code>); (2) <strong>17,928 real-Linux evaluation rows (9,006 independent <code>veth</code>+<code>tbf</code> socket runs)</strong> across 23 experimental suites including QUIC, tuned TCP, fixed-<em>k</em> Pareto sweeps, Mahimahi LTE driving traces, multi-stream fairness, and live <code>eduroam</code> Wi-Fi probes; (3) <strong>Honest decomposition</strong> showing that pacing solves most moderate-loss stalls (making <code>retx_only</code> and QUIC statistically indistinguishable on single Tier-1 conditions), while adaptive holes-first redundancy earns its value on wire-byte savings vs. <code>dup</code>/Eloquent, TCP CUBIC/raw BBR stall reduction, high-RTT TTFT vs. QUIC, FIFO congestive drops vs. UDP baselines, and unpaced low-latency streaming.</p>

  <h2>2. Protocol &amp; Controller Design</h2>
  <p>All protocol logic lives in shared, clock-injected Python modules executed identically by our discrete-event simulator (<code>src/sim.py</code>) and separate-process Linux endpoints (<code>src/endpoint_cli.py</code>). Each <code>DATA</code> packet uses a 16-byte header plus 3-byte per-token framing; piggybacking an extra English token costs ~7.5&nbsp;B instead of a 44&nbsp;B IP+UDP+header duplicate. Receivers send 43-byte <code>FEEDBACK</code> packets every 30&nbsp;ms and on gaps, carrying cumulative ACK, highest token seen, playout <code>buffer_ms</code>, 64-bit token SACK and packet-sequence masks, and a <code>NO_ECHO</code> sentinel on heartbeats so idle intervals never poison RFC&nbsp;6298 <code>SRTT</code>.</p>
  <ol>
    <li><strong>Clean-link silence:</strong> If smoothed forward loss <em>p</em> &lt; 0.005, proactive redundancy <em>k</em> = 0.</li>
    <li><strong>Burst &amp; RTT-normalized runway scaling:</strong> Otherwise base <em>k</em> scales with mean burst length <em>b</em> and adapts to receiver buffer runway relative to <code>SRTT</code> (<code>rtt_safe_mult=2.5</code>, <code>rtt_high_ms=100&nbsp;ms</code>, <code>k_max=4</code> frozen on disjoint seeds <code>1000..2019</code>).</li>
    <li><strong>Holes-first packing with cooldown:</strong> Confirmed sequence holes are packed earliest-first with a 2&ndash;5 packet per-hole cooldown before filling remaining slots with recent unacknowledged tokens.</li>
    <li><strong>Strictly causal online pacer:</strong> <code>pace_timeline_online</code> estimates arrival rate causally via EWMA over contiguous arrivals, releasing tokens at 0.8&times; rate after a 50&nbsp;ms prebuffer.</li>
    <li><strong>Reorder guard (<code>b1_tuned_rg</code>) &amp; Split-Budget TFRC (<code>b1_tfrc_split</code>):</strong> To address jitter sensitivity and severe-saturation fairness found in initial testing, <code>b1_tuned_rg</code> adds a 6-packet estimator reorder window and 4-packet hole confirmation threshold (RFC&nbsp;6675 style), while <code>b1_tfrc_split</code> applies RFC&nbsp;5348 TFRC strictly to proactive redundancy bytes while protecting base tokens and confirmed holes.</li>
  </ol>

  <h2>3. Experimental Methodology</h2>
  <p>Real-kernel runs execute on Ubuntu Linux across isolated <code>ip netns</code> <code>veth</code> pairs (TSO/GSO/GRO off, ARP pre-warmed, OS ephemeral ports, root <code>tbf</code> burst 15,400&nbsp;B + child <code>netem</code>). Experiment A4 proved loopback <code>lo</code> + <code>netem rate</code> inflated raw #11 stalls from 0.07% to 2.57%; all primary tests use isolated <code>veth</code>+<code>tbf</code>. Primary cells use <em>n</em>=30 held-out runs, 95% percentile bootstrap CIs (10,000 resamples), exact Clopper&ndash;Pearson 95% upper bounds (UB<sub>95</sub>=9.5% at 0/30), and unpaired Mann&ndash;Whitney U tests with Holm&ndash;Bonferroni correction across the four lossy Tier-1 conditions (#6, #7, #10, #11). Stalls count only network-induced display gaps exceeding max(<code>gen_gap</code>, 200&nbsp;ms)+10&nbsp;ms.</p>

  <div class="span-all">
    <div class="tcap">Table 1: Real Linux Kernel Evaluation on Lossy Conditions (#6 GE 5% b=4, #7 GE 5% b=8, #10 200&nbsp;ms RTT, #11 1&nbsp;Mbps; Paced Mode, n=30/cell; 100% delivery for <code>b1_tuned</code>/<code>eloquent</code>/QUIC; TCP/<code>retx_only</code> had partial/0% timeouts on #6/#7/#10/#11).</div>
    <table>
      <thead><tr><th>Cond</th><th>Protocol</th><th>Stall % [95% CI]</th><th>Stalled (UB<sub>95</sub>)</th><th>TTFT (ms)</th><th>Redund.</th><th>Wire (B/tok)</th></tr></thead>
      <tbody>{"".join(t1_rows_html)}</tbody>
    </table>
  </div>

  <h2>4. Real-Linux Kernel Evaluation</h2>
  <h3>4.1 Core Transport Comparison &amp; Honest Decomposition</h3>
  <p>Table&nbsp;1 summarizes real-Linux paced results (with full 11-condition and raw tables in <code>report/pub_linux_tables.tex</code>). Unpaired Mann&ndash;Whitney U tests confirm statistically significant stall reductions for <code>b1_tuned</code> vs. <code>tcp_cubic</code> in paced mode on #6 (<em>p</em><sub>Holm</sub>=0.033), #7 (<em>p</em><sub>Holm</sub>=0.0010; 26.06% even excluding TCP timeouts), and #11 (<em>p</em><sub>Holm</sub>=0.040), and in raw mode vs. <code>tcp_cubic</code> (#6/#7/#11: <em>p</em><sub>Holm</sub>&le;0.0034) and <code>tcp_bbr</code> (#6/#7/#10: <em>p</em><sub>Holm</sub>=0.047). In paced mode, <code>b1_tuned</code> vs. <code>tcp_bbr</code> is not significant after Holm correction (#7 <em>p</em><sub>raw</sub>=0.026, <em>p</em><sub>Holm</sub>=0.106; #10 drops from 3.77% to 0.46% excluding 1 timeout). Wire-byte reductions vs. TCP, <code>dup</code>, and <code>eloquent</code> are significant at <em>p</em><sub>Holm</sub>&le;4.1&times;10<sup>&minus;9</sup> on every condition (note QUIC's ~80.0&nbsp;B/tok is an analytical lower bound excluding QUIC retransmissions).</p>
  <p><strong>Crucial nuance:</strong> Shared pacing alone lets <code>retx_only</code> (0 proactive copies) and real QUIC (<code>aioquic</code>) show <em>no statistically significant stall difference</em> from <code>b1_tuned</code> on any single Tier-1 condition (<em>p</em><sub>Holm</sub>&ge;0.33 paced, &ge;0.17 raw): <code>retx_only</code>'s 3.33% mean on #7 stems from 1/30 timeout (0.00% on its other 29 runs, <em>p</em><sub>Holm</sub>=1.0), and QUIC achieves 0.00% paced stall on #7/#11. Adaptive redundancy earns its clearest value on <strong>wire savings vs. <code>dup</code>/Eloquent</strong>, <strong>TCP stall reduction</strong>, <strong>high-RTT TTFT vs. QUIC</strong> (192&nbsp;ms vs. 399&ndash;747&nbsp;ms), <strong>FIFO congestion vs. UDP baselines (G3)</strong> (0.00&ndash;0.48% vs. <code>retx_only</code> 2.45&ndash;4.36%, <code>dup</code> 4.46&ndash;4.55%, while TCP itself ties at 0.00&ndash;0.06% under 0% wireless loss), and <strong>unpaced streaming</strong>. Even tuned Linux TCP (<code>A6</code>: <code>thin_linear_timeouts=1</code>, RACK/TLP, <code>rto_min=50ms</code>) still stalls 1.57&ndash;12.85%.</p>

  <div class="span-all">
    <div class="fig-grid">
      <div class="fig">{_svg_inline("fig_linux_pareto_a5.svg")}<div class="cap"><strong>Fig. 1 (Exp. A5):</strong> Real-Linux fixed-<em>k</em> (0..9) Pareto frontier on #10 paced. Both <code>b1_tuned</code> (0.26%, 1.21&times;) and <code>b1</code> (0.15%, 2.08&times;) strictly dominate every static <em>k</em> (best <em>k</em>=7: 0.49% at 6.92&times;).</div></div>
      <div class="fig">{_svg_inline("fig_linux_rtt_c2.svg")}<div class="cap"><strong>Fig. 2 (Exp. C2):</strong> Real-Linux RTT sweep (10&ndash;400&nbsp;ms, 5% GE b=4, paced). At 400&nbsp;ms RTT, <code>b1_tuned</code> holds 1.07% stall (64.9&nbsp;B/tok) vs. <code>dup</code> 3.60%, BBR 9.85%, CUBIC 10.05%.</div></div>
    </div>
  </div>

  <h3>4.2 Realistic Rates, Live Slow-Model Traces (D1&ndash;D3), &amp; Rule Ablation</h3>
  <p>At realistic frontier-LLM rates of 20/35/50&nbsp;tok/s on Linux #10 (<code>D1/D2</code>, 3,240 rows), <code>b1_tuned</code> holds 0.27%/0.04%/0.11% stall under closed-loop known-rate pacing (0.74&ndash;0.93&times; red.) and 0.26%/0.28%/0.60% under strictly causal online pacing applied to raw sockets (2.10&ndash;2.52&times; red.) vs. 4.52&ndash;5.98% (BBR) and 8.46&ndash;13.17% (CUBIC), with zero statistical stall penalty vs. oracle known-rate pacing (Mann&ndash;Whitney <em>p</em><sub>Holm</sub>&ge;0.636 everywhere). On 6 live-recorded slow-model CPU Ollama traces (<code>D3</code>, unmodified 7.5&ndash;10.0&nbsp;tok/s, 814&ndash;1,705&nbsp;ms real prefill TTFT), thin-stream TCP collapses on #7 and #10 (27.8&ndash;55.4% CUBIC/BBR on #7, BBR 34.9% delivery; 20.0&ndash;28.6% on #10) and reactive <code>retx_only</code> degrades to 1.54% on #10 (100% delivery), whereas <code>b1_tuned_rg</code> records <strong>0.02% (#7, 0.21&times;)</strong> and <strong>0.16% (#10, 0.47&times;, 56.7&nbsp;B/tok)</strong> vs. <code>dup</code> (0.35% at 122.3&nbsp;B/tok); caveat: <code>b1_tuned_rg</code> averaged 96.0&ndash;96.8% delivery in these initial D3 runs due to a tail-drain idle cutoff on ~25&nbsp;s traces (since fixed in code).</p>
  <p>Table&nbsp;2 shows our real-Linux rule-by-rule ablation (<code>B2</code>, <em>n</em>=20): removing holes-first packing explodes #10 stall <strong>15&times;</strong> (0.23%&rarr;3.55%, 16/20 stalled), while removing buffer scaling quadruples #7 redundancy (0.27&times;&rarr;1.07&times;) and nearly doubles #10 redundancy (1.06&times;&rarr;1.98&times;).</p>

  <div class="tcap">Table 2: Real-Linux Rule Ablation (Exp. B2, Paced, n=20).</div>
  <table>
    <thead><tr><th>Cond</th><th>Variant</th><th>Stall % [95% CI]</th><th>Stalled</th><th>Red.</th><th>Wire</th></tr></thead>
    <tbody>{"".join(b2_rows_html)}</tbody>
  </table>

  <h3>4.3 Cellular LTE Replay, Outages, &amp; Live Eduroam Wi-Fi</h3>
  <p>On real Mahimahi LTE driving traces (<code>C5</code>, Table&nbsp;3, Fig.&nbsp;3, 540 runs), <code>b1_tuned</code> and <code>b1_tfrc</code> achieve <strong>0.00% paced stall across all three carriers</strong> (0/45 runs) at only 53.3&ndash;54.5&nbsp;B/tok (35% less wire traffic than TCP's 84.3&nbsp;B/tok). Under 0.2&ndash;5.0&nbsp;s mid-stream blackholes (<code>C7</code>, Fig.&nbsp;4), <code>b1_tuned</code> cuts 0.5&nbsp;s outage stall from 10.1&ndash;10.7% (TCP) to 0.85% and recovers immediately after 5&nbsp;s outages (TTLT 8.96&nbsp;s vs. TCP 12.0&nbsp;s). Across continuous-time 50&ndash;500&nbsp;ms bursts (<code>C3</code>) and 0.25&ndash;20&nbsp;Mbps FIFO/<code>fq_codel</code> matrices (<code>C4</code>), <code>b1_tuned</code> achieves 0.00% stall on all ten 1-BDP cells (0.25&nbsp;M FIFO: <code>dup</code> 10.0%, BBR 14.7%, CUBIC 37.5%).</p>

  <div class="tcap">Table 3: Real-Linux Mahimahi LTE Driving Trace Replay (Exp. C5, Paced, n=15).</div>
  <table>
    <thead><tr><th>LTE Trace</th><th>Protocol</th><th>Stall %</th><th>Red.</th><th>Wire (B/tok)</th></tr></thead>
    <tbody>{"".join(c5_rows_html)}</tbody>
  </table>

  <p><strong>Live Campus <code>eduroam</code> Wi-Fi Probe &amp; Reorder Guard (C6):</strong> Probing our live host Wi-Fi ({html.escape(wifi_desc)}, 600 rapid 50&nbsp;ms ICMP probes, Table&nbsp;4) revealed <strong>0.00% packet loss but 24.5&ndash;50.4&nbsp;ms p95 jitter</strong> (up to 135&nbsp;ms RTT spikes) due to 2.4&nbsp;GHz contention. In our initial <code>C6</code> test, 20&ndash;50&nbsp;ms zero-loss jitter caused unguarded <code>b1_tuned</code> to trigger false hole retransmissions (0.37&ndash;1.18&times;; 0.43&ndash;0.83&times; in verification). Adding the RFC&nbsp;6675-style reorder guard (<code>b1_tuned_rg</code>, Table&nbsp;5) cuts jitter redundancy by 32&ndash;38% while maintaining 0.00% stall and preserving burst-loss protection on #7/#10.</p>

  <div class="tcap">Table 4: Live Campus Eduroam Wi-Fi Probe (200 probes/target, 50&nbsp;ms cadence).</div>
  <table>
    <thead><tr><th>Target</th><th>Loss</th><th>RTT med / p95 / max (ms)</th><th>Jitter mean / p95 (ms)</th></tr></thead>
    <tbody>{"".join(ed_rows_html)}</tbody>
  </table>

  <div class="tcap">Table 5: Real-Linux Reorder Guard Verification (Paced, n=15).</div>
  <table>
    <thead><tr><th>Scenario</th><th>Protocol</th><th>Stall %</th><th>Red.</th><th>Wire (B/tok)</th></tr></thead>
    <tbody>{"".join(rg_rows_html)}</tbody>
  </table>

  <div class="span-all">
    <div class="fig-grid">
      <div class="fig">{_svg_inline("fig_linux_c5_mahimahi.svg")}<div class="cap"><strong>Fig. 3 (Exp. C5):</strong> Real-Linux Mahimahi LTE driving replay (paced, <em>n</em>=15): 0.00% stall across all three carriers for <code>b1_tuned</code> and <code>b1_tfrc</code>.</div></div>
      <div class="fig">{_svg_inline("fig_linux_outage_c7.svg")}<div class="cap"><strong>Fig. 4 (Exp. C7):</strong> Mid-stream blackhole outages (0.2&ndash;5.0&nbsp;s): <code>b1_tuned</code> avoids TCP's exponential RTO backoff upon link recovery.</div></div>
    </div>
  </div>

  <h3>4.4 Multi-Stream Fairness, Split-Budget TFRC, &amp; Scalability</h3>
  <p>In 60&nbsp;s 1&ndash;20 stream fairness tests (<code>G1</code>, Fig.&nbsp;5), 20&times; <code>b1_tuned</code> on 1&nbsp;Mbps leaves 44.5% to CUBIC and 51.9% to BBR (0.08&ndash;0.09% stall) vs. Eloquent dragging BBR to 29.6%. Across 20&ndash;200&nbsp;ms mixed RTTs (<code>G4</code>), 10&times; <code>b1_tuned</code> leaves 66&ndash;74% to TCP. On a 1&nbsp;Mbps FIFO link shared with 30&nbsp;ms probes (<code>G5</code>), 1&ndash;5&times; <code>b1_tuned</code> adds just +0.0&ndash;0.1&nbsp;ms p95 queueing delay vs. +846&nbsp;ms for bulk TCP CUBIC.</p>
  <p>Table&nbsp;6 compares full-stream TFRC (<code>b1_tfrc</code>) against split-budget TFRC (<code>b1_tfrc_split</code>) under extreme 20-stream contention (<code>G2</code>). Shedding proactive copies under 500&nbsp;ms+ FIFO queue buildup yields <strong>76&ndash;92% of solo throughput to TCP</strong> even with 20 concurrent streams (3&times; more TCP throughput than <code>b1_tuned</code> at 0.5&nbsp;Mbps), revealing a fundamental trade-off: when 20 streams saturate a tight FIFO queue alongside TCP, either UDP keeps proactive copies for &lt;3% stalls (<code>b1_tuned</code>, 44&ndash;56% TCP share at 1&nbsp;Mbps) or sheds them to give TCP 85% share while accepting 1-RTT queue-drop stalls (<code>b1_tfrc_split</code>). On a single UDP socket (<code>H1</code>), 1,000 concurrent <code>b1_tuned</code> streams consume 1.69&nbsp;ms CPU/stream and 58.1&nbsp;MB RSS (59,063&nbsp;pkt/s) vs. 0.62&nbsp;ms CPU/stream and 58.2&nbsp;MB RSS (160,668&nbsp;pkt/s) for <code>tcp_sse</code>.</p>

  <div class="tcap">Table 6: Extreme 20-Stream Fairness &amp; TFRC Trade-Off (Exp. G2, 30&nbsp;s).</div>
  <table>
    <thead><tr><th>Link / CC</th><th>Streams</th><th>TCP Mbps (% Solo)</th><th>UDP Mbps</th><th>Token Stall</th></tr></thead>
    <tbody>{"".join(g2_rows_html)}</tbody>
  </table>

  <div class="fig">{_svg_inline("fig_linux_fairness_g1.svg")}<div class="cap"><strong>Fig. 5 (Exp. G1):</strong> 60&nbsp;s 1&ndash;20 stream fairness on a 1&nbsp;Mbps bottleneck.</div></div>

  <h2>5. Simulator Bounds, FEC, &amp; Edge Cases</h2>
  <p>Our 32-dataset simulator suite (<code>results_sim/</code>) establishes: (1) <strong>Systematic FEC fails</strong> (XOR, RS(4,2), RS(4,4), SW-W4 stall 22.4&ndash;29.4% on #10 due to block delay); (2) <strong>Clairvoyant oracle (B6) &amp; contextual bandit (B9):</strong> an omniscient oracle achieves 0.00% stall at 0.056&times;, while a bandit trained on disjoint seeds <code>1000..1019</code> lowers simulated #10 stall from 1.13% to 0.14% at 0.85&times;; (3) <strong>Eloquent's 50% loss / 400&nbsp;ms regime (A7):</strong> <code>b1</code> cuts stall to 27.5% vs. Eloquent 43.8%, TCP 53.9%, <code>dup</code> 58.9%; (4) <strong>Irregular LLM generation &amp; languages (D4&ndash;D6, H4):</strong> 0.00&ndash;0.45% network stall across reasoning pauses, tool calls, and speculative chunks; 61&ndash;68&nbsp;B/tok across English, Chinese, Python, and Urdu; 20&nbsp;ms packet aggregation halves wire bytes (63&rarr;32.7&nbsp;B/tok) at 0.02% stall; (5) <strong>Security (H5):</strong> HMAC + monotonic feedback sequence + clamping eliminates 9.81&times; spoofed-feedback amplification (1.00&times;, 100/100 rejected).</p>

  <h2>6. Limitations &amp; Conclusion</h2>
  <p>Five honest boundaries remain: (1) once all protocols share the same playout pacer, <code>retx_only</code> and QUIC show no statistically significant stall difference from <code>b1_tuned</code> on any single Tier-1 condition (<em>p</em><sub>Holm</sub>&ge;0.33 paced); (2) in rare-loss (0.5&ndash;2%) huge-burst (8&ndash;16&nbsp;pkt) regimes (<code>C1</code>), cold-start reactivity leaves <code>b1</code> behind blind <code>dup</code>, and on unpaced raw #10 always-on Eloquent achieves significantly lower stall (1.46% vs. 5.68%, <em>p</em><sub>Holm</sub>=3.3&times;10<sup>&minus;8</sup>) at 4&times; redundancy; (3) in A3, QUIC's ~80.0&nbsp;B/tok is an analytical minimum excluding retransmissions (now instrumented in <code>transmit()</code>), and initial Linux D3 <code>b1_tuned_rg</code> runs averaged 96.0&ndash;96.8% delivery due to a slow-trace drain timeout (since fixed); (4) under 20-stream tight-FIFO saturation, split-budget TFRC trades 1-RTT queue stalls for 76&ndash;92% TCP share; (5) in live WAN field tests to our Oracle Cloud Dubai VM (<code>F1/F2</code>, <em>n</em>=20/network, 800 rows), on clean <code>eduroam_5G</code> (41&ndash;58&nbsp;ms RTT, 100% delivery) 9/10 protocols tied at 0.00% stall while <code>b1_tuned_rg</code> used <strong>52.2&nbsp;B/tok</strong> vs. TCP 84.0, Eloquent 90.8, <code>dup</code> 104.2, and QUIC 110.0; on live Onic 4G cellular (63&ndash;799&nbsp;ms RTT, 16% ping loss), <code>b1_tuned_rg</code> cut raw stall by &gt;50% vs. TCP CUBIC (11.8% vs. 26.5%) and used 54% fewer wire bytes than QUIC (56.1 vs. 114.9&ndash;122.2&nbsp;B/tok, <em>p</em><sub>Holm</sub>&le;2.4&times;10<sup>&minus;6</sup>), whereas in paced mode real QUIC achieved the lowest point-estimate stalls (3.03&ndash;3.31% vs. 6.01%, overlapping CIs, <em>p</em><sub>Holm</sub>=1.0).</p>
  <p><strong>Conclusion:</strong> Pairing strictly causal playout pacing with RTT-normalized, holes-first adaptive redundancy (<code>b1_tuned</code>) dominates static fixed-<em>k</em> redundancy on real Linux (5.7&times; lower redundancy than best fixed-<em>k</em>), significantly reduces stalls vs. kernel TCP CUBIC and raw TCP BBR, halves wire cost vs. 2&times; duplication, stays friendly to competing TCP and latency-sensitive flows, and scales cleanly on commodity servers.</p>

  <h2>References</h2>
  <ol class="refs">
    <li>Y. Li et al., &ldquo;Eloquent: Low-Latency LLM Token Streaming over Unreliable Networks,&rdquo; 2024.</li>
    <li>J. Liu et al., &ldquo;Andes: Defining and Enhancing QoE in LLM-Based Text Streaming Services,&rdquo; arXiv:2404.16283, 2024.</li>
    <li>J. Iyengar and M. Thomson, &ldquo;QUIC: A UDP-Based Multiplexed and Secure Transport,&rdquo; RFC&nbsp;9000, 2021.</li>
    <li>T. Pauly et al., &ldquo;An Unreliable Datagram Extension to QUIC,&rdquo; RFC&nbsp;9221, 2022.</li>
    <li>S. Floyd et al., &ldquo;TCP Friendly Rate Control (TFRC): Protocol Specification,&rdquo; RFC&nbsp;5348, 2008.</li>
    <li>V. Paxson et al., &ldquo;Computing TCP's Retransmission Timer,&rdquo; RFC&nbsp;6298, 2011.</li>
    <li>I. Rhee et al., &ldquo;CUBIC for Fast Long-Distance Networks,&rdquo; RFC&nbsp;8312, 2018.</li>
  </ol>
</div>
</body>
</html>
"""


def main() -> int:
    html_path = REP / "paper_draft.html"
    pdf_path = REP / "paper_draft.pdf"
    html_path.write_text(_build_html(), encoding="utf-8")
    try:
        import weasyprint
        weasyprint.HTML(filename=str(html_path)).write_pdf(str(pdf_path))
    except ImportError:
        import shutil
        import tempfile
        built = False
        if shutil.which("libreoffice"):
            cp = subprocess.run(
                ["libreoffice", "--headless", "--convert-to", "pdf", "--outdir", str(REP), str(html_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=45,
            )
            built = cp.returncode == 0 and pdf_path.exists()
        if not built:
            chrome_cands = [
                shutil.which("google-chrome"),
                shutil.which("chromium"),
                shutil.which("chrome"),
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            ]
            chrome_bin = next((c for c in chrome_cands if c and Path(c).exists()), None)
            if chrome_bin:
                with tempfile.TemporaryDirectory(prefix="paper_pdf_") as td:
                    cp = subprocess.run(
                        [
                            chrome_bin,
                            "--headless=new",
                            "--no-sandbox",
                            "--disable-gpu",
                            f"--user-data-dir={td}",
                            "--no-pdf-header-footer",
                            f"--print-to-pdf={pdf_path}",
                            html_path.resolve().as_uri(),
                        ],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=60,
                    )
                    built = cp.returncode == 0 and pdf_path.exists()
        if not built:
            print("PDF build failed: neither weasyprint, libreoffice, nor Chrome found.")
            return 1
    print(f"Built {pdf_path} ({pdf_path.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
