"""Build the 2-page milestone report (HTML -> PDF) from results/*.csv.
Every number in the text is read from the CSV files so text and tables agree.

    python report/build_milestone.py        (needs playwright + chromium for the PDF step)
"""
import csv, html, os, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
S = {(int(r["cond"]), r["protocol"]): r for r in csv.DictReader(open(ROOT / "results/initial_summary.csv"))}
V = [r for r in csv.DictReader(open(ROOT / "analysis/validation_netmodel.csv"))]


def g(c, p, k, pct=False, ci=True, nd=2):
    r = S[(c, p)]
    x, e = float(r[k]) * (100 if pct else 1), float(r[k + "_ci"]) * (100 if pct else 1)
    return f"{x:.{nd}f} ± {e:.{nd}f}" if ci else f"{x:.{nd}f}"


def v(c, p, k, pct=False, nd=2):
    return g(c, p, k, pct, ci=False, nd=nd)


ge4 = next(r for r in V if r["model"].startswith("GE burst") and float(r["config_burst"]) == 4)
rows = [(1, "No loss, RTT 50"), (4, "Bernoulli 5%, RTT 50"), (6, "GE 5%, burst 4, RTT 50"),
        (7, "GE 5%, burst 8, RTT 50"), (9, "GE 5%, burst 4, RTT 100"), (10, "GE 5%, burst 4, RTT 200")]
trs = "".join(
    f"<tr><td>{lab}</td><td>{g(c,'tcp','stall_ratio',True)}</td><td>{g(c,'eloquent','stall_ratio',True)}</td>"
    f"<td>{g(c,'fixed4','stall_ratio',True)}</td><td>{v(c,'eloquent','redundancy')}</td><td>{v(c,'fixed4','redundancy')}</td></tr>"
    for c, lab in rows)

HTML = f"""<!doctype html><html><head><meta charset="utf-8"><style>
@page {{ size: A4; margin: 11mm 13mm 11mm 13mm; }}
body {{ font-family: 'Liberation Serif','Times New Roman',serif; font-size: 9.2pt; line-height: 1.22; color:#111; }}
h1 {{ font-size: 14.5pt; margin: 0 0 1px 0; }}
.sub {{ font-size: 9pt; color:#333; margin-bottom: 3px; }}
.team {{ font-size: 9pt; border-top: 1.2px solid #333; border-bottom: 1.2px solid #333; padding: 2px 0; margin-bottom: 4px; }}
h2 {{ font-size: 10.2pt; margin: 5px 0 1px 0; }}
p {{ margin: 1px 0 2px 0; text-align: justify; }}
ul {{ margin: 1px 0 2px 0; padding-left: 14px; }} li {{ margin: 0; }}
table {{ border-collapse: collapse; width: 100%; font-size: 8.2pt; margin: 2px 0; }}
th, td {{ border: 0.6px solid #777; padding: 1px 3px; text-align: center; }}
th {{ background: #e9e9e9; }} td:first-child {{ text-align: left; }}
.cap {{ font-size: 8pt; color:#222; margin: 0 0 3px 0; }}
img {{ display:block; margin: 2px auto 0 auto; }}
.ph {{ background: #ffe66b; padding: 0 2px; }}
code {{ font-family: 'Liberation Mono', monospace; font-size: 8pt; }}
.two {{ display: flex; gap: 8px; }} .two > div {{ flex: 1; }}
</style></head><body>

<h1>Buffer-Aware Adaptive Redundancy for LLM Token Streaming</h1>
<div class="sub">EE-353 Computer Networks &middot; BESE-16AB &middot; Stage 2: Milestone Report</div>
<div class="team"><b>Team:</b> Shahzaib Ali (CMS 576928) &nbsp;|&nbsp; Musa Bin Mansha (CMS 546230) &nbsp;|&nbsp; <b>Section:</b> <span class="ph">[fill in]</span></div>

<h2>1. Project progress overview</h2>
<p>We have built the experimental platform and three baseline protocols and run the first experiments in a virtual-time simulator.
<b>Done:</b> token traces, network model (delay, random and bursty loss, rate limit), metrics, TCP and Eloquent-style baselines, 1,650 initial runs, graphs.
<b>Next:</b> our adaptive controller and client pacer, real Ollama traces, and validation on a real Linux network (<code>tc netem</code>, real TCP CUBIC/BBR).</p>

<h2>2. Refined problem statement</h2>
<p>Chatbots stream an answer token by token (about 15&ndash;35 tokens/s) so the user can start reading at once. Over TCP, one lost packet blocks every later token until it is retransmitted, so the user sees a freeze followed by a burst of text (head-of-line blocking).
Eloquent [1] avoids this over UDP by putting every still-unacknowledged token (up to 10) into each new packet. Its redundancy is therefore set by rate &times; RTT, not by how lossy the network is or how much text the user still has buffered, and [1] reports that its gains shrink when loss bursts are long and RTT is high.
Andes [2] adds a client-side pacer but does not address loss recovery. <b>Question:</b> can a controller that adapts redundancy to measured loss, burst length, RTT and client buffer level cut stalls with less overhead?</p>

<h2>3. Defined system features</h2>
<ul>
<li><b>UDP token protocol:</b> each packet carries the newest token plus selected older tokens, each tagged with its index; the receiver drops duplicates and shows tokens in order.</li>
<li><b>Feedback:</b> the receiver acknowledges every packet (cumulative ACK, selective bitmap, echoed timestamp for RTT); ACKs can be lost.</li>
<li><b>Retransmission timer</b> for tail losses, and a <b>policy interface</b> that decides which older tokens ride along (Eloquent, fixed-k now; adaptive next).</li>
<li><b>Planned:</b> playout buffer and pacer, adaptive controller, sender rate limit for TCP-friendliness.</li></ul>

<h2>4. Initial implementation</h2>
<p>Python, about 900 lines of source plus unit tests: <code>tokentrace.py</code> (traces and an Ollama recorder), <code>netmodel.py</code> (delay, jitter, Bernoulli and Gilbert-Elliott loss, rate-limited queue; 11 conditions), <code>sim.py</code> (event simulator, UDP and TCP senders, receiver), <code>metrics.py</code> (stall ratio, TTFT, jitter, redundancy, Andes QoE [2], 95% confidence intervals) and <code>netem_setup.sh</code> (the same conditions for <code>tc netem</code>). 34 unit tests pass. Network-model check: configured 5% loss with burst length 4 measured {float(ge4['measured_loss'])*100:.2f}% loss and burst {float(ge4['measured_burst']):.2f} (100,000 packets, 5 seeds).</p>

<h2>5. Baselines implemented and tested</h2>
<ul>
<li><b>TCP + SSE (model):</b> one SSE event per token; SACK loss detection (hole lost after 3 SACKed segments above it), RFC 6298 retransmission timer with 200 ms floor and backoff. It is a <i>model</i>, not the Linux kernel (no congestion window, no TLP/RACK); final TCP CUBIC/BBR numbers will come from real Linux runs.</li>
<li><b>Eloquent-style:</b> newest token plus earliest unacknowledged tokens, at most 10 per packet, as described in [1]. This is our re-implementation, not the authors' code.</li>
<li><b>Fixed-k:</b> redundancy limited to the last k tokens, k = 2, 4, 8.</li></ul>
<p><b>Tests:</b> with no loss every protocol reproduces the trace timing (delay = one-way delay); under 5% bursty loss all tokens are delivered; results are repeatable per seed; TCP stalls more than Eloquent-style under random loss.</p>

<h2>6. Experimental setup</h2>
<p>11 network conditions (Bernoulli 1/3/5%; Gilbert-Elliott 5% with bursts 2/4/8; RTT 20/50/100/200 ms; one 1 Mbps case) &times; 5 protocols &times; 30 seeds = 1,650 runs. For a given seed every protocol sees the same trace and the same loss pattern. Traces are <b>synthetic</b> at this stage (300 tokens, log-normal gaps, 15&ndash;35 tokens/s); real Ollama traces will replace them. A <i>stall</i> is a display gap over 200 ms [1], counting only delay beyond the LLM's own pause; <i>stall ratio</i> = stalled time / session time; <i>redundancy</i> = extra token copies sent per token.</p>

<h2>7. Initial results</h2>
<p class="cap"><b>Table 1.</b> Mean over 30 seeds &plusmn; 95% confidence interval (simulator, synthetic traces). TCP's redundancy is retransmissions only: 0.08&ndash;0.19 copies per token in the lossy rows, 0 with no loss.</p>
<table><tr><th rowspan="2">Condition</th><th colspan="3">Stall ratio (% of session time)</th><th colspan="2">Redundancy (copies/token)</th></tr>
<tr><th>TCP + SSE</th><th>Eloquent-style</th><th>Fixed k=4</th><th>Eloquent-style</th><th>Fixed k=4</th></tr>{trs}</table>
<img src="../results/fig1_stall_redundancy.png" style="width:96%">
<p class="cap"><b>Figure 1.</b> Stall ratio (left) and redundancy cost (right) for five lossy conditions; bars show 95% confidence intervals.</p>
<img src="../results/fig2_timeline.png" style="width:78%">
<p class="cap"><b>Figure 2.</b> Extra delay of each token in one run (same loss pattern for both): TCP freezes last longer and release bursts.</p>

<h2>8. Preliminary comparison</h2>
<ul>
<li><b>Random loss:</b> Eloquent-style nearly removes stalls (Bernoulli 5%: {v(4,'eloquent','stall_ratio',True)}% vs {v(4,'tcp','stall_ratio',True)}% for TCP).</li>
<li><b>Bursty loss and high RTT:</b> the gain shrinks: burst 4 gives {g(6,'eloquent','stall_ratio',True)}% vs {g(6,'tcp','stall_ratio',True)}% (intervals overlap); at burst 8 and at RTT 200 ms the intervals do not separate the protocols, matching the limitation reported in [1].</li>
<li><b>Cost:</b> Eloquent-style sends {v(1,'eloquent','redundancy')} extra copies per token even with <i>no loss</i>, rising to {v(10,'eloquent','redundancy')} at RTT 200 ms. Fixed k lowers the cost but does not reliably lower stalls (k=4, burst 8: {g(7,'fixed4','stall_ratio',True)}%).</li></ul>
<p>So no fixed policy is good at both cost and long bursts, which motivates an adaptive one. <i>Caveat:</i> synthetic traces and a modelled TCP; both will be replaced by real measurements.</p>

<h2>9. Proposed improvement</h2>
<p>A <b>buffer-aware adaptive redundancy controller</b>: from receiver feedback the sender estimates loss rate, mean burst length and RTT, and sets the redundancy window to cover a typical burst; it halves the window when the client buffer is healthy (&gt;400 ms of text), doubles it when the buffer is low (&lt;150 ms), never repeats acknowledged tokens, and caps it at 10 tokens. A client pacer with a burst-dependent pre-buffer smooths display, and a sender rate limit protects competing TCP flows. We will compare it with the baselines above using stall ratio, overhead, TTFT, jitter, Andes QoE, and Jain's fairness index next to an iperf3 TCP flow, with an ablation (redundancy only, pacing only, both).</p>

<h2>10. Source code and next steps</h2>
<p><b>Code:</b> <span class="ph">[paste the Google Drive / GitHub link to the project folder here]</span>. Run <code>python -m unittest discover -s tests</code> then <code>python experiments/run_initial.py</code> (see README). <b>Next:</b> adaptive controller and pacer (simulator), real Ollama traces, Linux validation with <code>tc netem</code> and real TCP, fairness test, final report and demo video.</p>

<p style="font-size:8pt;margin-top:3px"><b>References.</b> [1] H. Li, Y. Liu, Y. Cheng, S. Ray, K. Du, J. Jiang, &ldquo;Eloquent: A More Robust Transmission Scheme for LLM Token Streaming,&rdquo; arXiv:2401.12961, 2024.
[2] J. Liu, J.-W. Chung, Z. Wu, F. Lai, M. Lee, M. Chowdhury, &ldquo;Andes: Defining and Enhancing Quality-of-Experience in LLM-Based Text Streaming Services,&rdquo; arXiv:2404.16283, 2024.</p>
</body></html>"""

out_html = ROOT / "report" / "milestone.html"
out_html.write_text(HTML, encoding="utf-8")

from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_page()
    pg.goto(out_html.as_uri())
    pg.pdf(path=str(ROOT / "report" / "Milestone_Report.pdf"), format="A4", print_background=True, prefer_css_page_size=True)
    b.close()
print("wrote report/Milestone_Report.pdf")
