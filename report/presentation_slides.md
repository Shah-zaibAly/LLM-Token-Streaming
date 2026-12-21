# Slide Deck: Buffer-Aware Adaptive Redundancy for LLM Token Streaming (EE353)

---

## Slide 1: Title
**Buffer-Aware Adaptive Redundancy for LLM Token Streaming**
- Course: EE353 Computer Networks | Date: Dec 21, 2026
- Team: [Names and Roll Numbers]
- Goal: Lower stall ratio than TCP CUBIC under bursty loss, use less bandwidth than always-on Eloquent-style redundancy, and stay fair to competing TCP.

**Notes:** Introduce the problem briefly: keeping streamed LLM text smooth on lossy links without wasting bandwidth.

---

## Slide 2: The Problem (Head-of-Line Blocking)
- LLM chatbots stream text one token at a time over **TCP + SSE**.
- Dropping one packet stalls every later token until retransmission (at least 1 RTT, and seconds if CUBIC hits RTO backoff).
- User sees a freeze followed by a burst of tokens. We define a **stall** as a display gap exceeding `max(gen_gap, 200 ms)` by more than `10 ms`.
- Real wireless/internet loss often happens in **bursts** (Gilbert-Elliott), not just isolated drops.

**Notes:** Quick example: token 10 drops, tokens 11-15 arrive fine but sit locked inside TCP's receive buffer.

---

## Slide 3: Related Work and Gap
- **Eloquent (Li et al., arXiv:2401.12961, 2024):** UDP + repeats unacked tokens in every packet (up to 10/pkt). Always pays `5.5-8.9` extra copies/token even on clean links, and weakens under long bursts and high RTT.
- **Andes (Liu et al., arXiv:2404.16283, 2024):** Client playout buffer, steady token pacing, and streaming QoE (`1 - S_delay / S_whole`). Targets server contention rather than packet loss.
- **Our approach:** Combine both. Adapt `k` per packet from loss `p`, burst length `b`, RTT, and receiver buffer level, and test every protocol with the same shared pacer (`raw` and `paced`).

**Notes:** Mention up front that our Eloquent baseline is our re-implementation from the paper, not the authors' code.

---

## Slide 4: Architecture and Wire Format
- Pure state machines (`src/sender.py`, `src/receiver.py`, `src/controller.py`, `src/pacer.py`, `src/packet.py`) shared by both the simulator and the Linux UDP driver (`src/realrun.py`).
- Binary packets:
  - `DATA` (16 B header + 3 B/token): `session`, `seq`, `send_ts_ms`, `first_idx`, tokens.
  - `FEEDBACK` (43 B, every 30 ms and on gap): `cum_ack`, `highest_seen`, `buffer_ms`, `echo_ts_ms`, 64-bit SACK + packet seq masks.
  - `DONE` (7 B): clean session end.
- Default `120 kbps` token-bucket rate limiter drops proactive repeats first if bandwidth binds.

**Notes:** `seq_recv_mask` keeps forward loss/burst estimates accurate even if reverse-path ACKs drop. Also mention the `NO_ECHO` (`0xFFFFFFFF`) fix on heartbeat packets so idle gaps do not inflate SRTT/RTO.

---

## Slide 5: Five-Rule Adaptive Controller
1. **Estimate:** forward loss `p`, mean burst `b`, smoothed RTT, and `buffer_ms`.
2. **Loss rule:** `k_loss = 0` if `p < 0.5%`, else `1 + ceil(1.5 * b)`.
3. **Buffer rule:** `buffer > 400 ms` -> halve `k`; `buffer < 150 ms` -> double `k`.
4. **No wasted repeats:** never repeat ACKed/SACKed tokens; pack confirmed holes earliest-first.
5. **Cap:** `k <= 10` (`configs/spec_controller.json`, `120 kbps` cap ON). Disjoint grid search on seeds `1000..1009` also selected `k_max = 6` (`configs/tuned_controller.json`); both are tested on held-out seeds `0..29`.

**Notes:** Tuning seeds (`1000..1009`) never overlap evaluation seeds (`0..29`).

---

## Slide 6: Experimental Setup
- **Ollama traces (`traces/`):** 17 real traces (`llama3.2:1b` ~86.6 tok/s, `qwen2.5:1.5b` ~98.7 tok/s; `qwen2.5-1.5b_short_0` excluded for cold start).
- **Simulator (`n = 30`, seeds `0..29`):** 11 conditions x 8 protocols x `raw` and shared-`paced` (`0.8x`, `50 ms` pre-buffer) = 5,280 runs. TCP uses our RFC 8312 CUBIC + SACK + RTO model.
- **Real Ubuntu Linux (`tc netem`, `n = 10`):** 6 conditions (`#1, #4, #6, #7, #10, #11`) x 5 protocols (`tcp_cubic`, `tcp_bbr`, `eloquent`, `fixed4`, `full`) x `raw` and `paced` = 600 rows, 100% delivered.
- **Fairness and captures:** real `iperf3` TCP CUBIC on 1 Mbps `tc netem` (#11) + `tshark` captures on #6.
- **Tests:** 72/72 automated tests pass.

**Notes:** Running TCP with the identical pacer makes sure pacing gains are not unfairly credited only to our UDP protocol.

---

## Slide 7: Simulator Results (`n = 30`, Held-Out Seeds)
- Figures: `results/fig_phase3_comparison.png` and `results/fig_burst_sweep.png`.
- **Raw mode:** `full_k10` beats simulated TCP CUBIC (non-overlapping 95% CIs) on 6 conditions (#3, #4, #6, #7, #8, #11). On #6: `0.11±0.21%` vs `11.14±9.33%`; on #7: `1.24±0.91%` vs `25.82±15.07%`.
- **Shared-paced mode:** `full_k10 (paced)` still separates below `TCP CUBIC (paced)` on #6 (`0.00%` vs `8.24±7.77%`), #7 (`0.45±0.84%` vs `20.62±13.10%`), #8 (`0.00%` vs `8.75±8.54%`), and #11 (`0.00%` vs `8.25±7.77%`).
- **Redundancy vs Eloquent:** separated everywhere (`r=0.00` vs `5.46` clean; `r=2.51` vs `5.73` on #6; `r=2.67` vs `8.86` on #10). Stall CIs overlap `eloquent (paced)` (no clear difference in stall).

**Notes:** Adding RFC 8312 CUBIC `cwnd` and RTO collapse to the simulator brought it right in line with real Linux CUBIC.

---

## Slide 8: Real Linux `tc netem` Results (`n = 10`, 100% Delivered)
- **Simulator agreement:** UDP redundancy matches closely (`#1` Eloquent `5.46` vs `5.46`, Full `0.00` vs `0.00`; `#6` Full paced `2.11` vs `2.51`; `#10` Eloquent `8.86` vs `8.86`, Full paced `2.48` vs `2.67`), and all simulator TCP CUBIC 95% CIs overlap real Linux CUBIC CIs.
- **Linux paced results (`full` = `0.00±0.00%` stall on all 6 conditions):**
  - **#6 (GE 5% b=4):** `full raw` `0.00%` vs `tcp_cubic raw` `26.17±21.01%` (separated); `full paced` `0.00%` (`r2.11`) vs `tcp_cubic paced` `14.60±15.65%` (CI touches 0 at `n=10`).
  - **#7 (GE 5% b=8):** `full paced` `0.00%` (`r2.15`) vs `tcp_cubic paced` `16.52±15.06%` (separated) and `tcp_cubic raw` `33.18±28.62%`.
  - **#11 (1 Mbps, GE b=4):** `full paced` `0.00%` (`r2.34`, TTFT `131 ms`) vs `tcp_cubic paced` `19.33±18.45%` (separated), `fixed4` `5.82±6.89%`, `eloquent` `1.55±2.92%` (`r7.16`).
  - **TCP BBR:** smoother than CUBIC (`#7 paced` `1.58±2.43%`, `#11 paced` `2.26±3.68%` at `899 ms` TTFT); CIs overlap `full` (no clear difference in stall).

**Notes:** Even when real Linux TCP CUBIC gets the same playout pacer, bursty loss still pushes it to 14.6-19.3% stall, while Full stays at 0.00%.

---

## Slide 9: Ablation and `k(t)` Dynamics
- Figures: `results/fig_ablation.png` and `results/fig_k_over_time.png` (`n = 30`).
- **Ablation (`results/phase3_ablation.csv`, stall% | copies/tok):**
  - `Eloquent (raw)`: c6 `1.54% | r5.73`, c7 `5.14% | r6.37`, c10 `3.10% | r8.94`
  - `Redundancy only (full_k10 raw)`: c6 `0.11% | r3.27`, c7 `1.24% | r2.65`, c10 `5.92% | r3.96`
  - `Pacing only (fixed4 paced)`: c6 `0.70% | r3.99`, c7 `2.25% | r4.01`, c10 `4.10% | r3.99`
  - `Full spec (full_k10 paced)`: c6 `0.00% | r2.51`, c7 `0.45% | r1.95`, c10 `1.81% | r2.67` (`full_k6`: c7 `0.05% | r1.84`)
- On Linux #10 raw, Eloquent (`0.98%`) beats `full raw` (`4.27%`), while `full paced` reaches `0.00%` at 3.6x less redundancy (`r2.48` vs `8.86`).
- `fig_k_over_time.png` shows `k(t)` spiking on packet drops and stepping down once the buffer exceeds `400 ms`.

**Notes:** Both parts matter: redundancy alone leaves high-RTT bursts exposed, while pacing alone pays constant `r=4` on clean links.

---

## Slide 10: Real `iperf3` Fairness and `tshark` Captures
- **`iperf3` TCP CUBIC on Condition 11 (1 Mbps `tc netem`, GE 5% b=4, 10 s, `sum_received`):**
  - TCP CUBIC solo: `0.856 Mbps`
  - With `full` (120 kbps cap): TCP `0.837 Mbps` (`97.7%` retained), UDP `0.028 Mbps`, Jain `0.533`.
  - With `eloquent`: TCP `0.811 Mbps` (`94.7%` retained), UDP `0.053 Mbps`, Jain `0.565`.
- **`tshark` captures on Condition 6 (`llama3.2-1b_medium_0.json`):**
  - `results/capture_tcp.pcap`: TCP CUBIC stalled `21.97%` (`jitter 59 ms`, `85.0 B/tok`), 2 TCP retransmissions (`Seq=1224, 1326`).
  - `results/capture_full.pcap`: Full UDP stalled `0.00%` (`r=1.90`, `68.2 B/tok`, `qoe_paced 0.978`), 431 UDP frames.

**Notes:** Jain's index is ~0.53 simply because one LLM stream only needs ~28 kbps on a 1 Mbps link; TCP keeps 97.7% of its solo throughput.

---

## Slide 11: Tradeoffs and Limitations
- **Pacing latency cost:** `0.8x` pacing with a `50 ms` pre-buffer adds `+50 ms` TTFT (`107` vs `57 ms` clean in sim; `111` vs `60 ms` on Linux) and extends TTLT (`4.16 s` vs `3.30 s` clean), lowering raw QoE (`0.79-0.82`) while paced QoE stays `0.93-0.98`.
- **Overlapping CIs:** `full (paced)` separates below `TCP CUBIC (paced)` on bursty/bottleneck loss (#6, #7, #8, #11 in sim; #7, #11 on Linux), but overlaps `eloquent (paced)` and real Linux `tcp_bbr (paced)` on stall ratio (no clear difference in stall; main gains are 2-3.6x lower redundancy vs Eloquent and lower 1 Mbps TTFT vs BBR).
- **Scope limits:** Simulator TCP omits TLP/RACK and BBR; Eloquent-style is our re-implementation; local models emit ~87-99 tok/s; `tc netem` is loopback emulation rather than live cellular/Wi-Fi.

**Notes:** State the overlapping CIs and TTFT tradeoff clearly before Q&A.

---

## Slide 12: Conclusion and Future Work
- On real Linux `tc netem` (`n=10`), `full (paced)` achieved `0.00±0.00%` stall across all 6 conditions, beat real Linux TCP CUBIC on bursty and bottleneck links (#7 paced: `0%` vs `16.5%`; #11 paced: `0%` vs `19.3%`), cut redundancy 2-3.6x vs Eloquent, and kept 97.7% of competing `iperf3` TCP CUBIC throughput.
- Live demo available via `python3 app/server.py` (`http://127.0.0.1:8000`) using Condition `#6`, seed `13`.
- Future work: XOR/RS parity FEC, QUIC datagrams (RFC 9221), real mobile network tests, learned controllers.

**Notes:** Move into live demo (`#6, seed 13`) and questions.
