# Viva Preparation Notes — Buffer-Aware Adaptive Redundancy for LLM Token Streaming (EE353)

All numbers below come directly from:
- `results/phase3_summary.csv` & `results/phase3_ablation.csv` (simulator, `n = 30` held-out seeds `0..29`, disjoint from tuning seeds `1000..1009`, both `raw` and shared-`paced` modes, `configs/spec_controller.json` `k_max=10` and `k_max=6`).
- `results/linux_matrix_summary.csv` (real Ubuntu Linux `tc netem` sockets, `n = 10` trials × 6 conditions × 5 protocols × `raw`/`paced` = `600` rows, 100% delivered).
- `results/fairness_results.csv` (real `iperf3` TCP CUBIC on Condition 11, 1 Mbps `tc netem`, `sum_received`).
- `results/capture_tcp.pcap` & `results/capture_full.pcap` (real `tshark` captures on Condition 6).
- `results/secondary_lengths_summary.csv` (short/long Ollama traces, `n = 10`).

---

## 2-Minute Architecture Pitch (say from memory)
> "LLM chatbots stream tokens over TCP/SSE, so one dropped packet stalls every later token behind head-of-line blocking—and under Linux TCP CUBIC, bursty loss collapses `cwnd` to 1 MSS and triggers exponential RTO backoff. Eloquent fixes HOL blocking over UDP by repeating all unacknowledged tokens in every packet, but pays constant bandwidth overhead even on clean links. Our system combines Eloquent-style piggybacked redundancy with an Andes-style client playout buffer and pacer. Every 30 ms—and immediately on any gap—the receiver sends a 43-byte FEEDBACK packet carrying cumulative ACK, 64-bit SACK and sequence bitmaps, and its playout-buffer level in milliseconds. A 5-rule controller picks `k` (spec defaults: zero below 0.5% loss, `1 + ceil(1.5 × b)` under loss, halved above 400 ms buffer, doubled below 150 ms, never repeating ACKed tokens, capped at `k_max = 10` with a 120 kbps token-bucket rate limiter that sheds redundancy first). To be strictly fair, we evaluate **every protocol including TCP** in both `raw` and identical shared-`paced` (`0.8×`, `50 ms` pre-buffer) modes. In both our RFC 8312 TCP CUBIC simulator (`n = 30`) and **real Ubuntu Linux with `tc netem` (`n = 10`)**, TCP CUBIC still stalls `16.5–20.6%` on burst-8 loss even when paced, whereas our full paced protocol achieves **`0.00%` stall across all 6 tested Linux conditions** (`0.45%` in sim `#7`), cuts redundancy **2–3.6× versus Eloquent** (`0.00` vs `5.46` clean; `2.48` vs `8.86` at RTT 200 ms), and lets competing `iperf3` TCP CUBIC retain **97.7%** of its solo throughput."

---

## All 17 Viva Questions (PDF §11)

**1. What problem are you solving?**
LLM text streams token by token. Over TCP, one lost packet blocks every later token until it is retransmitted (head-of-line blocking), and under real Linux CUBIC bursty loss triggers congestion backoff, causing visible freezes followed by bursts. We reduce those freezes under loss while keeping redundancy bandwidth low.

**2. Why not just fix TCP?**
TCP guarantees strict in-order byte delivery, so head-of-line blocking is inherent to the transport contract. LLM tokens can carry explicit indices, so the application can deduplicate and reorder independently without blocking at the transport layer. (We also tested real Linux TCP BBR—it avoids CUBIC's worst backoffs, though it still stalled `1.58%` on `#7 paced` and `2.26%` with `899 ms` TTFT on `#11 paced`, with overlapping CIs against our protocol.)

**3. What does Eloquent do, and what is its weakness?**
Eloquent (Li et al., arXiv:2401.12961) runs over UDP and piggybacks unacknowledged tokens alongside each new token (up to 10 tokens per packet). Its own paper notes gains shrink when bursts are long and RTT is high because not all unacked tokens fit in one packet—and it always sends redundant copies even on clean links (measured identically in simulator and real Linux: **5.46** extra copies/token on Condition 1 clean, **8.86–8.94** at RTT 200 ms).

**4. What does Andes do?**
Andes (Liu et al., arXiv:2404.16283) defines a streaming QoE metric comparing actual vs ideal token consumption (`1 - S_delay / S_whole`) and introduces client-side token pacing. Andes targets serving/scheduling contention rather than packet-loss recovery.

**5. What is new in your work?**
A feedback-driven controller that sets redundancy `k` from forward-path loss rate `p`, mean burst length `b`, RTT, and the receiver's playout-buffer level, paired with a shared playout pacer and default-ON `120 kbps` token-bucket rate limiter. We do not claim to invent redundancy or pacing—our contribution is adapting redundancy to buffer state, isolating pacing via a shared pacer applied to **every** protocol (including TCP), and validating on real Linux `tc netem` sockets.

**6. How does your controller decide?**
Five rules from PDF §4.4 (`configs/spec_controller.json`):
1. Estimate forward loss `p`, burst length `b` (via a 64-bit `seq_recv_mask`, immune to lost ACKs), smoothed RTT (RFC 6298 with `NO_ECHO = 0xFFFFFFFF` guard on heartbeats so idle gaps never poison RTT), and receiver `buffer_ms`.
2. If `p < 0.005` (`loss_floor`), `k_loss = 0`; else `k_loss = 1 + ceil(1.5 * b)`.
3. Buffer scaling: if `buffer_ms > 400 ms`, halve `k`; if `buffer_ms < 150 ms`, double `k`; else keep `k_loss`.
4. Never repeat acknowledged or SACKed tokens (confirmed holes earliest-first, then most recent unacked tokens).
5. Cap `k` at `k_max = 10` (within the 10-token packet cap; disjoint tuning on seeds `1000..1009` also tested `k_max = 6` in `configs/tuned_controller.json`), plus a `120 kbps` token-bucket limiter that sheds proactive repeats first.

**7. Why does buffer level matter?**
It measures how close the user is to a stall. A full buffer absorbs a burst silently, so spending extra bandwidth there is wasted (buffer halving cuts Linux `#6` redundancy from `3.35` in `raw` to `2.11` in `paced`, and `#10` from `3.44` to `2.48`); an empty buffer means the very next loss causes a visible freeze.

**8. Why two loss models?**
Bernoulli drops packets independently (easy baseline). Real wireless/internet paths lose packets in bursts, which Gilbert-Elliott models with Good and Bad states (`P(B→G)=1/L`, `P(G→B)=p/(1-p)/L`). Bursts defeat fixed small redundancy (`Fixed k=4 raw` hits **12.03%** stall in sim and **6.09%** on Linux at RTT 200 ms; real Linux TCP CUBIC hits **26.2–33.2%** raw and **14.6–16.5%** paced on `#6–#7`).

**9. How do you know your simulator and emulator are right?**
Three layers of validation:
1. `netmodel.py` validated over 100,000 packets against configured loss/burst (`analysis/validation_netmodel.csv`/`.png`).
2. `72/72` unit, simulator, real-socket, and web-app tests pass.
3. **Real Linux `tc netem` validation (`results/linux_matrix_summary.csv`, `n=10`):** Both UDP redundancy (`#1`: Eloquent `5.46` vs `5.46`, Full `0.00` vs `0.00`; `#6`: Full paced `2.11` vs `2.51`; `#10`: Full paced `2.48` vs `2.67`) AND our RFC 8312 TCP CUBIC simulator stalls closely match real Linux kernel TCP CUBIC (every simulator TCP 95% CI overlaps the corresponding real Linux TCP CUBIC 95% CI, e.g., `#7 paced`: `20.62±13.10%` sim vs `16.52±15.06%` real Linux). Also captured real `.pcap` traces with `tshark` (`results/capture_tcp.pcap`: 2 TCP retransmissions, `21.97%` stall; `results/capture_full.pcap`: 431 UDP frames, `0.00%` stall).

**10. Why UDP and not QUIC?**
Raw UDP gives complete control over per-packet redundancy packing and wire format (16-byte DATA header, 3 bytes/token, 43-byte FEEDBACK). QUIC datagrams (RFC 9221) occupy the same unreliable-datagram class inside an encrypted, congestion-controlled connection and are natural future work.

**11. Is your Eloquent the real one?**
No—it is our faithful re-implementation from Li et al. (2024): newest token plus earliest unacknowledged tokens up to 10 per packet. We state this explicitly everywhere so the comparison tests the mechanism, not the authors' code.

**12. What were your results?**
- **Real Linux `tc netem` (`n = 10`, 100% delivery, `configs/spec_controller.json`):**
  - `full (paced)` achieved **`0.00 ± 0.00%` stall across all 6 conditions (`#1, #4, #6, #7, #10, #11`)**.
  - **#6 (GE 5% b=4):** `full raw` `0.00%` vs `tcp_cubic raw` **`26.17 ± 21.01%`** *(separated)*; `full paced` `0.00%` (`r=2.11`) vs `tcp_cubic paced` `14.60 ± 15.65%` *(CI touches 0 -> no clear difference at n=10)*, `eloquent paced` `0.00%` (`r=5.69`).
  - **#7 (GE 5% b=8):** `full paced` `0.00%` (`r=2.15`) vs `tcp_cubic paced` **`16.52 ± 15.06%`** *(separated)*, `tcp_bbr paced` `1.58 ± 2.43%` *(no clear difference)*, `eloquent paced` `0.00%` (`r=5.71`).
  - **#10 (RTT 200 ms):** `full paced` `0.00%` (`r=2.48`) vs `eloquent paced` `0.00%` (`r=8.86`, **3.6× higher redundancy**), `tcp_bbr paced` `3.33 ± 7.04%`, `fixed4 paced` `1.07 ± 1.65%`.
  - **#11 (1 Mbps bottleneck):** `full paced` `0.00%` (`r=2.34`, TTFT `131 ms`) vs `tcp_cubic paced` **`19.33 ± 18.45%`** *(separated)*, `tcp_bbr paced` `2.26 ± 3.68%` (TTFT `899 ms`), `fixed4 paced` `5.82 ± 6.89%`, `eloquent paced` `1.55 ± 2.92%` (`r=7.16`).
- **Simulator (`n = 30` held-out seeds `0..29`, RFC 8312 TCP CUBIC model):**
  - In `raw` mode, `full_k10` cleanly separates below TCP CUBIC on 6 conditions (`#3, #4, #6, #7, #8, #11`) — e.g., `#6`: `0.11±0.21%` vs `11.14±9.33%`; `#7`: `1.24±0.91%` vs `25.82±15.07%`.
  - In shared-`paced` mode, `full_k10 (paced)` cleanly separates below `TCP CUBIC (paced)` on `#6` (`0.00%` vs `8.24±7.77%`), `#7` (`0.45±0.84%` vs `20.62±13.10%`), `#8` (`0.00%` vs `8.75±8.54%`), and `#11` (`0.00%` vs `8.25±7.77%`), while redundancy savings vs Eloquent remain strongly separated everywhere (`r=0.00` vs `5.46` clean; `r=2.51` vs `5.73` `#6`; `r=2.67` vs `8.86` `#10`).

**13. Where does your protocol lose or not help?**
- **Clean links (`#1`):** nobody stalls anyway; Full saves overhead (`r=0.00` vs Eloquent `r=5.46`) rather than stall time.
- **Latency & TTFT tradeoff:** `0.8×` pacing with `50 ms` pre-buffer adds **+50 ms TTFT** (`107` vs `57 ms` clean in sim; `111` vs `60 ms` on Linux) and extends TTLT (`4.16 s` vs `3.30 s` clean), lowering raw-timeline QoE (`0.79–0.82`) while paced QoE stays `0.93–0.98`.
- **High RTT without pacing (`#10 raw`):** On Linux `#10 raw`, Eloquent (`0.98±1.02%`, `r=8.86`) beats `full raw` (`4.27±2.27%`, `r=3.44`) with separated CIs; adding pacing drops `full` to `0.00%` (`r=2.48`), proving both pieces work together.
- **Overlapping CIs:** Across simulator and Linux, `full (paced)` overlaps `eloquent (paced)` and real Linux `tcp_bbr (paced)` on stall ratio (**no clear difference** in stall, though `full` cuts Eloquent redundancy 2–3.6× and avoids BBR's `899 ms` TTFT on `#11`). On `#1–#5, #9, #10` paced, `full` and `TCP CUBIC` also overlap (*no clear difference*).

**14. Is it fair to TCP?**
Yes—verified directly with real **`iperf3` TCP CUBIC (`sum_received`) on a 1 Mbps `tc netem` bottleneck (Condition 11, 10 s, `results/fairness_results.csv`)**:
- **TCP CUBIC solo:** `0.856 Mbps`.
- **Competing with `full` (`120 kbps` token-bucket cap):** TCP CUBIC gets **`0.837 Mbps` (`97.7%` retained)**, UDP uses `0.028 Mbps`, `Jain = 0.5331`.
- **Competing with `eloquent`:** TCP CUBIC gets **`0.811 Mbps` (`94.7%` retained)**, UDP uses `0.053 Mbps`, `Jain = 0.5645`.
- Standard Jain's index (~0.53) reflects asymmetric demand (a single LLM stream only needs ~28 kbps on a 1 Mbps link), not starvation—TCP retains 97.7% of its solo throughput, and `full` enforces a `120 kbps` token-bucket cap that sheds redundancy first.

**15. Why 10+ trials, and what is a confidence interval?**
One random loss seed can be lucky. Running multiple trials (`n = 30` in simulator, `n = 10` on Linux) and reporting `mean ± t(0.975, n-1) · s / sqrt(n)` bounds where the true mean likely lies. Non-overlapping 95% CIs indicate a clear difference; whenever 95% CIs overlap, we explicitly state **"no clear difference"**.

**16. What are the limits?**
Small local models (`llama3.2:1b` ~86.6 tok/s, `qwen2.5:1.5b` ~98.7 tok/s—faster than 20–50 tok/s); `qwen2.5-1.5b_short_0.json` omitted due to cold-start outlier; emulated `netmodel`/`tc netem` on loopback rather than open internet; re-implemented Eloquent; rule-based controller; TCP in simulator is a SACK+RTO model without cwnd/CUBIC/BBR (addressed by running real Linux kernel CUBIC and BBR sockets).

**17. What would you do with another month?**
Replace repeated copies with XOR/Reed-Solomon parity FEC so a burst can be reconstructed with less overhead, implement over QUIC datagrams (RFC 9221) with congestion control, test on real cellular/Wi-Fi paths, and explore a learned controller in the spirit of Pensieve.

---

## Glossary Cheat Sheet (PDF §2)
- **HOL blocking:** Later bytes wait because an earlier TCP segment is missing.
- **Bernoulli vs Gilbert-Elliott:** Independent random drops vs bursty 2-state Good/Bad drops.
- **Redundancy window `k`:** Max older unacked tokens piggybacked in each DATA packet.
- **Shared playout buffer & pacer:** Holds contiguous tokens, pre-buffers `50 ms`, releases at `0.8 × trace_rate`—applied identically to every protocol in `paced` mode.
- **Stall ratio:** Excess display gap time (`gap > max(gen_gap, 200 ms)` by `> 10 ms`) divided by session display span.
- **TTLT:** Time to last token (`display_t[-1] - request_t`), showing the full latency cost of pacing.
- **Underrun ratio:** Time the paced buffer is empty when a token is due divided by session duration.
- **Andes QoE:** `1 - S_delay / S_whole` (1.0 = no delay vs ideal consumption timeline).
- **Ablation:** Turning off pacing (`redundancy_only` = `full_k10 raw`) or adaptation (`pacing_only` = `fixed4 paced`) to isolate each piece's contribution.
