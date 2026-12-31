# Cloud Collaboration Summary — Branch `cloud-collab-tier1-tier2`

Prepared in parallel while the local Ubuntu agent runs kernel `veth`/`tc netem` Tier 1 experiments (`A4`, `A1`, `A2`).
All new code, configs, tests, and simulator outputs live in **brand-new files** under `src/quic_endpoint.py`, `experiments/`, `configs/b1_tuned.json`, `tests/test_cloud_collab.py`, and `results_sim/` so merging or cherry-picking into the local agent's working tree will **not conflict** with `results_pub/` or ongoing edits.

## 1. How the Local Agent Should Pull & Use This Branch

Git does not auto-sync between agents. Once the local agent finishes its current run (or at any safe checkpoint), tell it to run:

```bash
git fetch origin cloud-collab-tier1-tier2
git log --oneline main..origin/cloud-collab-tier1-tier2
```

To pull only the new cloud-collaboration additions cleanly on top of the local working tree (without touching `results_pub/`):

```bash
# Inspect files added in the collaboration commit(s)
git diff --stat origin/cloud-collab-tier1-tier2~1..origin/cloud-collab-tier1-tier2

# Cherry-pick the new cloud-collaboration commit(s) onto your current branch:
git cherry-pick <cloud-collab-commit-sha>
```

## 2. Deliverables Included on This Branch

### A. Tier 1 Experiment A3 — Ready-to-Run QUIC (`CUBIC` & `BBR`) Baseline
- `src/quic_endpoint.py` — Standalone QUIC stream server/client CLI mirroring `src/endpoint_cli.py` flags, SSE-compatible token framing, shared monotonic `t0`, ephemeral TLS 1.3 cert generation (`cryptography`), and JSON output schema (`first_arrival`, `app_bytes`, `wire_bytes`, `packets_sent`, `retx_packets`, `cc_applied`).
- `experiments/run_quic_a3.py` — Crash-safe, resumable, parallel Linux `veth`/`lo` runner writing row-by-row (`flush + fsync`) to `results_pub/a3_quic_runs.csv` with the exact `pub_runner.py` schema.
- **To run on Ubuntu Linux:**
  ```bash
  pip install aioquic
  sudo -v
  python3 experiments/run_quic_a3.py --transport veth --workers 4
  ```

### B. Tier 1 Experiment B1 — Disjoint-Seed Tuning, Validation & Held-Out Evaluation
- Script: `experiments/tune_b1_pub.py`
- Frozen winner config: `configs/b1_tuned.json` (`b1_k4_m25_r100`: `k_max=4`, `loss_floor=0.005`, `rtt_safe_mult=2.5`, `rtt_high_ms=100.0`), selected strictly on disjoint `TUNING_SEEDS` (`1000..1019`, n=20) and `VAL_SEEDS` (`2000..2019`, n=20), then frozen prior to `EVAL_SEEDS` (`0..29`, n=30).
- **Held-out simulator results (paced, n=30, `results_sim/b1_heldout_summary.csv` & `b1_wilcoxon_vs_dup.csv`):**
  - **Cond #1 (Clean):** `b1_tuned` `0.00%` stall at `0.00x` redundancy vs. `dup` `1.00x` (`p_holm < 0.001`).
  - **Cond #4 (5% Random):** `b1_tuned` `0.00%` stall at `0.48x` redundancy vs. `dup` `1.28x` (`p_holm = 9e-6`) and `full` `1.92x`.
  - **Cond #6 (5% Bursty, 50 ms):** `b1_tuned` `0.00%` stall (`0/30` stalled, 95% UB `9.5%`) at `0.52x` redundancy vs. `dup` `1.23x` (**-58% redundancy**, `p_holm = 9e-6`) and `full` `2.51x`.
  - **Cond #7 (15% Extreme Bursty):** `b1_tuned` `0.05%` stall (`1/30` stalled) at `0.45x` redundancy vs. `dup` `0.13%` stall at `1.18x` (**-62% redundancy**, `p_holm = 9e-6`) and `tcp` `20.62%` stall.
  - **Cond #10 (5% Bursty, 200 ms RTT):** `b1_tuned` **`1.13%`** `[0.05, 3.16]` (`6/30` stalled) vs. `dup` **`5.83%`** `[2.60, 10.48]` (`21/30` stalled) — **statistically significant stall reduction (`p_holm = 0.0035`)** at `1.27x` redundancy (vs. `full` `2.67x` and default `b1` `2.06x`).
  - **Cond #11 (5% Bursty, 1 Mbps):** `b1_tuned` `0.00%` stall at `0.52x` redundancy vs. `dup` `1.23x` (`p_holm = 9e-6`).
- **Recommendation for local agent:** Run Linux stage `b1` with `--config configs/b1_tuned.json` (and note `rtt_safe_mult=2.5, rtt_high_ms=100.0` in `RevisedAdaptiveController`).

### C. Tier 1 Experiments D1 & D2 — Realistic Token Rates & Strictly Causal Online Pacer
- Script: `experiments/run_sim_tier1_d1_d2.py`
- Outputs: `results_sim/d1_d2_runs.csv` (4,320 rows), `results_sim/d1_d2_summary.csv`, `results_sim/d2_online_vs_known_wilcoxon.csv`.
- **Key finding (D2):** Across all 12 `(rate x condition)` cells (`20, 35, 50, native tok/s` x `#6, #7, #10`), the strictly causal online-rate pacer (`pace_timeline_online`) shows **no statistically significant stall difference** from the oracle known-rate pacer for `b1` (`p_holm >= 0.094` everywhere, max mean delta `+0.13%`), while slightly reducing TTLT.
- **Key finding (D1):** At realistic hosted-LLM rates (`20, 35, 50 tok/s`) on `#10` (200 ms RTT), `b1` keeps stall at `0.22–1.20%` vs. `tcp` `12.78–18.53%`.

### D. Simulator Tier 2 Suite (`experiments/run_sim_tier2.py` -> `results_sim/`)
All CSVs generated with held-out seeds and bootstrap 95% CIs:
- `b2_rule_ablation.csv` (**B2**): Removing buffer scaling inflates Cond #10 redundancy from `2.67x` to `3.96x` (+48%); removing holes-first packing increases stall from `1.81%` to `2.83%`.
- `b3_changing_state.csv` (**B3**): Time-varying `0% -> 5% -> 15%` loss with `1, 3, 10 s` dwell times.
- `b4_estimator_accuracy.csv` (**B4**): `p_est` and `effective_burst` MAE across `16, 32, 64, 128`-packet windows.
- `b5_param_sensitivity.csv` (**B5**): `+/-50%` perturbations of `loss_floor`, `burst_mult`, buffer thresholds, and `k_max`.
- `b7_early_loss.csv` (**B7**): Forced losses in first `1, 5, 10` packets with warm-start `initial_k = 0, 1, 2` (TTFT + stall).
- `c1_loss_burst_grid.csv` & `c1_loss_burst_winners.csv` (**C1**): 30-cell loss (`0.5–15%`) x burst (`1–16`) heatmap.
- `c2_rtt_sweep.csv` (**C2**): `10–400 ms` RTT sweep at 5% bursty loss — shows `k > 1` becomes necessary at `RTT >= 100 ms` (`dup` rises to `2.48% / 5.40% / 9.37% / 14.59%` at `100 / 200 / 300 / 400 ms` vs. `b1` `0.56% / 1.88% / 2.94% / 4.71%`).
- `c3_time_based_burst.csv` (**C3**): Continuous-time bad periods (`50, 100, 250, 500 ms`, removing packet-count bias) — `b1` matches `eloquent` stall (`0.00–0.66%` vs `0.00–0.63%`) at **15x less redundancy** (`0.32–0.40x` vs `5.34–5.41x`).
- `a7_eloquent_original.csv` (**A7**): Eloquent [1] original 100 ms two-state loss settings at `100 ms` and `400 ms` RTT.
- `e1_pacing_tradeoff.csv` (**E1**): Pacing ratio (`0.7–1.0`) x pre-buffer (`0–500 ms`) stall vs. TTFT/TTLT grid.
- `e3_metric_sensitivity.csv` (**E3**): Stall thresholds (`100, 200, 300, 500 ms`), `p95`/`p99` inter-token gaps, and Andes QoE.

### E. Publication Figures (`experiments/plot_pub_sim.py` -> `results_sim/`)
- `results_sim/fig_b1_pareto.png`
- `results_sim/fig_c1_heatmap.png`
- `results_sim/fig_c2_rtt_sweep.png`
- `results_sim/fig_d1_d2_rates.png`

### F. A4 Diagnosis Note (from Uploaded Snapshot `a4_cond11_runs.csv`)
From the uploaded A4 snapshot (n=30/arm on Cond #11 raw):
- `lo_netem_1000` (`full`): `2.57%` stall
- `veth_netem_1000` (`full`): `0.99%` stall
- `veth_tbf_1000` (`full`): **`0.07%` stall** (matches simulator `0.12%`)
This confirms loopback + combined `netem rate` caused the simulator-vs-Linux `#11` raw mismatch; isolated `veth` namespaces with a separate `tbf` root shaper eliminate it.

### G. Tier 3 Simulator Suite (`experiments/run_sim_tier3.py` -> `results_sim/`)
All 11 remaining simulator-runnable Tier 3 experiments executed in parallel across 4 cores (`43.9s` total):
- `a8_fec_baselines.csv` (**A8**): Systematic FEC (`XOR`, `RS(6,4)`, `RS(8,4)`, `Sliding-Window`) pays separate UDP+IP headers (`97.3–114.6 B/tok`) and suffers `22.4–29.4%` stall on Cond `#10`, whereas piggybacked token repetition in `b1` uses only `69.1 B/tok` at `1.81%` stall.
- `b6_oracle_bound.csv` (**B6**): Clairvoyant offline oracle establishes the theoretical floor (`0.052–0.056x` redundancy at `0.00%` stall under 5% loss), quantifying the causality gap vs. online `b1` (`0.46–0.56x` on `#4/#6/#7/#11`).
- `b8_feedback_robustness.csv` (**B8**): Reverse-path feedback loss (`0–20%`) x interval (`10–100 ms`) on `#6` and `#10`.
- `c6_jitter_reordering.csv` (**C6**): Jitter (`5, 20, 50 ms`) x packet reordering (`0, 1, 3, 5%`).
- `c7_outage_recovery.csv` (**C7**): Mid-stream link outages (`0.2, 0.5, 1.0, 3.0, 5.0 s`).
- `d4_irregular_generation.csv` (**D4**): Reasoning pauses (`1.2 s`), tool calls (`2.0 s`), and speculative 4-token chunks — verifies generation pauses are not misattributed as network stalls.
- `d5_response_length.csv` (**D5**): Stream length scaling (`50, 100, 300, 1000, 2000` tokens).
- `d6_token_languages.csv` (**D6**): English, Urdu, Chinese, and Python source code multi-byte token overhead.
- `e2_adaptive_pacer.csv` (**E2**): Adaptive buffer-following pacer cuts `b1` clean TTLT from `4.160 s` to `3.735 s` (`-425 ms`) at identical `0.00%` stall on `#1/#6` (`0.04%` vs. `0.05%` on `#7`).
- `h4_packet_aggregation.csv` (**H4**): `20 ms` aggregation cuts wire cost nearly in half (`62.99 -> 32.71 B/tok`) for `+33 ms` TTFT and `0.02%` stall.
- `h5_feedback_abuse.csv` (**H5**): Undefended spoofed loss triggers `9.81x` amplification (`max_k=9`), eliminated (`1.0x`) by authentication and monotonic `cum_ack`/range validation.
- Summary figure: `results_sim/fig_tier3_summary.png` (generated by `experiments/plot_pub_tier3.py`).

### H. Publication-Ready LaTeX Tables (`report/pub_sim_tables.tex`)
- Auto-generated by `experiments/generate_pub_latex_tables.py` directly from `results_sim/*.csv` (zero hardcoded numbers).
- Includes `booktabs` tables for **B1** (with bootstrap 95% CIs, Clopper-Pearson `UB_95`, and Holm-Bonferroni `p_holm`), **D1/D2**, **B2**, **C3**, **A8**, **B6**, and **E2**.

