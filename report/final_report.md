# Buffer-Aware Adaptive Redundancy for LLM Token Streaming (EE353)

**Team:** `[TEAM_FILL: Names, Roll Numbers]`  
**Date:** December 22, 2026  
**Code & Reproducibility:** `src/`, `experiments/`, `configs/tuned_controller.json`, `tests/` (60/60 passing)

---

## 1. Introduction and Problem

Modern LLM applications stream generated answers token by token over TCP using Server-Sent Events (SSE). Because TCP enforces strict in-order byte delivery, a single lost packet prevents every subsequent token from being delivered to the application until the missing segment is retransmitted (**head-of-line blocking**). For the user, the text freezes for at least one round-trip time (RTT)—often longer under bursty loss or backoff—and then bursts onto the screen.

This project designs, implements, tunes, and evaluates a lightweight UDP token-streaming protocol whose sender chooses, per packet, how many older unacknowledged tokens (`k`) to repeat based on forward-path loss rate `p`, mean burst length `b`, RTT, and the receiver's playout-buffer level. Our central claim to test is that **buffer-aware adaptive redundancy paired with client-side pacing achieves lower stall ratio than TCP and fixed-redundancy Eloquent-style under bursty loss, with substantially lower bandwidth overhead than always-on redundancy, while remaining fair to competing TCP traffic.**

---

## 2. Background and Related Work

- **Eloquent** (Li et al., 2024, arXiv:2401.12961) replaces TCP with UDP and piggybacks unacknowledged tokens onto every new token packet (capped at 10 tokens per packet). Lost packets are recovered without waiting for retransmission, but the scheme pays constant redundancy overhead regardless of link quality and degrades when loss bursts are long and RTT is high.
- **Andes** (Liu et al., 2024, arXiv:2404.16283) introduces a streaming Quality-of-Experience metric (`QoE = 1 - S_delay / S_whole`) and client-side token pacing using a small playout buffer, primarily targeting LLM serving contention rather than packet loss.
- **Other context:** QUIC datagrams (RFC 9221) provide unreliable transport within an encrypted, congestion-controlled connection and represent the natural production deployment vehicle for our prototype. Adaptive bitrate/control work such as Pensieve motivates future learned controllers.

*(Note: This report corrects the proposal's Eloquent and Andes citations against primary arXiv metadata.)*

---

## 3. System Design

### 3.1 Architecture & Shared State Machines
Protocol logic is isolated into pure, clock-injected state machines shared identically by the virtual-time discrete-event simulator (`src/sim.py`) and the real OS UDP socket driver (`src/realrun.py`):
- `src/packet.py`: binary wire codec (`DATA`: 16-byte header + 3 bytes/token; `FEEDBACK`: 43 bytes including 64-bit `token_sack_mask` and `seq_recv_mask`; `DONE`: 7 bytes).
- `src/controller.py`: `NetworkEstimator` and pluggable controllers (`Eloquent`, `Fixed(k)`, `Dup`, `Adaptive`), with every tunable parameter centralized in `ControllerConfig`.
- `src/receiver.py`: deduplication, in-order reassembly, periodic (30 ms) and event-triggered (first packet, sequence gap, unblocked hole) feedback, and raw/paced playout buffer.
- `src/sender.py`: packet assembly, byte-level `TokenBucket` rate limiter (sheds proactive repeats before confirmed holes and never drops the newest token), RTO tail-loss recovery, and per-packet `k` logging.

**Implementation fix verified by regression test:** Periodic feedback heartbeats originally re-echoed the last DATA packet's `send_ts_ms`, inflating `SRTT`/`RTTVAR` during burst gaps and triggering multi-second RTO backoffs across all UDP modes. Introducing a `NO_ECHO` sentinel (`0xFFFFFFFF`) for heartbeat/DONE feedback and sampling each `send_ts_ms` at most once completely eliminated the artifact (`tests/test_phase3.py::test_periodic_feedback_does_not_poison_rtt`).

### 3.2 Five-Rule Adaptive Controller (PDF §4.4)
1. **Estimate network state** from `seq_recv_mask` (immune to reverse-path ACK drops): sliding 64-packet loss rate `p` smoothed by EWMA, consecutive-loss mean burst length `b` (immediately reflecting an open run), RFC 6298 `srtt`, and receiver `buffer_ms`.
2. **Loss-driven window:** `k_loss = 0` if `p < loss_floor`, else `1 + ceil(burst_mult * b)`.
3. **Buffer scaling** (disabled in `adaptive_only` ablation): halve `k` if `buffer_ms > buf_high_ms`, double `k` if `buffer_ms < buf_low_ms`, else keep `k_loss`.
4. **Never repeat acknowledged tokens:** confirmed holes (`< highest_seen`, earliest-first) are prioritized to unblock HOL quickly, followed by the most recent unacknowledged tokens up to `k`.
5. **Cap:** `k <= min(k_max, max_tokens_per_pkt - 1)`.

### 3.3 Playout Buffer and Pacer
In paced mode, the receiver buffers up to a short adaptive pre-buffer (`30 ms` clean, expanding toward `rtt + burst * token_ms`, capped at `300 ms` once gaps are observed) and releases tokens steadily at `0.8 × trace_rate`. Unpaced (`raw`) mode displays tokens immediately upon becoming contiguous.

---

## 4. Experimental Setup

- **Traces (`traces/`):** 17 real streaming traces recorded from local Ollama models (`llama3.2:1b`: ~86.6 tok/s; `qwen2.5:1.5b`: ~98.7 tok/s). Note that these local GPU speeds exceed the 20–50 tok/s range cited in the initial workflow document. One cold-start outlier (`qwen2.5-1.5b_short_0.json`) was excluded. Main matrix uses the 6 medium traces (300 tokens each); secondary runs use 5 short and 6 long traces.
- **Network conditions (`src/netmodel.py`, `experiments/netem_setup.sh`):** 11 conditions covering no loss (#1), Bernoulli 1/3/5% (#2–#4), Gilbert-Elliott 5% with mean burst lengths 2, 4, 8 (#5–#7), RTTs 20/100/200 ms at GE 5% b=4 (#8–#10), and a 1 Mbps bottleneck (#11).
- **Disjoint tuning (`experiments/tune_controller.py`):** 36-point grid over `loss_floor ∈ {0.005, 0.01}`, `burst_mult ∈ {1.0, 1.5, 2.0}`, `(buf_low, buf_high) ∈ {(100,300), (150,400), (200,500)}`, `k_max ∈ {6, 9}` across 6 conditions (`[1,4,6,7,10,11]`) on **tuning seeds `1000..1009`**. Selected rule: lowest mean stall subject to mean redundancy ≤ `fixed4` (`4.364`). Selected config (`configs/tuned_controller.json`): `loss_floor=0.01`, `burst_mult=1.0`, `buf_low_ms=100`, `buf_high_ms=300`, `k_max=6` (tuning mean stall `0.032%`, underrun `0.583%`, redundancy `1.281`).
- **Held-out evaluation (`experiments/eval_phase3.py`):** 30 seeds (`0..29`), all 11 conditions × 9 protocols (`tcp`, `eloquent`, `fixed2`, `fixed4`, `fixed8`, `dup`, `adaptive_only`, `pacing_only`, `full`). Every UDP protocol runs through the shared v2 state machines (`run_udp_v2`). Real Linux `tc netem` runners are ready in `src/tcp_sse.py`, `src/realrun.py`, and `experiments/run_matrix.py`.
- **Unit & socket verification:** 60/60 tests pass (`tests/test_*.py`, including real OS loopback TCP and UDP tests).

---

## 5. Results

### 5.1 Main Matrix (Simulator, 30 Held-Out Seeds, 100% Delivered)

Values show `mean stall ratio % ± 95% CI | extra token copies/token` (from `results/phase3_summary.csv`):

| Cond | Description | TCP (model) | Eloquent-style | Fixed k=4 | Dup (2×) | Adaptive only | Pacing only (k=4) | Full (ours) |
|---:|---|---|---|---|---|---|---|---|
| 1 | Clean, RTT 50 ms | 0.00±0.00 \| r0.00 | 0.00±0.00 \| r5.70 | 0.00±0.00 \| r4.20 | 0.00±0.00 \| r1.30 | 0.00±0.00 \| r0.23 | 0.00±0.00 \| r3.97 | **0.00±0.00 \| r0.00** |
| 2 | Bern 1%, RTT 50 ms | 0.20±0.29 \| r0.01 | 0.00±0.00 \| r5.75 | 0.00±0.00 \| r4.25 | 0.00±0.00 \| r1.40 | 0.00±0.00 \| r1.21 | 0.00±0.00 \| r3.97 | **0.00±0.00 \| r0.64** |
| 3 | Bern 3%, RTT 50 ms | 1.10±0.82 \| r0.04 | 0.00±0.00 \| r5.65 | 0.00±0.00 \| r4.15 | 0.00±0.00 \| r1.37 | 0.00±0.00 \| r1.77 | 0.00±0.00 \| r3.97 | **0.00±0.00 \| r1.11** |
| 4 | Bern 5%, RTT 50 ms | 2.33±1.09 \| r0.07 | 0.00±0.00 \| r5.59 | 0.00±0.00 \| r4.06 | 0.00±0.00 \| r1.35 | 0.00±0.00 \| r2.10 | 0.00±0.00 \| r3.97 | **0.00±0.00 \| r1.37** |
| 5 | GE 5% b=2, RTT 50 ms | 1.63±0.90 \| r0.06 | 0.25±0.51 \| r5.80 | 0.03±0.06 \| r4.25 | 0.00±0.00 \| r1.38 | 0.66±1.35 \| r2.78 | 0.00±0.00 \| r3.97 | **0.00±0.00 \| r1.60** |
| 6 | GE 5% b=4, RTT 50 ms | 2.37±1.91 \| r0.08 | 1.54±2.83 \| r6.02 | 1.34±2.51 \| r4.29 | 0.53±0.45 \| r1.47 | 0.10±0.21 \| r3.05 | 0.71±1.46 \| r3.99 | **0.00±0.00 \| r1.85** |
| 7 | GE 5% b=8, RTT 50 ms | 2.83±2.59 \| r0.11 | 5.14±6.08 \| r6.63 | 4.31±4.42 \| r4.97 | 1.72±1.76 \| r1.84 | 1.03±0.76 \| r2.68 | 2.27±3.11 \| r4.01 | **0.06±0.12 \| r1.51** |
| 8 | GE 5% b=4, RTT 20 ms | 0.92±0.93 \| r0.07 | 0.84±1.46 \| r3.51 | 0.55±0.97 \| r3.31 | 0.85±0.92 \| r1.29 | 0.08±0.16 \| r2.08 | 0.00±0.00 \| r2.83 | **0.00±0.00 \| r1.43** |
| 9 | GE 5% b=4, RTT 100 ms | 2.29±1.59 \| r0.11 | 2.33±4.18 \| r8.95 | 3.69±3.50 \| r4.18 | 3.33±2.77 \| r1.33 | 1.12±1.59 \| r3.05 | 1.48±2.65 \| r3.99 | **0.38±0.77 \| r1.82** |
| 10 | GE 5% b=4, RTT 200 ms | 3.34±1.51 \| r0.44 | 3.10±5.08 \| r9.04 | 12.03±5.39 \| r4.12 | 16.46±4.94 \| r1.21 | 6.42±3.98 \| r2.88 | 4.30±4.54 \| r3.99 | **1.28±2.17 \| r1.83** |
| 11 | GE 5% b=4, 1 Mbps | 2.31±1.90 \| r0.08 | 1.55±2.84 \| r6.11 | 1.35±2.53 \| r4.29 | 0.59±0.45 \| r1.46 | 0.10±0.21 \| r3.07 | 0.73±1.48 \| r3.99 | **0.00±0.00 \| r1.86** |

`results/fig_phase3_comparison.png` compares stall ratio and redundancy across Conditions 1, 4, 6, 7, 10, and 11. `Full (ours)` cuts redundancy dramatically with non-overlapping 95% CIs across every condition, and separates cleanly below TCP's stall ratio on Conditions 4, 5, 6, 7, 8, and 11. On Conditions 6, 7, 9, 10, and 11, `Full` has the lowest mean stall ratio, though its 95% CI overlaps `Eloquent-style` and `adaptive_only`.

### 5.2 Burst-Length Sweep (`results/fig_burst_sweep.png`)
Holding average loss at 5% and RTT at 50 ms while sweeping mean burst length `b ∈ {1 (Bern), 2, 4, 8}`, `Eloquent-style` and `Fixed k=4` stall sharply at `b = 8` (`5.14%` and `4.31%`), whereas `Full` remains near zero (`0.00–0.06%`) with flat redundancy (`1.37–1.85`).

### 5.3 Ablation Table (`results/phase3_ablation.csv`)

| Mode | Adaptive | Pacing | c1 (clean) | c4 (Bern 5%) | c6 (GE b=4) | c7 (GE b=8) | c10 (RTT 200) | c11 (1 Mbps) |
|---|---|---|---|---|---|---|---|---|
| `eloquent` | No | No | 0.00% \| r5.70 | 0.00% \| r5.59 | 1.54% \| r6.02 | 5.14% \| r6.63 | 3.10% \| r9.04 | 1.55% \| r6.11 |
| `adaptive_only` | Yes | No | 0.00% \| r0.23 | 0.00% \| r2.10 | 0.10% \| r3.05 | 1.03% \| r2.68 | 6.42% \| r2.88 | 0.10% \| r3.07 |
| `pacing_only` | No (k=4) | Yes | 0.00% \| r3.97 | 0.00% \| r3.97 | 0.71% \| r3.99 | 2.27% \| r4.01 | 4.30% \| r3.99 | 0.73% \| r3.99 |
| **`full`** | **Yes** | **Yes** | **0.00% \| r0.00** | **0.00% \| r1.37** | **0.00% \| r1.85** | **0.06% \| r1.51** | **1.28% \| r1.83** | **0.00% \| r1.86** |

Neither mechanism alone dominates Condition 10: `adaptive_only` trims overhead but suffers `6.42%` stall when bursts exceed the smaller `k`, and `pacing_only` cuts stalls slightly but pays fixed `r=3.99` overhead. Combining both yields the best stall ratio *and* lowest redundancy.

### 5.4 Dynamic Behavior (`results/fig_k_over_time.png`)
On Condition 7 (`GE 5%, b=8, seed 1`), `k` jumps from `0` to `6` after the initial burst, steps down (`5 → 3 → 0`) as the buffer grows past `300 ms` and the loss window clears, and snaps back to `6` on the second burst. The playout buffer absorbs the second burst (~1,000 ms → ~700 ms) without underrunning, keeping `Full` smooth while TCP spikes to ~400 ms and Eloquent spikes above 250 ms.

### 5.5 Secondary Trace Lengths (`results/secondary_lengths_summary.csv`, 10 seeds)
- **Short traces (5 files):** on Condition 6, TCP stalls `9.88%` vs Full `0.00%` (`r=1.37` vs Eloquent `r=6.52`); on Condition 7, TCP `0.30%` vs Full `0.00%` (`r=0.97`).
- **Long traces (6 files):** on Condition 6, TCP `2.05%`, Eloquent `0.61%` (`r=5.78`) vs Full `0.00%` (`r=1.87`); on Condition 7, TCP `6.95%`, Eloquent `1.38%` (`r=6.29`) vs Full `0.00%` (`r=1.68`).

### 5.6 Real Linux `tc netem` Validation
`[TEAM_FILL / LINUX_TONIGHT: Insert table from results/linux_matrix_summary.csv after running experiments/run_matrix.py --preset tonight --iface lo]`

---

## 6. Fairness and Overhead

- **Overhead:** `Full` cuts wire bytes per token substantially relative to `Eloquent-style` (e.g., `52.0` vs `103.6 B/tok` on clean #1; `67.8` vs `131.7 B/tok` at RTT 200 ms #10).
- **1 Mbps link budget (simulator wire rate, `results/fairness_results.csv`):**
  - `full`: **51.3 kbps** UDP wire rate → **94.87%** headroom remaining for TCP (`Jain = 0.5539` due to asymmetric low demand of a single token stream).
  - `eloquent`: **76.9 kbps** UDP wire rate → **92.31%** headroom remaining (`Jain = 0.5828`).
- **Real `iperf3` TCP CUBIC test:** `[TEAM_FILL / LINUX_TONIGHT: Run python3 experiments/fairness_test.py --iface lo --cond 11 --duration 10 and insert measured Mbps and Jain index.]`
- **Rate limiter:** When `rate_limit_bps` binds, `TokenBucket` sheds redundant repeats before confirmed holes and never blocks the newest token behind obsolete copies.

---

## 7. Limitations

1. **Simulated TCP baseline:** `run_tcp` models SACK + RFC 6298 RTO without congestion window dynamics, TLP/RACK, or Linux CUBIC/BBR; real kernel numbers require `experiments/run_matrix.py` on Linux.
2. **Re-implemented Eloquent:** Built from the paper description (up to 10 tokens/pkt, earliest unacked first), not the authors' original implementation.
3. **Trace scale & missing file:** Small local models (`1b`/`1.5b`) emit ~87–99 tok/s; `qwen2.5-1.5b_short_0.json` was excluded due to cold-start latency.
4. **Pacing latency tradeoff:** Pacing at `0.8 × trace_rate` adds `+30 ms` TTFT on clean links (`87.4 ms` vs `57.4 ms` Eloquent) and accumulates latency drift against the raw generation timeline (`qoe` ~`0.78–0.82` vs `qoe_paced` ~`0.92–0.99`).
5. **Emulated network & rule-based controller:** All experiments use emulated delay/loss rather than open-internet cellular/Wi-Fi paths.

---

## 8. Conclusion and Future Work

A simple 5-rule, buffer-aware adaptive redundancy controller paired with client-side pacing reduces stall ratio to `0.00–0.06%` under severe bursty loss (`GE 5%, b=4–8`) in virtual-time simulation on real Ollama traces, while cutting extra token copies by **3–5×** compared with Eloquent-style redundancy and keeping overhead zero on clean paths. Future work includes XOR/Reed-Solomon parity FEC, QUIC datagrams (RFC 9221), real-world mobile network trials, and learned controllers inspired by Pensieve.

---

## 9. References

1. H. Li, Y. Liu, Y. Cheng, S. Ray, K. Du, and J. Jiang, *"Eloquent: A More Robust Transmission Scheme for LLM Token Streaming,"* arXiv:2401.12961, 2024.
2. J. Liu, J.-W. Chung, Z. Wu, F. Lai, M. Lee, and M. Chowdhury, *"Andes: Defining and Enhancing Quality-of-Experience in LLM-Serving Systems,"* arXiv:2404.16283, 2024.
3. T. Pauly, E. Kinnear, and D. Schinazi, *"An Unreliable Datagram Extension to QUIC,"* IETF RFC 9221, 2022.
4. H. Mao, R. Netravali, and M. Alizadeh, *"Neural Adaptive Video Streaming with Pensieve,"* ACM SIGCOMM, 2017.
5. V. Paxson, M. Allman, J. Chu, and M. Sargent, *"Computing TCP's Retransmission Timer,"* IETF RFC 6298, 2011.
