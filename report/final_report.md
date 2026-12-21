# Buffer-Aware Adaptive Redundancy for LLM Token Streaming (EE353)

**Team:** `[TEAM_FILL: Names, Roll Numbers]`  
**Date:** December 21, 2026  
**Code & Reproducibility:** `src/`, `experiments/`, `configs/spec_controller.json`, `configs/tuned_controller.json`, `app/`, `tests/` (`72/72` passing)

---

## 1. Introduction and Problem

Modern LLM applications stream generated answers token by token over TCP using Server-Sent Events (SSE). Because TCP enforces strict in-order byte delivery, a single lost packet prevents every subsequent token from being delivered to the application until the missing segment is retransmitted (**head-of-line blocking**). For the user, text freezes for at least one round-trip time (RTT)—and much longer under bursty loss or CUBIC congestion-window backoff—and then bursts onto the screen.

This project designs, implements, tunes, and evaluates a lightweight UDP token-streaming protocol whose sender chooses, per packet, how many older unacknowledged tokens (`k`) to repeat based on forward-path loss rate `p`, mean burst length `b`, RTT, and the receiver's playout-buffer level, paired with a shared client-side playout pacer. Our central claim to test is that **buffer-aware adaptive redundancy paired with client-side pacing reduces stalls under bursty loss relative to TCP CUBIC, cuts redundancy overhead substantially relative to always-on Eloquent-style repetition, and remains fair to competing TCP traffic.**

---

## 2. Background and Related Work

- **Eloquent** (Li et al., 2024, arXiv:2401.12961) replaces TCP with UDP and piggybacks unacknowledged tokens onto every new token packet (capped at 10 tokens per packet). Lost packets are recovered without waiting for retransmission, but the scheme pays constant redundancy overhead regardless of link quality and degrades when loss bursts are long and RTT is high.
- **Andes** (Liu et al., 2024, arXiv:2404.16283) introduces a streaming Quality-of-Experience metric (`QoE = 1 - S_delay / S_whole`) and client-side token pacing using a small playout buffer, primarily targeting LLM serving contention rather than packet loss.
- **Other context:** QUIC datagrams (RFC 9221) provide unreliable transport within an encrypted, congestion-controlled connection and represent the natural production deployment vehicle for our prototype. Adaptive bitrate/control work such as Pensieve motivates future learned controllers.

*(Note: This report corrects the proposal's Eloquent and Andes citations against primary arXiv metadata.)*

---

## 3. System Design

### 3.1 Architecture & Shared State Machines
Protocol logic is isolated into pure, clock-injected state machines shared identically by the virtual-time discrete-event simulator (`src/sim.py`) and the real Linux OS UDP socket driver (`src/realrun.py`):
- `src/packet.py`: binary wire codec (`DATA`: 16-byte header + 3 bytes/token; `FEEDBACK`: 43 bytes including 64-bit `token_sack_mask` and `seq_recv_mask`; `DONE`: 7 bytes).
- `src/controller.py`: `NetworkEstimator` and pluggable controllers (`Eloquent`, `Fixed(k)`, `Dup`, `Adaptive`), with all parameters centralized in `ControllerConfig` and disjoint seed sets (`TUNING_SEEDS = 1000..1009`, `EVAL_SEEDS = 0..29`).
- `src/pacer.py`: shared `pace_timeline()` playout buffer and pacer (`0.8 × trace_rate`, `50 ms` pre-buffer) applied identically to **every** protocol (including TCP) in `paced` mode so protocol comparisons separate transport effects from pacing effects.
- `src/receiver.py`: deduplication, in-order reassembly, periodic (`30 ms`) and event-triggered (first packet, sequence gap, unblocked hole) feedback, and raw/paced playout.
- `src/sender.py`: packet assembly, byte-level `TokenBucket` rate limiter (`120 kbps` default ON in `configs/spec_controller.json`, shedding proactive repeats before confirmed holes and never dropping the newest token), RTO tail-loss recovery, and per-packet `k` logging.
- `src/metrics.py`: single-source-of-truth `STALL_DEFINITION` (gap exceeding `max(gen_gap_i, 200 ms)` by `> 10 ms`, divided by display span), `ttlt_s` (time to last token), `ci95_overlap()`, and `compute_paced_metrics()`.

**Implementation fix verified by regression test:** Periodic feedback heartbeats originally re-echoed the last DATA packet's `send_ts_ms`, inflating `SRTT`/`RTTVAR` during burst gaps and triggering multi-second RTO backoffs across UDP modes. Introducing a `NO_ECHO` sentinel (`0xFFFFFFFF`) for heartbeat/DONE feedback and sampling each `send_ts_ms` at most once completely eliminated the artifact (`tests/test_phase3.py::test_periodic_feedback_does_not_poison_rtt`).

### 3.2 Five-Rule Adaptive Controller (PDF §4.4)
Spec defaults (`configs/spec_controller.json`, `k_max=10`):
1. **Estimate network state** from `seq_recv_mask` (immune to reverse-path ACK drops): sliding 64-packet loss rate `p` smoothed by EWMA, consecutive-loss mean burst length `b` (immediately reflecting an open run), RFC 6298 `srtt`, and receiver `buffer_ms`.
2. **Loss-driven window:** `k_loss = 0` if `p < 0.005` (`loss_floor`), else `1 + ceil(1.5 × b)` (`burst_mult`).
3. **Buffer scaling** (disabled in `raw` / `redundancy_only` ablation): halve `k` if `buffer_ms > 400 ms` (`buf_high_ms`), double `k` if `buffer_ms < 150 ms` (`buf_low_ms`), else keep `k_loss`.
4. **Never repeat acknowledged tokens:** confirmed holes (`< highest_seen`, earliest-first) are prioritized to unblock HOL quickly, followed by the most recent unacknowledged tokens up to `k`.
5. **Cap:** `k <= min(k_max, max_tokens_per_pkt - 1)` (`k_max = 10` spec; `k_max = 6` in `configs/tuned_controller.json`), plus `120 kbps` `TokenBucket` rate cap ON by default.

### 3.3 Shared Playout Buffer and Pacer
In `paced` mode, **every** protocol (TCP, Eloquent, Fixed, Dup, and Full) holds token 0 for `prebuf_ms = 50 ms` and releases subsequent tokens steadily at `0.8 × trace_rate`. In `raw` mode, every protocol displays tokens immediately upon becoming contiguous.

---

## 4. Experimental Setup

- **Traces (`traces/`):** 17 real streaming traces recorded from local Ollama models (`llama3.2:1b`: ~86.6 tok/s; `qwen2.5:1.5b`: ~98.7 tok/s). Note that these local GPU speeds exceed the 20–50 tok/s range cited in the initial workflow document. One cold-start outlier (`qwen2.5-1.5b_short_0.json`) was excluded. Main matrices use the 6 medium traces (300 tokens each); secondary runs use 5 short and 6 long traces.
- **Network conditions (`src/netmodel.py`, `experiments/netem_setup.sh`):** 11 conditions covering no loss (#1), Bernoulli 1/3/5% (#2–#4), Gilbert-Elliott 5% with mean burst lengths 2, 4, 8 (#5–#7), RTTs 20/100/200 ms at GE 5% b=4 (#8–#10), and a 1 Mbps bottleneck (#11).
- **Disjoint tuning (`experiments/tune_controller.py`):** 36-point grid over `loss_floor ∈ {0.005, 0.01}`, `burst_mult ∈ {1.0, 1.5, 2.0}`, `(buf_low, buf_high) ∈ {(100,300), (150,400), (200,500)}`, `k_max ∈ {6, 10}` with `rate_limit_bps = 120 kbps` across 6 conditions (`[1,4,6,7,10,11]`) on **tuning seeds `1000..1009`** (`results/tuning_grid.csv`). Selected tuned config (`configs/tuned_controller.json`): `loss_floor=0.01`, `burst_mult=1.0`, `buf_low_ms=100`, `buf_high_ms=300`, `k_max=6` (mean tuning stall `0.018%`, underrun `0.471%`, redundancy `1.266`, `0` shed packets). Both spec (`full_k10`) and tuned-cap (`full_k6`) are evaluated on held-out seeds.
- **Held-out simulator evaluation (`experiments/eval_phase3.py`):** `n = 30` held-out seeds (`0..29`), all 11 conditions × 8 protocols (`tcp`, `eloquent`, `fixed2`, `fixed4`, `fixed8`, `dup`, `full_k10`, `full_k6`) × **both `raw` and `paced` modes** (`5,280` runs, 100% delivered).
- **Real Linux `tc netem` socket evaluation (`experiments/run_matrix.py`):** Ubuntu Linux (`Python 3.12.3`, kernel `tcp_cubic` and `tcp_bbr` loaded via `modprobe tcp_bbr`) on `lo` with `tc netem`, `n = 10` trials × 6 key conditions (`[1, 4, 6, 7, 10, 11]`) × 5 protocols (`tcp_cubic`, `tcp_bbr`, `eloquent`, `fixed4`, `full` using `configs/spec_controller.json`) × **both `raw` and `paced` modes** (`600` rows, 100% delivered).
- **Real `iperf3` fairness & `tshark` packet captures:** `experiments/fairness_test.py` (`iperf3` TCP CUBIC `sum_received` on Condition 11, 1 Mbps `tc netem`) and `experiments/capture_wireshark.sh` (`tshark` on Condition 6).
- **Automated verification:** `72/72` unit, simulator, real-socket, and web-dashboard tests pass (`python3 -m unittest discover -s tests -v`). Simulated TCP in `src/sim.py::run_tcp` models Linux TCP CUBIC (`IW10` byte-based `cwnd`, RFC 8312 CUBIC growth + `0.7×` loss backoff, RFC 6675 SACK recovery, and RFC 5681 `cwnd = 1 MSS` RTO collapse with `tcp_collapse_retrans` and exponential backoff).

---

## 5. Results

### 5.1 Main Matrix — Virtual-Time Simulator (`n = 30` Held-Out Seeds `0..29`, 100% Delivered)

Values show `mean stall ratio % ± 95% CI | extra copies/token` from `results/phase3_summary.csv` (TCP uses our RFC 8312 CUBIC + SACK + RTO model).

#### A. Raw Display Mode (No Playout Pacer)

| Cond | Description | TCP CUBIC (sim, raw) | Eloquent-style (raw) | Fixed k=4 (raw) | Dup 2× (raw) | Full `k_max=10` (raw) | Full `k_max=6` (raw) |
|---:|---|---|---|---|---|---|---|
| 1 | Clean, RTT 50 ms | 0.00±0.00 \| r0.00 | 0.00±0.00 \| r5.46 | 0.00±0.00 \| r3.97 | 0.00±0.00 \| r1.00 | **0.00±0.00 \| r0.00** | 0.00±0.00 \| r0.00 |
| 2 | Bern 1%, RTT 50 ms | 0.26±0.27 \| r0.01 | 0.00±0.00 \| r5.47 | 0.00±0.00 \| r3.97 | 0.00±0.00 \| r1.06 | **0.00±0.00 \| r1.45** | 0.00±0.00 \| r1.45 |
| 3 | Bern 3%, RTT 50 ms | 0.62±0.39 \| r0.03 | 0.00±0.00 \| r5.48 | 0.00±0.00 \| r3.97 | 0.00±0.00 \| r1.23 | **0.00±0.00 \| r2.37** | 0.00±0.00 \| r2.37 |
| 4 | Bern 5%, RTT 50 ms | 1.56±0.84 \| r0.06 | 0.00±0.00 \| r5.49 | 0.00±0.00 \| r3.97 | 0.00±0.00 \| r1.28 | **0.00±0.00 \| r2.77** | 0.00±0.00 \| r2.77 |
| 5 | GE 5% b=2, RTT 50 ms | 2.78±3.29 \| r0.05 | 0.25±0.51 \| r5.67 | 0.03±0.06 \| r4.05 | 0.00±0.00 \| r1.27 | **1.19±2.43 \| r3.29** | 1.19±2.43 \| r3.27 |
| 6 | GE 5% b=4, RTT 50 ms | 11.14±9.33 \| r0.10 | 1.54±2.83 \| r5.73 | 1.34±2.51 \| r3.99 | 0.53±0.45 \| r1.25 | **0.11±0.21 \| r3.27** | 0.11±0.21 \| r3.13 |
| 7 | GE 5% b=8, RTT 50 ms | 25.82±15.07 \| r0.25 | 5.14±6.08 \| r6.37 | 4.31±4.42 \| r4.65 | 1.72±1.76 \| r1.49 | **1.24±0.91 \| r2.65** | 1.04±0.76 \| r2.64 |
| 8 | GE 5% b=4, RTT 20 ms | 10.17±9.85 \| r0.10 | 0.84±1.46 \| r3.12 | 0.55±0.97 \| r2.91 | 0.85±0.92 \| r1.07 | **0.08±0.16 \| r1.91** | 0.08±0.16 \| r1.89 |
| 9 | GE 5% b=4, RTT 100 ms | 4.61±5.23 \| r0.10 | 2.33±4.18 \| r8.80 | 3.69±3.50 \| r3.99 | 3.33±2.77 \| r1.20 | **1.33±1.98 \| r4.06** | 1.32±1.97 \| r3.26 |
| 10 | GE 5% b=4, RTT 200 ms | 10.28±5.04 \| r0.19 | 3.10±5.08 \| r8.94 | 12.03±5.39 \| r3.99 | 16.46±4.94 \| r1.13 | **5.92±3.99 \| r3.96** | 6.13±3.98 \| r3.15 |
| 11 | GE 5% b=4, 1 Mbps | 11.05±9.35 \| r0.09 | 1.55±2.84 \| r5.82 | 1.35±2.53 \| r3.99 | 0.59±0.45 \| r1.23 | **0.12±0.22 \| r3.35** | 0.12±0.21 \| r3.20 |

In **raw mode**, `full_k10` separates cleanly below simulated `TCP CUBIC` (non-overlapping 95% CIs) on 6 conditions: **#3** (`0.00%` vs `0.62±0.39%`), **#4** (`0.00%` vs `1.56±0.84%`), **#6** (`0.11±0.21%` vs `11.14±9.33%`), **#7** (`1.24±0.91%` vs `25.82±15.07%`), **#8** (`0.08±0.16%` vs `10.17±9.85%`), and **#11** (`0.12±0.22%` vs `11.05±9.35%`). On `#5, #9, #10` vs TCP and across `#1–#11` vs `eloquent`/`fixed4`, stall CIs overlap (*no clear difference* in stall ratio), while redundancy is cut with non-overlapping CIs versus `eloquent` across every condition (`r=0.00` vs `5.46` clean; `r=3.27` vs `5.73` on `#6`; `r=3.96` vs `8.94` on `#10`).

#### B. Shared-Paced Mode (Identical `0.8×` Pacer + `50 ms` Pre-Buffer Applied to Every Protocol)

| Cond | Description | TCP CUBIC (sim, paced) | Eloquent (paced) | Fixed k=4 (paced) | Dup 2× (paced) | Full `k_max=10` (paced) | Full `k_max=6` (paced) |
|---:|---|---|---|---|---|---|---|
| 1 | Clean, RTT 50 ms | 0.00±0.00 \| r0.00 | 0.00±0.00 \| r5.46 | 0.00±0.00 \| r3.97 | 0.00±0.00 \| r1.00 | **0.00±0.00 \| r0.00** | 0.00±0.00 \| r0.00 |
| 2 | Bern 1%, RTT 50 ms | 0.00±0.00 \| r0.01 | 0.00±0.00 \| r5.47 | 0.00±0.00 \| r3.97 | 0.00±0.00 \| r1.06 | **0.00±0.00 \| r0.93** | 0.00±0.00 \| r0.93 |
| 3 | Bern 3%, RTT 50 ms | 0.00±0.00 \| r0.03 | 0.00±0.00 \| r5.48 | 0.00±0.00 \| r3.97 | 0.00±0.00 \| r1.23 | **0.00±0.00 \| r1.60** | 0.00±0.00 \| r1.60 |
| 4 | Bern 5%, RTT 50 ms | 0.05±0.08 \| r0.06 | 0.00±0.00 \| r5.49 | 0.00±0.00 \| r3.97 | 0.00±0.00 \| r1.28 | **0.00±0.00 \| r1.92** | 0.00±0.00 \| r1.92 |
| 5 | GE 5% b=2, RTT 50 ms | 1.10±2.25 \| r0.05 | 0.00±0.00 \| r5.62 | 0.00±0.00 \| r3.97 | 0.00±0.00 \| r1.26 | **0.00±0.00 \| r2.32** | 0.00±0.00 \| r2.29 |
| 6 | GE 5% b=4, RTT 50 ms | 8.24±7.77 \| r0.10 | 0.90±1.84 \| r5.73 | 0.70±1.44 \| r3.99 | 0.00±0.00 \| r1.23 | **0.00±0.00 \| r2.51** | 0.00±0.00 \| r2.43 |
| 7 | GE 5% b=8, RTT 50 ms | 20.62±13.10 \| r0.25 | 3.34±5.43 \| r5.88 | 2.25±3.10 \| r4.01 | 0.13±0.27 \| r1.18 | **0.45±0.84 \| r1.95** | 0.05±0.09 \| r1.84 |
| 8 | GE 5% b=4, RTT 20 ms | 8.75±8.54 \| r0.10 | 0.06±0.12 \| r3.12 | 0.00±0.00 \| r2.83 | 0.00±0.00 \| r1.07 | **0.00±0.00 \| r1.69** | 0.00±0.00 \| r1.68 |
| 9 | GE 5% b=4, RTT 100 ms | 2.78±4.12 \| r0.10 | 1.73±3.55 \| r8.80 | 1.41±2.64 \| r3.99 | 1.15±1.82 \| r1.19 | **0.37±0.76 \| r2.79** | 0.37±0.76 \| r2.45 |
| 10 | GE 5% b=4, RTT 200 ms | 2.32±3.83 \| r0.19 | 2.28±4.67 \| r8.86 | 4.10±4.55 \| r3.99 | 5.83±4.21 \| r1.13 | **1.81±3.41 \| r2.67** | 1.81±3.41 \| r2.39 |
| 11 | GE 5% b=4, 1 Mbps | 8.25±7.77 \| r0.09 | 0.91±1.86 \| r5.82 | 0.72±1.47 \| r3.99 | 0.00±0.00 \| r1.23 | **0.00±0.00 \| r2.53** | 0.00±0.00 \| r2.45 |

**Simulator takeaway (`results/fig_phase3_comparison.png`):** Even when simulated `TCP CUBIC` receives the exact same `0.8×` playout pacer (`50 ms` pre-buffer), `full_k10 (paced)` cleanly separates below `TCP CUBIC (paced)` (non-overlapping 95% CIs) on **4 bursty-loss conditions**: **#6** (`0.00%` vs `8.24±7.77%`), **#7** (`0.45±0.84%` vs `20.62±13.10%`), **#8** (`0.00%` vs `8.75±8.54%`), and **#11** (`0.00%` vs `8.25±7.77%`). On `#1–#5, #9, #10` vs TCP and across all conditions vs `eloquent (paced)`, stall CIs overlap (*no clear difference* in stall ratio), while `full_k10 (paced)` cuts redundancy **2–3.5× vs `eloquent`** with non-overlapping CIs everywhere (`0.00` vs `5.46` clean; `2.51` vs `5.73` on `#6`; `1.95` vs `5.88` on `#7`; `2.67` vs `8.86` on `#10`).

### 5.2 Burst-Length Sweep (`results/fig_burst_sweep.png`)
Holding average loss at 5% and RTT at 50 ms across `b ∈ {1 (Bern), 2, 4, 8}`, `TCP CUBIC (paced)` climbs from `0.05%` (`b=1`) to `20.62±13.10%` (`b=8`), and `eloquent (raw)` / `fixed4 (raw)` reach `5.14±6.08%` and `4.31±4.42%` at `b=8`, whereas `full_k10 (paced)` stays at `0.00–0.45%` (`full_k6`: `0.00–0.05%`) with bounded redundancy (`1.92–2.51`).

### 5.3 Ablation Study (`results/phase3_ablation.csv`, `results/fig_ablation.png`, `n = 30`)

| Mode | Adaptive | Pacing | c1 (clean) | c4 (Bern 5%) | c6 (GE b=4) | c7 (GE b=8) | c10 (RTT 200) | c11 (1 Mbps) |
|---|---|---|---|---|---|---|---|---|
| Eloquent-style (`raw`) | No | No | 0.00±0.00% \| r5.46 | 0.00±0.00% \| r5.49 | 1.54±2.83% \| r5.73 | 5.14±6.08% \| r6.37 | 3.10±5.08% \| r8.94 | 1.55±2.84% \| r5.82 |
| Redundancy only (`full_k10 raw`) | Yes (`k≤10`) | No | 0.00±0.00% \| r0.00 | 0.00±0.00% \| r2.77 | 0.11±0.21% \| r3.27 | 1.24±0.91% \| r2.65 | 5.92±3.99% \| r3.96 | 0.12±0.22% \| r3.35 |
| Pacing only (`fixed4 paced`) | No (`k=4`) | Yes | 0.00±0.00% \| r3.97 | 0.00±0.00% \| r3.97 | 0.70±1.44% \| r3.99 | 2.25±3.10% \| r4.01 | 4.10±4.55% \| r3.99 | 0.72±1.47% \| r3.99 |
| **Full spec (`full_k10 paced`)** | **Yes (`k≤10`)** | **Yes** | **0.00±0.00% \| r0.00** | **0.00±0.00% \| r1.92** | **0.00±0.00% \| r2.51** | **0.45±0.84% \| r1.95** | **1.81±3.41% \| r2.67** | **0.00±0.00% \| r2.53** |
| Full tuned cap (`full_k6 paced`) | Yes (`k≤6`) | Yes | 0.00±0.00% \| r0.00 | 0.00±0.00% \| r1.92 | 0.00±0.00% \| r2.43 | 0.05±0.09% \| r1.84 | 1.81±3.41% \| r2.39 | 0.00±0.00% \| r2.45 |

Neither mechanism alone dominates: `redundancy_only` saves bandwidth but hits `5.92±3.99%` stall at RTT 200 ms (`#10`), while `pacing_only` pays fixed `r=3.97–4.01` even on clean links. Combining both cuts redundancy further (buffer-aware halving drops `#6` from `r=3.27` to `r=2.51` and `#10` from `r=3.96` to `r=2.67`) while keeping stalls near zero (noting overlapping stall CIs across ablations on `#6, #7, #10, #11`).

### 5.4 Dynamic Behavior (`results/fig_k_over_time.png`)
On Condition 7 (`GE 5%, b=8, RTT 50 ms, seed 1`, paced), `k(t)` rises immediately when packet drops occur (shown on the top drop strip), steps back down toward `0` as the playout buffer grows above `buf_high_ms = 400 ms` and the loss window clears, and jumps again on subsequent bursts while the buffer absorbs arrival gaps without underrunning.

### 5.5 Secondary Trace Lengths (`results/secondary_lengths_summary.csv`, `n = 10`, held-out `0..9`)
- **Short traces (5 files):** on Conditions 6 and 7, both TCP CUBIC and `full_k10` show `0.00±0.00%` mid-stream stall (`full_k10` uses `r=1.64–1.79` vs Eloquent `r=5.48` on `#6`).
- **Long traces (6 files):** on Condition 6 (`raw`), TCP CUBIC stalls `12.90±18.73%` vs `full_k10` `0.30±0.67%` (`r=3.59`), and in `paced` mode TCP CUBIC stalls `6.15±9.27%` vs `full_k10` `0.00±0.00%` (`r=2.47`); on Condition 7 (`raw`), TCP CUBIC stalls `25.97±25.67%` vs `full_k10` `0.59±0.51%` (`r=2.82`), and in `paced` mode TCP CUBIC stalls `15.05±20.63%` vs `full_k10` `0.00±0.00%` (`r=2.15` vs Eloquent `r=5.84`).

### 5.6 Real Linux `tc netem` Socket Validation (`results/linux_matrix_summary.csv`, `n = 10`, 100% Delivered)

Real Ubuntu Linux socket runs (`src/tcp_sse.py` with kernel CUBIC & BBR + `src/realrun.py` with `configs/spec_controller.json`) across 6 conditions × 5 protocols × `raw`/`paced` (`600` rows, `100%` delivery):

#### A. Linux Real Sockets — Raw Mode (`mean stall % ± 95% CI | extra copies/token`)

| Cond | Description | TCP CUBIC (raw) | TCP BBR (raw) | Eloquent (raw) | Fixed k=4 (raw) | Full `k_max=10` (raw) |
|---:|---|---|---|---|---|---|
| 1 | Clean, RTT 50 ms | 0.00±0.00 \| r0.00 | 0.00±0.00 \| r0.00 | 0.00±0.00 \| r5.46 | 0.00±0.00 \| r3.97 | **0.00±0.00 \| r0.00** |
| 4 | Bern 5%, RTT 50 ms | 0.63±0.96 \| r0.04 | 0.00±0.00 \| r0.04 | 0.00±0.00 \| r5.53 | 0.00±0.00 \| r3.97 | **0.00±0.00 \| r2.83** |
| 6 | GE 5% b=4, RTT 50 ms | 26.17±21.01 \| r0.02 | 0.13±0.28 \| r0.02 | 0.00±0.00 \| r5.69 | 0.06±0.14 \| r3.98 | **0.00±0.00 \| r3.35** |
| 7 | GE 5% b=8, RTT 50 ms | 33.18±28.62 \| r0.01 | 6.43±7.35 \| r0.01 | 0.00±0.00 \| r5.71 | 0.41±0.92 \| r4.06 | **0.87±1.96 \| r2.23** |
| 10 | GE 5% b=4, RTT 200 ms | 5.93±1.61 \| r0.01 | 12.58±10.49 \| r0.02 | 0.98±1.02 \| r8.86 | 6.09±4.49 \| r3.97 | **4.27±2.27 \| r3.44** |
| 11 | GE 5% b=4, 1 Mbps | 37.78±22.44 \| r0.02 | 14.03±10.26 \| r0.02 | 18.51±8.17 \| r7.16 | 29.44±17.07 \| r3.99 | **18.49±7.55 \| r2.86** |

#### B. Linux Real Sockets — Shared-Paced Mode (`0.8×` rate, `50 ms` pre-buffer on every protocol)

| Cond | Description | TCP CUBIC (paced) | TCP BBR (paced) | Eloquent (paced) | Fixed k=4 (paced) | Full `k_max=10` (paced) |
|---:|---|---|---|---|---|---|
| 1 | Clean, RTT 50 ms | 0.00±0.00 \| r0.00 | 0.00±0.00 \| r0.00 | 0.00±0.00 \| r5.46 | 0.00±0.00 \| r3.97 | **0.00±0.00 \| r0.00** |
| 4 | Bern 5%, RTT 50 ms | 0.00±0.00 \| r0.04 | 0.00±0.00 \| r0.04 | 0.00±0.00 \| r5.53 | 0.00±0.00 \| r3.97 | **0.00±0.00 \| r1.74** |
| 6 | GE 5% b=4, RTT 50 ms | 14.60±15.65 \| r0.02 | 0.00±0.00 \| r0.02 | 0.00±0.00 \| r5.69 | 0.00±0.00 \| r3.98 | **0.00±0.00 \| r2.11** |
| 7 | GE 5% b=8, RTT 50 ms | 16.52±15.06 \| r0.01 | 1.58±2.43 \| r0.01 | 0.00±0.00 \| r5.71 | 0.00±0.00 \| r4.06 | **0.00±0.00 \| r2.15** |
| 10 | GE 5% b=4, RTT 200 ms | 0.16±0.36 \| r0.01 | 3.33±7.04 \| r0.02 | 0.00±0.00 \| r8.86 | 1.07±1.65 \| r3.97 | **0.00±0.00 \| r2.48** |
| 11 | GE 5% b=4, 1 Mbps | 19.33±18.45 \| r0.02 | 2.26±3.68 \| r0.02 | 1.55±2.92 \| r7.16 | 5.82±6.89 \| r3.99 | **0.00±0.00 \| r2.34** |

**Key Linux validation findings:**
1. **Tight simulator-to-Linux validation (both UDP redundancy and TCP CUBIC stalls):** Measured UDP redundancy matches the simulator closely across every condition (e.g., `#1`: Eloquent `5.46` real vs `5.46` sim, Full `0.00` vs `0.00`; `#6`: Eloquent `5.69` vs `5.73`, Full paced `2.11` vs `2.51`; `#10`: Eloquent `8.86` vs `8.86`, Full paced `2.48` vs `2.67`). Likewise, our RFC 8312 TCP CUBIC simulator closely tracks real Linux kernel TCP CUBIC stalls across all 6 conditions (every simulator TCP 95% CI overlaps the real Linux TCP CUBIC 95% CI—e.g., `#7 paced`: `20.62±13.10%` sim vs `16.52±15.06%` real Linux; `#6 paced`: `8.24±7.77%` sim vs `14.60±15.65%` real Linux).
2. **Real Linux TCP CUBIC stalls heavily under bursty loss—even with the shared pacer:** `full (paced)` achieves **`0.00±0.00%` stall on all 6 Linux conditions** and **cleanly separates below `tcp_cubic`** (non-overlapping 95% CIs) on `#6 raw` (`0.00%` vs `26.17±21.01%`), `#7 raw` (`0.87±1.96%` vs `33.18±28.62%`), `#7 paced` (`0.00%` vs `16.52±15.06%`), and `#11 paced` (`0.00%` vs `19.33±18.45%`). On `#6 paced` (`0.00%` vs `14.60±15.65%`), the Linux `n=10` CI touches zero (*no clear difference* on Linux alone, though clearly separated in the `n=30` simulator: `0.00%` vs `8.24±7.77%`).
3. **Real Linux TCP BBR & Eloquent comparisons:** `tcp_bbr` avoids CUBIC's severe burst backoffs (`#6 raw`: `0.13±0.28%`, `#7 paced`: `1.58±2.43%`, `#11 paced`: `2.26±3.68%` with high TTFT `899 ms` vs Full `131 ms`), with overlapping stall CIs vs `full` across all 6 conditions (**no clear difference** in stall ratio vs `tcp_bbr`). On `#10 raw`, `eloquent (raw)` (`0.98±1.02%`, `r=8.86`) separates below `full (raw)` (`4.27±2.27%`, `r=3.44`)—confirming that without pacing, reducing `k` leaves high-RTT bursts exposed—whereas `full (paced)` drops to **`0.00±0.00%`** at **3.6× lower redundancy** (`r=2.48` vs `8.86`).
4. **Wireshark / `tshark` packet verification (Condition 6, `llama3.2-1b_medium_0.json`):** `results/capture_tcp.pcap` captured a real TCP CUBIC + SSE session stalling **`21.97%`** (`jitter=59.0 ms`, `85.0 B/tok`) with **2 TCP retransmission frames** (`Seq=1224`, `Seq=1326`); `results/capture_full.pcap` captured Full Adaptive UDP stalling **`0.00%`** (`underrun=0.00%`, `ttft=93.7 ms`, `r=1.90`, `68.2 B/tok`, `qoe_paced=0.978`) across **431 UDP frames** (43-byte periodic `FEEDBACK` + variable-length `DATA`).

---

## 6. Fairness and Overhead

- **Wire-byte overhead:** `Full` cuts wire bytes per token substantially relative to `Eloquent-style` (simulator: `52.0` vs `95.8 B/tok` on clean `#1`; `74.0` vs `124.1 B/tok` on `#10 paced`; Linux real sockets: `52.0` vs `96.0 B/tok` on `#1`; `72.6` vs `123.7 B/tok` on `#10 paced`; `72.1` vs `111.5 B/tok` on `#11 paced`).
- **Real `iperf3` TCP CUBIC fairness on 1 Mbps `tc netem` bottleneck (Condition 11, 10 s, `sum_received`, `results/fairness_results.csv`):**
  - **TCP CUBIC solo:** `0.856 Mbps`
  - **Competing with `full` (`120 kbps` token-bucket cap):** TCP = **`0.837 Mbps` (`97.7%` retained)**, UDP = `0.028 Mbps`, `Jain = 0.5331`.
  - **Competing with `eloquent`:** TCP = **`0.811 Mbps` (`94.7%` retained)**, UDP = `0.053 Mbps`, `Jain = 0.5645`.
  - *(Note: On a 1 Mbps bottleneck, a single LLM token stream only demands ~28–55 kbps, so standard Jain's index ~0.53–0.56 reflects asymmetric low demand rather than starvation; TCP CUBIC retains 97.7% of its solo throughput alongside `full`.)*
- **Rate limiter:** `TokenBucket` (`120 kbps` ON by default in `configs/spec_controller.json`) sheds proactive repeats before confirmed holes and never blocks the newest token.

---

## 7. Limitations

1. **Simulated TCP vs real kernel TCP:** `src/sim.py::run_tcp` models RFC 8312 CUBIC (`IW10` byte-based `cwnd`, `0.7×` backoff, SACK recovery, `cwnd = 1 MSS` RTO collapse, `tcp_collapse_retrans`), closely tracking real Linux TCP CUBIC, but omits Linux TLP/RACK and BBR pacing; real kernel CUBIC and BBR numbers come from `experiments/run_matrix.py` on Ubuntu Linux.
2. **Where CIs still overlap:** Across simulator and Linux runs, `full (paced)` overlaps `eloquent (paced)` and real Linux `tcp_bbr (paced)` on stall ratio (**no clear difference** in stall ratio vs BBR/Eloquent, with 2–3.6× redundancy savings vs Eloquent and lower 1 Mbps TTFT vs BBR). On `#1–#5, #9, #10` in paced mode, `full` and `TCP CUBIC` also overlap (*no clear difference* in stall ratio).
3. **Re-implemented Eloquent:** Built from the paper description (up to 10 tokens/pkt, earliest unacked first), not the authors' original implementation.
4. **Trace scale & missing file:** Small local models (`1b`/`1.5b`) emit ~87–99 tok/s; `qwen2.5-1.5b_short_0.json` was excluded due to cold-start latency.
5. **Pacing latency tradeoff:** Pacing at `0.8 × trace_rate` adds `+50 ms` TTFT (`107.4 ms` vs `57.4 ms` clean in sim; `111 ms` vs `60 ms` on Linux) and extends time-to-last-token (`TTLT` `4.16 s` vs `3.30 s` on clean `#1`), reducing raw-timeline QoE (`~0.79–0.82`) while keeping paced QoE high (`0.93–0.98`).
6. **Emulated network & rule-based controller:** All experiments use `netmodel`/`tc netem` emulation on loopback rather than open-internet cellular/Wi-Fi paths.

---

## 8. Conclusion and Future Work

A 5-rule, buffer-aware adaptive redundancy controller paired with a shared client-side playout pacer (`configs/spec_controller.json`) achieves **`0.00±0.00%` stall ratio across all 6 tested real Linux `tc netem` conditions** (`n = 10`, 100% delivery), cleanly separating below real Linux TCP CUBIC under bursty loss (`#6 raw`, `#7 raw/paced`, `#11 paced`) while cutting redundant token copies by **2–3.6×** relative to Eloquent-style UDP (`0.00` vs `5.46` clean; `2.48` vs `8.86` at RTT 200 ms) and letting competing `iperf3` TCP CUBIC retain **97.7%** of its solo throughput on a 1 Mbps bottleneck. Future work includes XOR/Reed-Solomon parity FEC, QUIC datagrams (RFC 9221), real-world mobile network trials, and learned controllers inspired by Pensieve.

---

## 9. References

1. H. Li, Y. Liu, Y. Cheng, S. Ray, K. Du, and J. Jiang, *"Eloquent: A More Robust Transmission Scheme for LLM Token Streaming,"* arXiv:2401.12961, 2024.
2. J. Liu, J.-W. Chung, Z. Wu, F. Lai, M. Lee, and M. Chowdhury, *"Andes: Defining and Enhancing Quality-of-Experience in LLM-Serving Systems,"* arXiv:2404.16283, 2024.
3. T. Pauly, E. Kinnear, and D. Schinazi, *"An Unreliable Datagram Extension to QUIC,"* IETF RFC 9221, 2022.
4. H. Mao, R. Netravali, and M. Alizadeh, *"Neural Adaptive Video Streaming with Pensieve,"* ACM SIGCOMM, 2017.
5. V. Paxson, M. Allman, J. Chu, and M. Sargent, *"Computing TCP's Retransmission Timer,"* IETF RFC 6298, 2011.
