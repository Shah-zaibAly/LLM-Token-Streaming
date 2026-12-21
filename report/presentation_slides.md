# Slide Deck: Buffer-Aware Adaptive Redundancy for LLM Token Streaming (EE353)

---

## Slide 1 — Title
**Buffer-Aware Adaptive Redundancy for LLM Token Streaming**
- Course: EE353 Computer Networks | Date: 21 Dec 2026
- Team: `[TEAM_FILL: Names & Roll Numbers]`
- Core claim tested: *Lower stall ratio than TCP CUBIC under bursty loss, with substantially lower overhead than Eloquent-style always-on redundancy, and fair to competing TCP.*

**Speaker notes:** Welcome; introduce the problem in one sentence—we want chatbot text to stream smoothly over lossy links without wasting bandwidth.

---

## Slide 2 — The Problem: Head-of-Line Blocking
- LLM chatbots stream 1 token at a time over **TCP + SSE**.
- One lost packet stalls **every later token** until retransmitted (≥ 1 RTT, often much longer under CUBIC backoff).
- User sees: *freeze → sudden burst of words* = **stall** (inter-token gap > `max(gen_gap, 200 ms)` by `> 10 ms`).
- Wireless/internet loss comes in **bursts** (Gilbert-Elliott), not just independent random drops.

**Speaker notes:** Explain HOL blocking with a quick example: token 10 drops, tokens 11–15 arrive safely but sit locked in TCP's receive buffer.

---

## Slide 3 — Related Work & Research Gap
- **Eloquent (Li et al., arXiv:2401.12961, 2024):** UDP + repeats unacked tokens in every packet (up to 10/pkt). *Gap:* always-on cost (`5.5–8.9` extra copies/token); degrades under long bursts & high RTT.
- **Andes (Liu et al., arXiv:2404.16283, 2024):** Client playout buffer + pacing + QoE metric (`1 - S_delay / S_whole`). *Gap:* built for serving contention, not packet loss.
- **Our idea:** Combine both—adapt `k` per packet from loss `p`, burst length `b`, RTT, and receiver buffer level, and evaluate **every protocol** with the **identical shared pacer** (`raw` and `paced`).

**Speaker notes:** Be explicit that our Eloquent baseline is our re-implementation from the paper, not the authors' code, and note that we fixed the proposal's citation metadata.

---

## Slide 4 — System Architecture & Wire Format
- Pure state machines (`src/sender.py`, `src/receiver.py`, `src/controller.py`, `src/pacer.py`, `src/packet.py`) shared identically by **both** virtual-time simulator and real Linux UDP socket driver (`src/realrun.py`).
- Binary wire format:
  - `DATA` (16 B hdr + 3 B/token): `session`, `seq`, `send_ts_ms`, `first_idx`, tokens.
  - `FEEDBACK` (43 B, every 30 ms + on gap): `cum_ack`, `highest_seen`, `buffer_ms`, `echo_ts_ms`, **64-bit SACK + seq masks**.
  - `DONE` (7 B): clean termination.
- Default-ON **120 kbps token-bucket rate limiter** drops proactive repeats first if bandwidth binds.

**Speaker notes:** Highlight why `seq_recv_mask` matters: forward loss/burst estimation stays accurate even when reverse-path FEEDBACK packets drop. Also mention our `NO_ECHO` heartbeat fix (`0xFFFFFFFF`) that prevented stale timestamps from poisoning SRTT/RTO.

---

## Slide 5 — The 5-Rule Adaptive Controller (Spec Defaults)
1. **Estimate:** forward loss `p`, mean burst `b`, smoothed RTT, `buffer_ms`.
2. **Loss rule:** `k_loss = 0` if `p < 0.5%`, else `1 + ceil(1.5 × b)`.
3. **Buffer rule:** `buffer > 400 ms` → halve `k`; `buffer < 150 ms` → double `k`.
4. **No wasted repeats:** never repeat ACKed/SACKed tokens; rescue confirmed holes first.
5. **Cap:** `k ≤ 10` (`configs/spec_controller.json`, `120 kbps` rate cap ON). Disjoint grid tuning on **seeds `1000..1009`** also identifies `k_max = 6` (`configs/tuned_controller.json`), both evaluated on **held-out seeds `0..29`**.

**Speaker notes:** Emphasize scientific hygiene—tuning seeds (`1000..1009`) are strictly disjoint from held-out evaluation seeds (`0..29`), and we report both spec `k_max=10` and `k_max=6`.

---

## Slide 6 — Experimental Setup (Simulator + Real Ubuntu Linux)
- **Real Ollama traces (`traces/`):** 17 files (`llama3.2:1b` ~86.6 tok/s, `qwen2.5:1.5b` ~98.7 tok/s; `qwen2.5-1.5b_short_0` excluded for cold start).
- **Simulator (`n = 30` held-out seeds `0..29`):** 11 conditions × 8 protocols × **both `raw` and shared-`paced` (`0.8×`, `50 ms` pre-buffer)** = `5,280` runs.
- **Real Ubuntu Linux `tc netem` (`n = 10` trials):** 6 key conditions (`#1, #4, #6, #7, #10, #11`) × 5 protocols (`tcp_cubic`, `tcp_bbr`, `eloquent`, `fixed4`, `full`) × **`raw` & `paced`** = `600` rows, 100% delivered.
- **Fairness & captures:** real `iperf3` TCP CUBIC on 1 Mbps `tc netem` (`#11`) + `tshark` `.pcap` captures on `#6`.
- **Verification:** `72/72` unit, simulator, real-socket, and web-dashboard tests pass. Simulated TCP models Linux TCP CUBIC (`IW10` `cwnd`, RFC 8312 backoff, SACK recovery, and `cwnd = 1 MSS` RTO collapse).

**Speaker notes:** Point out that evaluating TCP CUBIC with the exact same shared pacer ensures fair attribution of gains between transport redundancy and client pacing.

---

## Slide 7 — Simulator Results: Fair `Raw` vs Shared-`Paced` (`n = 30`)
- Figures: `results/fig_phase3_comparison.png` & `results/fig_burst_sweep.png`
- **Raw mode (no pacer):** `full_k10` cleanly separates below simulated `TCP CUBIC` on 6 conditions (`#3, #4, #6, #7, #8, #11`) — e.g., `#6`: **`0.11±0.21%`** vs **`11.14±9.33%`**; `#7`: **`1.24±0.91%`** vs **`25.82±15.07%`**.
- **Shared-Paced mode (both TCP CUBIC and UDP get `0.8×` pacer + `50 ms` pre-buffer):**
  - `full_k10 (paced)` still cleanly separates below `TCP CUBIC (paced)` on `#6` (`0.00%` vs `8.24±7.77%`), `#7` (`0.45±0.84%` vs `20.62±13.10%`), `#8` (`0.00%` vs `8.75±8.54%`), and `#11` (`0.00%` vs `8.25±7.77%`).
  - Redundancy savings vs Eloquent are **strongly separated** everywhere (`r=0.00` vs `5.46` clean; `r=2.51` vs `5.73` `#6`; `r=2.67` vs `8.86` `#10`), while stall CIs overlap vs `eloquent (paced)` (*no clear difference* in stall).

**Speaker notes:** Highlight that once we add realistic RFC 8312 CUBIC `cwnd` + RTO collapse to the simulator, simulator TCP closely matches real Linux kernel TCP CUBIC!

---

## Slide 8 — Real Linux `tc netem` Socket Results (`n = 10`, 100% Delivered)
- **UDP redundancy matches simulator closely:** `#1` Eloquent `5.46` vs `5.46`, Full `0.00` vs `0.00`; `#6` Full paced `2.11` vs `2.51`; `#10` Eloquent `8.86` vs `8.86`, Full paced `2.48` vs `2.67`.
- **Real Linux TCP CUBIC suffers severe stalls under bursty loss—even when paced!**
  - **#6 (GE 5% b=4):** `full [raw]` **`0.00%`** vs `tcp_cubic [raw]` **`26.17±21.01%`** *(separated)*; `full [paced]` **`0.00%`** (`r2.11`) vs `tcp_cubic [paced]` `14.60±15.65%` *(CI touches 0)*.
  - **#7 (GE 5% b=8):** `full [paced]` **`0.00%`** (`r2.15`) vs `tcp_cubic [paced]` **`16.52±15.06%`** *(separated)* and `tcp_cubic [raw]` `33.18±28.62%`.
  - **#11 (1 Mbps, GE b=4):** `full [paced]` **`0.00%`** (`r2.34`, TTFT `131 ms`) vs `tcp_cubic [paced]` **`19.33±18.45%`** *(separated)*, `fixed4 [paced]` `5.82±6.89%`, `eloquent [paced]` `1.55±2.92%` (`r7.16`).
  - **TCP BBR:** much smoother than CUBIC (`#7 paced`: `1.58±2.43%`, `#11 paced`: `2.26±3.68%` at `899 ms` TTFT); overlapping CIs with `full` *(no clear difference in stall ratio)*.
- **Zero stalls (`0.00±0.00%`) for `full [paced]` across all 6 Linux conditions!**

**Speaker notes:** Real Linux kernel experiments validate why cwnd/RTO backoff makes real TCP CUBIC stall far worse than a cwnd-free simulator predicts—even with identical client pacing!

---

## Slide 9 — Ablation & Dynamic `k(t)` Behavior
- Figures: `results/fig_ablation.png` & `results/fig_k_over_time.png` (`n = 30` held-out)
- **Ablation (`results/phase3_ablation.csv`, stall% | copies/tok):**
  - `Eloquent (raw)`: c6 `1.54% | r5.73`, c7 `5.14% | r6.37`, c10 `3.10% | r8.94`
  - `Redundancy only (full_k10 raw)`: c6 `0.11% | r3.27`, c7 `1.24% | r2.65`, c10 **`5.92% | r3.96`**
  - `Pacing only (fixed4 paced)`: c6 `0.70% | r3.99`, c7 `2.25% | r4.01`, c10 `4.10% | r3.99`
  - **`Full spec (full_k10 paced)`:** c6 **`0.00% | r2.51`**, c7 **`0.45% | r1.95`**, c10 **`1.81% | r2.67`** (`full_k6`: c7 `0.05% | r1.84`)
- On Linux `#10 raw`, Eloquent (`0.98%`) beats `full raw` (`4.27%`), while `full paced` hits **`0.00%`** at **3.6× lower redundancy** (`r2.48` vs `8.86`).
- `fig_k_over_time.png`: `k(t)` jumps on drop bursts, steps down when buffer exceeds `400 ms` and link clears.

**Speaker notes:** Both mechanisms are essential—redundancy alone exposes high-RTT bursts when `k` trims down; pacing alone pays constant `r=4` even on clean links.

---

## Slide 10 — Real `iperf3` Fairness & `tshark` Packet Captures
- **Real `iperf3` on Condition 11 (1 Mbps `tc netem`, GE 5% b=4, 10 s, `sum_received`):**
  - TCP CUBIC solo: **0.856 Mbps**
  - With `full` (`120 kbps` cap): TCP **0.837 Mbps (`97.7%` retained)**, UDP **0.028 Mbps**, Jain `0.533`.
  - With `eloquent`: TCP **0.811 Mbps (`94.7%` retained)**, UDP **0.053 Mbps**, Jain `0.565`.
- **`tshark` captures on Condition 6 (`llama3.2-1b_medium_0.json`):**
  - `results/capture_tcp.pcap`: TCP CUBIC stalled **21.97%** (`jitter 59 ms`, `85.0 B/tok`), **2 TCP retransmissions** (`Seq=1224, 1326`).
  - `results/capture_full.pcap`: Full UDP stalled **0.00%** (`r=1.90`, `68.2 B/tok`, `qoe_paced 0.978`), **431 UDP frames**.

**Speaker notes:** Explain why Jain's index is ~0.53 on a 1 Mbps link: a single LLM token stream only needs ~28 kbps, so competing TCP CUBIC keeps 97.7% of its solo throughput!

---

## Slide 11 — Honest Tradeoffs & Limitations
- **Pacing latency tradeoff:** `0.8×` pacing adds **+50 ms TTFT** (`107` vs `57 ms` clean in sim; `111` vs `60 ms` on Linux) and extends TTLT (`4.16 s` vs `3.30 s` clean), lowering raw-timeline QoE (`~0.79–0.82`) while paced QoE stays `0.93–0.98`.
- **Statistical honesty:**
  - Across both simulator and real Linux, `full (paced)` cleanly beats `TCP CUBIC (paced)` on bursty/bottleneck loss (`#6, #7, #8, #11` in sim; `#7, #11` on Linux), while overlapping `eloquent (paced)` and real Linux `tcp_bbr (paced)` on stall ratio (**no clear difference** in stall ratio; 2–3.6× redundancy savings vs Eloquent and lower 1 Mbps TTFT vs BBR).
- **Scope limits:** Simulated TCP models CUBIC+SACK+RTO (omits TLP/RACK and BBR); Eloquent-style is a re-implementation; traces come from small local models (~87–99 tok/s); `tc netem` is emulation, not open internet.

**Speaker notes:** Examiners respect honest boundaries and transparent CI reporting far more than overclaiming.

---

## Slide 12 — Conclusion & Future Work
- **Real Linux `tc netem` (`n=10`):** `full (paced)` achieves **`0.00±0.00%` stall across all 6 conditions**, cleanly outperforming real Linux TCP CUBIC on bursty/bottleneck links (`#7 paced`: `0%` vs `16.5%`; `#11 paced`: `0%` vs `19.3%`), cutting redundancy **2–3.6× vs Eloquent**, and letting competing `iperf3` TCP CUBIC retain **97.7%** throughput.
- **Interactive demo:** Offline Swiss Lab Report dashboard (`python3 app/server.py`, `http://127.0.0.1:8000`) with live side-by-side streaming, CSV/PNG exports, and controller sandbox.
- **Future work:** XOR/RS FEC parity recovery, QUIC datagrams (RFC 9221), real cellular/Wi-Fi trials, learned controller (Pensieve-style).
- **Questions?**

**Speaker notes:** Close cleanly and invite questions using `report/viva_notes.md`.
