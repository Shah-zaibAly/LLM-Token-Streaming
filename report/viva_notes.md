# Viva Preparation Notes — Buffer-Aware Adaptive Redundancy for LLM Token Streaming (EE353)

All simulator numbers below come directly from `results/phase3_summary.csv` (30 held-out seeds `0..29`, disjoint from tuning seeds `1000..1009`), `results/phase3_ablation.csv`, `results/secondary_lengths_summary.csv`, and `results/fairness_results.csv` on real Ollama traces (`llama3.2:1b` at ~86.6 tok/s, `qwen2.5:1.5b` at ~98.7 tok/s). Slots marked **`[LINUX_TONIGHT]`** should be filled if Musa runs `run_matrix.py` / `fairness_test.py` tonight.

---

## 2-Minute Architecture Pitch (say from memory)
> "LLM chatbots stream tokens over TCP/SSE, so one dropped packet stalls every later token behind head-of-line blocking. Eloquent fixes that over UDP by repeating all unacknowledged tokens in every packet, which wastes bandwidth on clean links and degrades when bursts are long or RTT is high. Our system combines Eloquent-style piggybacked redundancy with an Andes-style client playout buffer and pacer. Every 30 ms—and immediately on any detected gap—the receiver sends a FEEDBACK packet carrying cumulative ACK, 64-bit SACK/sequence bitmaps, and its current buffer level in milliseconds. A 5-rule controller picks `k` (capped at `k_max = 6` tuned on disjoint seeds `1000..1009`): zero when loss is below 1%, burst-scaled when loss rises, halved above 300 ms of buffer, doubled below 100 ms, and never repeating acknowledged tokens. A token-bucket rate limiter drops redundancy first if bandwidth binds. On 30 held-out seeds with real Ollama traces, our full protocol achieves **0.00%** stall under GE 5% burst 4 (vs TCP model `2.37%`, Eloquent `1.54%`) and **0.06%** under burst 8 (vs Eloquent `5.14%`), while using **3–5× less redundancy** than Eloquent (`r=1.83` vs `r=9.04` at RTT 200 ms; `r=0.00` vs `r=5.70` clean)."

---

## All 17 Viva Questions (PDF §11)

**1. What problem are you solving?**
LLM text streams token by token. Over TCP, one lost packet blocks every later token until it is retransmitted (head-of-line blocking), so the user sees a freeze followed by a burst. We reduce those freezes under packet loss while keeping redundancy bandwidth low.

**2. Why not just fix TCP?**
TCP guarantees strict in-order byte delivery, so head-of-line blocking is inherent to the transport contract. LLM tokens can carry explicit indices, so the application can deduplicate and reorder independently without blocking at the transport layer.

**3. What does Eloquent do, and what is its weakness?**
Eloquent (Li et al., arXiv:2401.12961) runs over UDP and piggybacks unacknowledged tokens alongside each new token (up to 10 tokens per packet). Its own paper notes gains shrink when bursts are long and RTT is high because not all unacked tokens fit in one packet—and it always sends redundant copies even on clean links (our runs: **5.70** extra copies/token on Condition 1 clean, **9.04** at RTT 200 ms).

**4. What does Andes do?**
Andes (Liu et al., arXiv:2404.16283) defines a streaming QoE metric comparing actual vs ideal token consumption (`1 - S_delay / S_whole`) and introduces client-side token pacing. Andes targets serving/scheduling contention rather than packet-loss recovery.

**5. What is new in your work?**
A feedback-driven controller that sets redundancy `k` from forward-path loss rate `p`, mean burst length `b`, RTT, and the receiver's playout-buffer level, paired with buffer-aware pacing and a token-bucket rate limiter. We do not claim to invent redundancy or pacing—our contribution is adapting redundancy to buffer state and quantifying the tradeoff via ablation.

**6. How does your controller decide?**
Five rules from PDF §4.4 (all thresholds in `configs/tuned_controller.json`, tuned on seeds `1000..1009`):
1. Estimate forward loss `p`, burst length `b` (via a 64-bit `seq_recv_mask`, immune to lost ACKs), smoothed RTT (RFC 6298 with `NO_ECHO` guard on heartbeats so idle gaps never poison RTT), and receiver `buffer_ms`.
2. If `p < 0.01` (`loss_floor`), `k_loss = 0`; else `k_loss = 1 + ceil(1.0 * b)`.
3. Buffer scaling: if `buffer_ms > 300 ms`, halve `k`; if `buffer_ms < 100 ms`, double `k`; else keep `k`.
4. Never repeat acknowledged or SACKed tokens (only confirmed holes + unacked recent tokens).
5. Cap `k` at `k_max = 6` (max 7 tokens/pkt tuned, within the 10-token Eloquent cap).

**7. Why does buffer level matter?**
It measures how close the user is to a stall. A full buffer absorbs a burst silently, so spending extra bandwidth there is wasted; an empty buffer means the very next loss causes a visible freeze.

**8. Why two loss models?**
Bernoulli drops packets independently (easy baseline). Real wireless/internet paths lose packets in bursts, which Gilbert-Elliott models with Good and Bad states (`P(B→G)=1/L`, `P(G→B)=p/(1-p)/L`). Bursts defeat naive small redundancy (`Fixed k=4` hits **12.03%** stall at RTT 200 ms vs **1.28%** for Full).

**9. How do you know your emulator is right?**
We validated `netmodel.py` over 100,000 packets against configured loss rate and burst length (`analysis/validation_netmodel.csv`/`.png`), verified 60 unit + real-socket tests pass, and built `realrun.py` / `tcp_sse.py` reusing the exact same `Sender`/`Receiver`/`packet.py` state machines for Linux `tc netem` validation. `[LINUX_TONIGHT: insert simulator vs tc netem agreement numbers here.]`

**10. Why UDP and not QUIC?**
Raw UDP gives complete control over per-packet redundancy packing and wire format (16-byte DATA header, 3 bytes/token, 43-byte FEEDBACK). QUIC datagrams (RFC 9221) occupy the same unreliable-datagram class inside an encrypted, congestion-controlled connection and are natural future work.

**11. Is your Eloquent the real one?**
No—it is our faithful re-implementation from Li et al. (2024): newest token plus earliest unacknowledged tokens up to 10 per packet. We state this explicitly everywhere so the comparison tests the mechanism, not the authors' code.

**12. What were your results?**
On real Ollama medium traces (30 held-out seeds, 100% delivery):
- **Condition 6 (GE 5%, burst 4, RTT 50 ms):** stall ratio was **2.37 ± 1.91%** for TCP (model), **1.54 ± 2.83%** for Eloquent-style (`r=6.02`), **1.34 ± 2.51%** for Fixed k=4 (`r=4.29`), and **0.00 ± 0.00%** for Full (`r=1.85`).
- **Condition 7 (GE 5%, burst 8, RTT 50 ms):** TCP **2.83 ± 2.59%**, Eloquent **5.14 ± 6.08%** (`r=6.63`), Fixed k=4 **4.31 ± 4.42%** (`r=4.97`), Adaptive-only **1.03 ± 0.76%** (`r=2.68`), Pacing-only **2.27 ± 3.11%** (`r=4.01`), Full **0.06 ± 0.12%** (`r=1.51`).
- **Condition 1 (clean):** Full sends **0.00** extra copies/token vs Eloquent's **5.70** and Fixed k=4's **4.20**.
- **Condition 10 (RTT 200 ms):** Full **1.28 ± 2.17%** (`r=1.83`) vs Eloquent **3.10 ± 5.08%** (`r=9.04`) and Fixed k=4 **12.03 ± 5.39%** (`r=4.12`).

**13. Where does your protocol lose or not help?**
- **Very low/no loss (Cond 1):** nobody stalls anyway; Full saves overhead (`r=0.00` vs `r=5.70`) rather than stall time.
- **Latency & TTFT tradeoff:** pacing at `0.8 × trace_rate` adds **+30 ms TTFT** on clean links (`87.4 ms` vs `57.4 ms` for Eloquent) and causes raw-timeline QoE drift (**0.78–0.82** vs **0.999** unpaced), though paced QoE stays **0.92–0.99**.
- **Overlapping CIs:** on Conditions 6, 7, 9, 10, 11, Full has the lowest mean stall ratio, but its 95% CI overlaps Eloquent-style and Adaptive-only—so we report those honestly as lower mean with overlapping CIs, not proven separation.
- **At high RTT without pacing (`adaptive_only`, Cond 10):** `6.42 ± 3.98%` stall vs Eloquent `3.10 ± 5.08%`, showing that **both** adaptation and pacing are needed together.

**14. Is it fair to TCP?**
From simulator wire-rate measurements on a 1 Mbps bottleneck (Condition 11), Full uses **51.3 kbps** (leaving **94.9%** headroom for TCP; Eloquent uses **76.9 kbps**, leaving **92.3%**). Because an LLM token stream has far lower demand than a 1 Mbps link, raw Jain's index is **0.55** (Full) vs **0.58** (Eloquent)—reflecting asymmetric demand, not starvation. Full also enforces a token-bucket rate limiter that sheds redundancy first. `[LINUX_TONIGHT: insert real iperf3 TCP CUBIC solo / with-Full / with-Eloquent Mbps and Jain index.]`

**15. Why 10+ trials, and what is a confidence interval?**
One random loss seed can be lucky. Running multiple seeds (30 in simulator, 10 planned on Linux) and reporting `mean ± t(0.975, n-1) · s / sqrt(n)` bounds where the true mean likely lies. Non-overlapping 95% CIs indicate a clear difference; overlapping CIs mean the data do not conclusively separate them.

**16. What are the limits?**
Small local models (`llama3.2:1b`, `qwen2.5:1.5b`, faster than 20–50 tok/s at ~87–99 tok/s); `qwen2.5-1.5b_short_0.json` omitted due to cold-start outlier; emulated `netmodel`/`tc netem` rather than open internet; re-implemented Eloquent; rule-based controller; TCP in simulator is a SACK+RTO model (no cwnd/CUBIC/BBR).

**17. What would you do with another month?**
Replace repeated copies with XOR/Reed-Solomon parity FEC so a burst can be reconstructed with less overhead, implement over QUIC datagrams (RFC 9221) with congestion control, test on real cellular/Wi-Fi paths, and explore a learned controller in the spirit of Pensieve.

---

## Glossary Cheat Sheet (PDF §2)
- **HOL blocking:** Later bytes wait because an earlier TCP segment is missing.
- **Bernoulli vs Gilbert-Elliott:** Independent random drops vs bursty 2-state Good/Bad drops.
- **Redundancy window `k`:** Max older unacked tokens piggybacked in each DATA packet.
- **Playout buffer & pacer:** Holds contiguous tokens, starts after a short pre-buffer, releases at `0.8 × trace_rate`.
- **Stall ratio:** Excess display gap time (`> 200 ms`, subtracting LLM's own generation pause) divided by session duration.
- **Underrun ratio:** Time the paced buffer is empty when a token is due divided by session duration.
- **Andes QoE:** `1 - S_delay / S_whole` (1.0 = no delay vs ideal consumption timeline).
- **Ablation:** Turning off pacing (`adaptive_only`) or adaptation (`pacing_only`) to isolate each piece's contribution.

---

## Copy-Paste Commands for Musa Tonight (Ubuntu)
```bash
cd LLM-Token-Streaming-main
sudo -v

# 1) Tonight's real Linux validation (~25-30 min, resumable!)
python3 experiments/run_matrix.py --preset tonight --iface lo

# 2) Real iperf3 fairness test (~40 s)
python3 experiments/fairness_test.py --iface lo --cond 11 --duration 10

# 3) Wireshark/tshark captures (~15 s)
sudo bash experiments/capture_wireshark.sh lo
```
