# HANDOFF: Buffer-Aware Adaptive Redundancy for LLM Token Streaming (EE353)

Paste or point your coding agent at this file first, then at README.md.

## Goal
Build and evaluate a UDP token-streaming protocol for LLM output whose controller picks, per packet, how many
older unacknowledged tokens to repeat (k), from loss rate p, burst length b, RTT and the receiver's playout-buffer
level. Receiver paces display (Andes idea). Claim to test: lower stall ratio than TCP and fixed-redundancy
Eloquent-style under bursty loss, with less overhead than always-on redundancy, and fair to competing TCP.
Reference doc: Project_Workflow_Buffer-Aware_Adaptive_Redundancy_for_LLM_Token_Streaming.pdf (26 pages; sections 4.4 controller rules, 9 matrix + metrics, 11 viva).

## Team / roles
- User: coordinator. Musa: has an Ubuntu laptop (HP Victus, NVIDIA GPU) and runs Linux/netem/Ollama commands.
- Assistant wrote all code; user/Musa only run commands and send back output.
- Deadline: NOT YET GIVEN (PDF assumed 1 Dec 2026, already passed). Ask the user.

## State of the repo (this folder)
- src/: tokentrace.py, netmodel.py (11 conditions, Bernoulli + Gilbert-Elliott, rate limit), sim.py (virtual-time sim:
  UDP policies Eloquent/Fixed/Adaptive-stage-1 + TCP+SACK model), metrics.py (stall ratio, TTFT, jitter, redundancy, Andes QoE, CI95, Jain).
- tests/: 38 unit tests, all pass (python3 -m unittest discover -s tests).
- experiments/: run_initial.py (baselines x 11 conditions), compare_adaptive.py, netem_setup.sh (tc netem, same 11 conditions).
- traces/: 17 REAL Ollama traces (llama3.2:1b and qwen2.5:1.5b; short/medium/long x 3 runs). Missing: qwen2.5-1.5b_short_0.json.
- traces_synthetic/: fallback generated traces. results/, analysis/: earlier outputs.
- NOT written yet: real-socket driver (realrun.py), receiver playout buffer + pacer in controller form (stage 2), tcp_sse.py,
  run_matrix.py, fairness test, analysis plots/tables, report, viva notes.

## Verified so far
1. netem_setup.sh works on Musa's Ubuntu (tested on lo): condition 6 gave ~50 ms RTT and 7.4% ping loss over 3000 pings
   (about 4% per packet vs 5% configured; plausible with bursty loss, exact check planned via own UDP packet counter).
2. Ollama installed on Musa's laptop; record_trace.py works. Measured token rates: llama ~86 tok/s, qwen ~98 tok/s (higher than PDF's 20-50; report must state real rates; trace player has 0.5x speed knob).
3. Trace quality check: all clean except qwen2.5-1.5b_short_0.json (cold start: first token at 181 s, 59 s gap). Must be re-recorded:
   `rm traces/qwen2.5-1.5b_short_0.json && python3 record_trace.py` (only records missing files) on Musa's machine. First-run cold starts also affected
   llama short_0/medium_0 originally; those were re-recorded and are clean now.
4. Simulator baselines on real traces, 30 seeds (mean stall % +/- CI95): TCP model 0 -> 2.3 (5% Bernoulli) -> 3.3 (RTT 200ms);
   Eloquent-style 0 under random loss but ~4.3 extra copies/token, and 4.7% stall at GE burst 8 (worse than TCP model 2.8);
   fixed k=2 mostly 0 at ~2 copies/token. CIs are wide (up to +/-5), so final matrix needs 10+ trials and honest "no clear difference" reporting.

## Next steps (in order)
1. Get the real deadline from the user; re-plan, using PDF section 10.2 priorities (Must: traces, netem, metrics, CUBIC, Eloquent, fixed k, full adaptive, main matrix, report).
2. Phase 3: adaptive controller per PDF 4.4 (loss floor 0.5%, k_loss = 1+ceil(1.5*b), buffer halve >400 ms / double <150 ms, never repeat acked, cap k_max=10),
   FEEDBACK packets, buffer-aware pre-buffer + pacer (display rate ~0.8x trace rate), token-bucket rate limit, 4 ablation modes. Tune on separate seeds from final seeds.
3. Real-socket driver + tcp_sse.py (CUBIC and BBR) + run_matrix.py (resumable; 11 conditions x 9 protocols x 10 trials), run on Linux with netem; compare with simulator for validation.
4. Fairness test with iperf3; analysis scripts (mean +/- 95% CI, plots, k-over-time, ablation table); Wireshark screenshots; report; viva notes.

## Honest limitations to keep stating
TCP in sim is a model (SACK + RTO, no cwnd); Eloquent-style is our re-implementation; traces from small local models; emulation not open internet.
Fix proposal refs: Eloquent = Li, Liu, Cheng, Ray, Du, Jiang, arXiv 2401.12961; Andes = Liu, Chung, Wu, Lai, Lee, Chowdhury, arXiv 2404.16283.

## Commands
python3 -m unittest discover -s tests -v
python3 experiments/run_initial.py --seeds 30      (uses traces/ if present)
sudo bash experiments/netem_setup.sh lo 6 ; sudo bash experiments/netem_setup.sh lo clear
