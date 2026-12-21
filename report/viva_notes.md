# Viva Notes: Buffer-Aware Adaptive Redundancy for LLM Token Streaming (EE353)

Data sources:
- `results/phase3_summary.csv`, `results/phase3_ablation.csv`: simulator (`n = 30`, held-out seeds `0..29`, RFC 8312 TCP CUBIC model, both `raw` and shared-`paced` modes, `configs/spec_controller.json` `k_max=10` and `k_max=6`).
- `results/linux_matrix_summary.csv`: real Ubuntu Linux `tc netem` sockets (`n = 10` x 6 conditions x 5 protocols x `raw`/`paced` = 600 rows, 100% delivered).
- `results/fairness_results.csv`: real `iperf3` TCP CUBIC on Condition 11 (1 Mbps `tc netem`, `sum_received`).
- `results/capture_tcp.pcap`, `results/capture_full.pcap`: real `tshark` captures on Condition 6.
- `results/secondary_lengths_summary.csv`: short and long Ollama traces (`n = 10`).

---

## 2-Minute Overview

"LLM chatbots stream answers token by token over TCP and SSE, so one dropped packet blocks every later token behind head-of-line blocking. Under Linux TCP CUBIC, bursty loss also collapses `cwnd` to 1 MSS and triggers exponential RTO backoff, causing multi-second freezes. Eloquent avoids head-of-line blocking over UDP by repeating unacknowledged tokens in every packet, but pays high overhead even on clean links. Our prototype combines Eloquent-style piggybacked redundancy with an Andes-style client playout buffer and pacer. Every 30 ms, and immediately when a gap appears, the receiver sends a 43-byte feedback packet with cumulative ACK, 64-bit SACK and sequence masks, and its playout buffer level in ms. A 5-rule controller picks `k`: zero below 0.5% loss, `1 + ceil(1.5 * b)` under loss, halved above 400 ms buffer, doubled below 150 ms, never repeating ACKed tokens, capped at `k_max = 10`, with a 120 kbps token-bucket limiter that sheds redundancy first. To compare fairly, we run every protocol, including TCP, in both raw and identical paced (`0.8x`, `50 ms` pre-buffer) modes. In both our RFC 8312 TCP CUBIC simulator (`n = 30`) and real Linux `tc netem` tests (`n = 10`), paced TCP CUBIC still stalls 16.5-20.6% on burst-8 loss, while our full paced protocol gets 0.00% stall across all 6 Linux conditions (0.45% in sim #7), cuts redundancy 2-3.6x vs Eloquent (0.00 vs 5.46 clean; 2.48 vs 8.86 at RTT 200 ms), and lets competing `iperf3` TCP CUBIC keep 97.7% of its solo throughput."

---

## Viva Questions and Short Answers

**1. What problem are you solving?**
LLM responses stream token by token. Over TCP, a dropped packet blocks every later token until retransmitted (head-of-line blocking), and under Linux CUBIC bursty loss triggers congestion backoff and RTO freezes. We reduce stalls under loss while keeping redundancy bandwidth low.

**2. Why not just fix TCP?**
In-order byte delivery is part of TCP's transport contract, so head-of-line blocking is built in. LLM tokens can carry explicit indices, allowing the application to deduplicate and reorder without transport-level blocking. We also tested real Linux TCP BBR; it avoids CUBIC's worst backoffs, though it still stalled `1.58%` on #7 paced and `2.26%` with `899 ms` TTFT on #11 paced (overlapping CIs with our protocol on stall ratio).

**3. What does Eloquent do, and what is its weakness?**
Eloquent (Li et al., arXiv:2401.12961) runs over UDP and piggybacks unacked tokens on each new token packet up to 10 tokens per packet. Its gains shrink under long bursts and high RTT when unacked tokens exceed the packet cap, and it sends redundant copies even on clean links (`5.46` extra copies/token on clean #1, `8.86-8.94` at RTT 200 ms).

**4. What does Andes do?**
Andes (Liu et al., arXiv:2404.16283) defines a streaming QoE metric (`1 - S_delay / S_whole`) and client-side token pacing. It targets LLM serving contention rather than packet-loss recovery.

**5. What is new in your work?**
Adapting redundancy `k` from forward loss `p`, burst length `b`, RTT, and receiver buffer level, combining it with a 120 kbps token-bucket limiter, evaluating every protocol (including TCP) under the same shared pacer, and validating on real Linux `tc netem` sockets.

**6. How does your controller decide `k`?**
Using the 5 rules in `configs/spec_controller.json`:
1. Estimate forward loss `p` and burst length `b` from `seq_recv_mask` (unaffected by lost ACKs), smoothed RTT (RFC 6298 with `NO_ECHO = 0xFFFFFFFF` on heartbeats so idle gaps do not poison RTT), and receiver `buffer_ms`.
2. If `p < 0.005`, `k_loss = 0`; else `k_loss = 1 + ceil(1.5 * b)`.
3. If `buffer_ms > 400 ms`, halve `k`; if `buffer_ms < 150 ms`, double `k`; else keep `k_loss`.
4. Never repeat ACKed or SACKed tokens (confirmed holes earliest-first, then recent unacked tokens).
5. Cap at `k_max = 10` (and we also evaluated `k_max = 6` from disjoint tuning seeds `1000..1009`), with the `120 kbps` token bucket shedding proactive repeats first.

**7. Why does buffer level matter?**
It tells the sender how close the client is to stalling. When the playout buffer is healthy (>400 ms), it can absorb short drops without extra redundancy (buffer halving drops Linux #6 redundancy from `3.35` raw to `2.11` paced, and #10 from `3.44` to `2.48`). When the buffer is low (<150 ms), the next loss will freeze the display, so `k` doubles.

**8. Why test two loss models?**
Bernoulli drops packets independently, which is easy for small redundancy to hide. Real wireless and congested links lose packets in bursts, which Gilbert-Elliott captures with Good and Bad states (`P(B->G)=1/L`, `P(G->B)=p/(1-p)/L`). Bursts expose fixed small `k` (`Fixed k=4 raw` hits `12.03%` stall in sim and `6.09%` on Linux at RTT 200 ms) and trigger CUBIC RTO backoffs (`26.2-33.2%` raw, `14.6-16.5%` paced on Linux #6-#7).

**9. How do you know your simulator and emulator are right?**
Three checks:
1. `netmodel.py` was validated over 100,000 packets against configured loss and burst length (`analysis/validation_netmodel.csv`/`.png`).
2. All 72 unit, simulator, real-socket, and web-app tests pass.
3. Real Linux `tc netem` runs (`results/linux_matrix_summary.csv`, `n=10`) match simulated UDP redundancy closely (`#1`: Eloquent `5.46` vs `5.46`, Full `0.00` vs `0.00`; `#6`: Full paced `2.11` vs `2.51`; `#10`: Full paced `2.48` vs `2.67`) and match our RFC 8312 TCP CUBIC simulator stalls (every simulator TCP 95% CI overlaps the Linux CUBIC 95% CI, e.g., #7 paced `20.62±13.10%` sim vs `16.52±15.06%` Linux). `tshark` captures on #6 also verified wire behavior (`capture_tcp.pcap`: 2 TCP retransmissions, `21.97%` stall; `capture_full.pcap`: 431 UDP frames, `0.00%` stall).

**10. Why UDP instead of QUIC?**
Raw UDP gave full control over per-packet redundancy packing and wire framing (16-byte `DATA` header, 3 bytes/token, 43-byte `FEEDBACK`). QUIC datagrams (RFC 9221) fit the same unreliable-datagram model inside an encrypted, congestion-controlled connection and are natural future work.

**11. Is your Eloquent the authors' original implementation?**
No. It is our re-implementation from Li et al. (2024): newest token plus earliest unacknowledged tokens up to 10 per packet.

**12. What were your main results?**
- **Real Linux `tc netem` (`n = 10`, 100% delivery, `configs/spec_controller.json`):**
  - `full (paced)` got `0.00 ± 0.00%` stall across all 6 conditions (#1, #4, #6, #7, #10, #11).
  - #6 (GE 5% b=4): `full raw` `0.00%` vs `tcp_cubic raw` `26.17 ± 21.01%` (separated); `full paced` `0.00%` (`r=2.11`) vs `tcp_cubic paced` `14.60 ± 15.65%` (CI touches 0 -> no clear difference at `n=10`), `eloquent paced` `0.00%` (`r=5.69`).
  - #7 (GE 5% b=8): `full paced` `0.00%` (`r=2.15`) vs `tcp_cubic paced` `16.52 ± 15.06%` (separated), `tcp_bbr paced` `1.58 ± 2.43%` (no clear difference), `eloquent paced` `0.00%` (`r=5.71`).
  - #10 (RTT 200 ms): `full paced` `0.00%` (`r=2.48`) vs `eloquent paced` `0.00%` (`r=8.86`, 3.6x more redundancy), `tcp_bbr paced` `3.33 ± 7.04%`, `fixed4 paced` `1.07 ± 1.65%`.
  - #11 (1 Mbps): `full paced` `0.00%` (`r=2.34`, TTFT `131 ms`) vs `tcp_cubic paced` `19.33 ± 18.45%` (separated), `tcp_bbr paced` `2.26 ± 3.68%` (TTFT `899 ms`), `fixed4` `5.82 ± 6.89%`, `eloquent` `1.55 ± 2.92%` (`r=7.16`).
- **Simulator (`n = 30`, seeds `0..29`, RFC 8312 TCP CUBIC):**
  - Raw mode: `full_k10` separates below TCP CUBIC on 6 conditions (#3, #4, #6, #7, #8, #11), e.g., #6 `0.11±0.21%` vs `11.14±9.33%`; #7 `1.24±0.91%` vs `25.82±15.07%`.
  - Shared-paced mode: `full_k10 (paced)` separates below `TCP CUBIC (paced)` on #6 (`0.00%` vs `8.24±7.77%`), #7 (`0.45±0.84%` vs `20.62±13.10%`), #8 (`0.00%` vs `8.75±8.54%`), and #11 (`0.00%` vs `8.25±7.77%`), while cutting redundancy 2-3.5x vs Eloquent everywhere.

**13. Where does your protocol lose or not help?**
- **Clean links (#1):** Nobody stalls; Full saves bandwidth (`r=0.00` vs Eloquent `r=5.46`) rather than stall time.
- **Latency tradeoff:** `0.8x` pacing with `50 ms` pre-buffer adds `+50 ms` TTFT (`107` vs `57 ms` clean in sim; `111` vs `60 ms` Linux) and extends TTLT (`4.16 s` vs `3.30 s` clean), lowering raw QoE (`0.79-0.82`) while paced QoE stays `0.93-0.98`.
- **High RTT without pacing (#10 raw):** On Linux #10 raw, Eloquent (`0.98±1.02%`, `r=8.86`) beats `full raw` (`4.27±2.27%`, `r=3.44`); adding pacing drops `full` to `0.00%` (`r=2.48`).
- **Overlapping CIs:** Across simulator and Linux, `full (paced)` overlaps `eloquent (paced)` and real Linux `tcp_bbr (paced)` on stall ratio (no clear difference in stall; gains are 2-3.6x less redundancy vs Eloquent and lower 1 Mbps TTFT vs BBR). On #1-#5, #9, and #10 paced, `full` and TCP CUBIC also overlap.

**14. Is it fair to TCP?**
Yes. On Condition 11 (1 Mbps `tc netem`, 10 s, real `iperf3` `sum_received`, `results/fairness_results.csv`):
- TCP CUBIC solo: `0.856 Mbps`.
- With `full` (120 kbps cap): TCP CUBIC gets `0.837 Mbps` (`97.7%` retained), UDP uses `0.028 Mbps`, Jain `0.5331`.
- With `eloquent`: TCP CUBIC gets `0.811 Mbps` (`94.7%` retained), UDP uses `0.053 Mbps`, Jain `0.5645`.
Jain's index (~0.53) reflects low asymmetric demand (~28 kbps on a 1 Mbps link), not starvation.

**15. Why 10+ trials, and what is a confidence interval?**
A single 3-second seed can be lucky or unlucky depending on whether a long loss burst lands in that run. Running `n = 30` seeds in simulation and `n = 10` on Linux and reporting `mean +/- t(0.975, n-1) * s / sqrt(n)` shows where the true mean likely lies. Non-overlapping 95% CIs indicate a clear difference; overlapping CIs mean no clear difference.

**16. What are the main limitations?**
Small local models (`llama3.2:1b` ~86.6 tok/s, `qwen2.5:1.5b` ~98.7 tok/s); `qwen2.5-1.5b_short_0.json` excluded for cold start; loopback `netmodel`/`tc netem` emulation instead of live Wi-Fi/cellular; re-implemented Eloquent; rule-based controller; simulated TCP omits Linux TLP/RACK and BBR (addressed by running real Linux kernel CUBIC and BBR sockets).

**17. What would you do with another month?**
Replace repeated token copies with XOR or Reed-Solomon parity FEC, run over QUIC datagrams (RFC 9221) with congestion control, test over live cellular/Wi-Fi paths, and train a learned controller.

---

## Quick Glossary
- **HOL blocking:** Later bytes wait because an earlier TCP segment is missing.
- **Bernoulli vs Gilbert-Elliott:** Independent packet drops vs bursty 2-state Good/Bad drops.
- **Redundancy window `k`:** Max older unacked tokens piggybacked in each `DATA` packet.
- **Shared playout pacer:** Pre-buffers `50 ms` and releases contiguous tokens at `0.8 x trace_rate`; applied identically to every protocol in `paced` mode.
- **Stall ratio:** Excess display gap time (`gap > max(gen_gap, 200 ms)` by `> 10 ms`) divided by session display span.
- **TTLT:** Time to last token (`display_t[-1] - request_t`).
- **Underrun ratio:** Time the paced buffer is empty when a token is due divided by session span.
- **Andes QoE:** `1 - S_delay / S_whole` (`1.0` = no delay vs ideal consumption timeline).
- **Ablation:** Turning off pacing (`full_k10 raw`) or adaptation (`fixed4 paced`) to measure each component separately.
