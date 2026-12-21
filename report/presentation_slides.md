# Slide Deck: Buffer-Aware Adaptive Redundancy for LLM Token Streaming (EE353)

---

## Slide 1 — Title
**Buffer-Aware Adaptive Redundancy for LLM Token Streaming**
- Course: EE353 Computer Networks | Date: 22 Dec 2026
- Team: `[TEAM_FILL: Names & Roll Numbers]`
- Core claim tested: *Lower stall ratio than TCP and Eloquent-style under bursty loss, with lower overhead than always-on redundancy, and fair to competing TCP.*

**Speaker notes:** Welcome; introduce the problem in one sentence—we want chatbot text to stream smoothly over lossy links without wasting bandwidth.

---

## Slide 2 — The Problem: Head-of-Line Blocking
- LLM chatbots stream 1 token at a time over **TCP + SSE**.
- One lost packet stalls **every later token** until retransmitted (≥ 1 RTT, often longer).
- User sees: *freeze → sudden burst of words* = **stall** (gap > 200 ms).
- Loss isn't always independent—wireless/internet loss comes in **bursts** (Gilbert-Elliott).

**Speaker notes:** Explain HOL blocking with a quick example: token 10 drops, tokens 11–15 arrive safely but sit locked in TCP's receive buffer.

---

## Slide 3 — Related Work & Research Gap
- **Eloquent (Li et al., arXiv:2401.12961, 2024):** UDP + repeats unacked tokens in every packet (up to 10/pkt). *Gap:* always-on cost; weakens under long bursts & high RTT.
- **Andes (Liu et al., arXiv:2404.16283, 2024):** Client playout buffer + pacing + QoE metric (`1 - S_delay / S_whole`). *Gap:* built for serving contention, not packet loss.
- **Our idea:** Combine both and adapt `k` packet-by-packet using loss `p`, burst length `b`, RTT, and receiver buffer level.

**Speaker notes:** Be explicit that our Eloquent baseline is our re-implementation from the paper, not the authors' code, and note that we fixed the proposal's citation metadata.

---

## Slide 4 — System Architecture & Wire Format
- Pure state machines (`src/sender.py`, `src/receiver.py`, `src/controller.py`, `src/packet.py`) shared by **both** virtual-time simulator and real OS UDP socket driver (`src/realrun.py`).
- Binary wire format:
  - `DATA` (16 B hdr + 3 B/token): `session`, `seq`, `send_ts_ms`, `first_idx`, tokens.
  - `FEEDBACK` (43 B, every 30 ms + on gap): `cum_ack`, `highest_seen`, `buffer_ms`, `echo_ts_ms`, **64-bit SACK + seq masks**.
  - `DONE` (7 B): clean termination.
- Token-bucket rate limiter drops **redundancy first** if bandwidth binds.

**Speaker notes:** Highlight why `seq_recv_mask` matters: forward loss/burst estimation stays accurate even when reverse-path FEEDBACK packets are dropped. Also mention our `NO_ECHO` heartbeat fix that prevented stale timestamps from poisoning SRTT/RTO.

---

## Slide 5 — The 5-Rule Adaptive Controller
1. **Estimate:** forward loss `p`, mean burst `b`, smoothed RTT, `buffer_ms`.
2. **Loss rule:** `k_loss = 0` if `p < 1.0%`, else `1 + ceil(1.0 × b)`.
3. **Buffer rule:** `buffer > 300 ms` → halve `k`; `buffer < 100 ms` → double `k`.
4. **No wasted repeats:** never repeat ACKed/SACKed tokens; rescue confirmed holes first.
5. **Cap:** `k ≤ 6` (tuned on **disjoint seeds `1000..1009`**; budget ≤ `fixed4` redundancy).

**Speaker notes:** Emphasize scientific hygiene—tuning seeds (`1000..1009`) are completely separate from held-out evaluation seeds (`0..29`). Default PDF rules started at `0.5%`, `1.5×`, `150/400 ms`, `k_max=9`; tuning selected tighter `1.0%`, `1.0×`, `100/300 ms`, `k_max=6` (mean tuning stall `0.032%`, red `1.281`).

---

## Slide 6 — Experimental Setup
- **Real Ollama traces (`traces/`):** 17 files (`llama3.2:1b` ~86.6 tok/s, `qwen2.5:1.5b` ~98.7 tok/s; short/medium/long; `qwen2.5-1.5b_short_0` excluded for cold start).
- **11 network conditions** (Bernoulli 1–5%, GE 5% bursts 2/4/8, RTT 20–200 ms, 1 Mbps bottleneck).
- **9 protocols:** TCP+SSE (model), Eloquent-style, Fixed `k=2,4,8`, Packet dup (2×), Adaptive-only, Pacing-only (`k=4`), Full (ours).
- **Metrics:** stall ratio (>200 ms, subtracting LLM pause), underrun ratio, TTFT, jitter, redundancy, Andes QoE (`qoe` & `qoe_paced`).
- **Verification:** 60/60 unit + real OS loopback socket tests pass.

**Speaker notes:** Note that local GPU models emit 87–99 tok/s (faster than the proposal's 20–50 tok/s estimate). We state this transparently.

---

## Slide 7 — Main Results: Stall Ratio vs Redundancy
- Figure: `results/fig_phase3_comparison.png` & `results/fig_burst_sweep.png`
- Held-out simulator, 30 seeds, 100% delivery across all runs:
  - **Clean (#1):** Full `0.00%` stall / **r0.00** vs Eloquent `0.00%` / **r5.70**.
  - **Bern 5% (#4):** Full `0.00%` / **r1.37** vs TCP `2.33±1.09%` / r0.07.
  - **GE 5% b=4 (#6):** Full **`0.00%`** / **r1.85** vs TCP `2.37±1.91%`, Eloquent `1.54±2.83%` / r6.02.
  - **GE 5% b=8 (#7):** Full **`0.06±0.12%`** / **r1.51** vs Eloquent `5.14±6.08%` / r6.63, Fixed4 `4.31±4.42%` / r4.97.
  - **RTT 200 ms (#10):** Full **`1.28±2.17%`** / **r1.83** vs Eloquent `3.10±5.08%` / **r9.04**, Fixed4 `12.03±5.39%` / r4.12.

**Speaker notes:** Point out where 95% CIs do **not** overlap (Full cuts redundancy 3–5× everywhere; beats TCP model on #4, #5, #6, #7, #8, #11) and where they **do** overlap (stall ratio vs Eloquent/adaptive_only on #6–#11).

---

## Slide 8 — Ablation Study: Why Both Pieces Matter
- Table from `results/phase3_ablation.csv` (stall% | extra copies/token):
  - `eloquent` (No / No): c6 `1.54% | r6.02`, c7 `5.14% | r6.63`, c10 `3.10% | r9.04`
  - `adaptive_only` (Yes / No): c6 `0.10% | r3.05`, c7 `1.03% | r2.68`, c10 **`6.42% | r2.88`**
  - `pacing_only` (No / Yes): c6 `0.71% | r3.99`, c7 `2.27% | r4.01`, c10 `4.30% | r3.99`
  - **`full` (Yes / Yes):** c6 **`0.00% | r1.85`**, c7 **`0.06% | r1.51`**, c10 **`1.28% | r1.83`**
- Adaptation cuts bandwidth by half on clean/lossy links; pacing absorbs residual burst jitter.

**Speaker notes:** Highlight `adaptive_only` at RTT 200 ms (`6.42%` stall)—without the playout buffer, cutting `k` below Eloquent's 9 leaves bursts exposed. Combining both gives the lowest stall **and** lowest redundancy!

---

## Slide 9 — Controller in Action (`k` Over Time)
- Figure: `results/fig_k_over_time.png` (Condition 7: GE 5% burst 8, RTT 50 ms, seed 1)
- **Top:** `k` jumps `0 → 6` right after a burst, steps down (`5 → 3 → 0`) when the link clears, and jumps back to `6` when burst #2 arrives.
- **Middle:** Playout buffer absorbs burst #2 (~1,000 → ~700 ms) with zero underrun.
- **Bottom:** TCP spikes to ~400 ms and Eloquent spikes past 250 ms; Full stays smooth.

**Speaker notes:** This is the single best slide to show *how* the mechanism works—not just averages.

---

## Slide 10 — Secondary Lengths & Fairness
- **Short & long traces (`secondary_lengths_summary.csv`, 10 seeds):**
  - Short c6: TCP `9.88%` vs Full **`0.00%`** (`r1.37` vs Eloquent `r6.52`).
  - Long c7: TCP `6.95%`, Eloquent `1.38%` (`r6.29`) vs Full **`0.00%`** (`r1.68`).
- **1 Mbps link budget (`fairness_results.csv`, sim wire rate):**
  - Full: **51.3 kbps** (TCP headroom **94.9%**, Jain `0.55`).
  - Eloquent: **76.9 kbps** (TCP headroom **92.3%**, Jain `0.58`).
  - `[LINUX_TONIGHT: Replace/add real iperf3 TCP CUBIC fairness numbers if run.]`

**Speaker notes:** Explain *why* Jain's index is ~0.55 on a 1 Mbps link: a single LLM token stream only *wants* ~50 kbps, so TCP happily keeps ~95% of the link!

---

## Slide 11 — Honest Tradeoffs & Limitations
- **Pacing latency tradeoff:** `0.8 × trace_rate` adds **+30 ms TTFT** on clean links (`87.4` vs `57.4 ms`) and drifts raw-timeline QoE (`0.78–0.82` vs `qoe_paced` `0.92–0.99`).
- **Statistical caution:** 95% CIs overlap on stall ratio vs Eloquent on `#6, #7, #9, #10, #11`.
- **Scope limits:** TCP in sim is a SACK+RTO model (no cwnd/CUBIC/BBR); Linux `realrun.py` / `tcp_sse.py` / `run_matrix.py` are implemented and verified on loopback (`[LINUX_TONIGHT: report live tc netem runs if completed]`); small local models; emulated paths, not open internet.

**Speaker notes:** Examiners respect honest boundaries far more than overclaiming.

---

## Slide 12 — Conclusion & Future Work
- Adaptive buffer-aware redundancy cuts overhead **3–5× vs Eloquent** (0.00 vs 5.70 clean; 1.83 vs 9.04 at RTT 200 ms) while achieving **0.00–0.06%** stall at burst lengths 4–8 (vs 2.37–2.83% TCP model).
- Ablation confirms **both** loss/buffer adaptation and pacing contribute.
- **Future work:** XOR/RS FEC parity recovery, QUIC datagrams (RFC 9221), real cellular/Wi-Fi tests, learned controller (Pensieve-style).
- **Questions?**

**Speaker notes:** Close cleanly and invite questions using `report/viva_notes.md`.
