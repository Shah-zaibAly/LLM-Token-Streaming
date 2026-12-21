# Buffer-Aware Adaptive Redundancy for LLM Token Streaming (EE353)

Prototype, virtual-time simulator (with RFC 8312 TCP CUBIC), real Linux TCP/UDP socket drivers, experiment scripts, local web dashboard, and report for EE353 Computer Networks.

Requires **Python 3.9+** (standard library only for the simulator, socket drivers, tests, and web dashboard). `matplotlib` is optional; the plotting scripts fall back to Pillow if it is not installed. Linux real-socket runs use `tc netem`, `iperf3`, `tshark`, and kernel `tcp_bbr`.

---

## 1. Run the Local Web Dashboard

```bash
python3 app/server.py
```

Open `http://127.0.0.1:8000` in a browser:
- **Live replay:** Side-by-side token streaming (`TCP + SSE CUBIC` vs `Eloquent-style UDP` vs `Full adaptive`) in `raw` or shared-`paced` mode, with per-packet `k(t)` and buffer telemetry. Good demo scenario: Condition `#6` (GE 5% burst 4), Seed `13`.
- **Experiment results:** Held-out simulator results (`n = 30`), ablation table, secondary trace lengths, real `iperf3` fairness results, real Linux `tc netem` validation (`n = 10`), and CSV/PNG downloads.
- **Controller sandbox:** Sliders for the 5 controller rules, token-bucket rate cap, and custom network conditions, with a tuning (`1000..1009`) vs held-out (`0..29`) seed indicator.

---

## 2. Run the Test Suite

```bash
python3 -m unittest discover -s tests -v
```

All `72/72` tests cover metrics, loss models, wire codec, controller rules, shared pacer, token bucket, TCP CUBIC congestion control, loopback TCP/UDP sockets, and the web API.

---

## 3. Reproduce Simulator Tuning, Matrix, and Plots

```bash
python3 experiments/tune_controller.py          # tuning seeds 1000..1009 -> configs/tuned_controller.json
python3 experiments/eval_phase3.py --seeds 30   # held-out seeds 0..29 -> results/phase3_*.csv + plots
python3 experiments/run_secondary_and_plots.py  # short & long traces + results/fig_burst_sweep.png
python3 experiments/fairness_test.py --sim-only # simulator 1 Mbps link budget estimate
```

---

## 4. Run Real Linux `tc netem`, `iperf3`, and `tshark` Experiments

```bash
sudo modprobe tcp_bbr
sudo -v
python3 experiments/run_matrix.py --preset tonight --iface lo   # 6 conds x 5 protos x raw/paced x 10 trials
python3 experiments/fairness_test.py --iface lo --cond 11 --duration 10
sudo bash experiments/capture_wireshark.sh lo
```

---

## Repository Layout

```text
app/                offline HTTP/JSON server and web UI (server.py, static/)
configs/            spec_controller.json (k_max=10) and tuned_controller.json (k_max=6)
src/
  tokentrace.py     load, save, and synthesize token timing traces
  netmodel.py       delay, jitter, Bernoulli and Gilbert-Elliott loss, 11 conditions
  packet.py         binary wire codec (DATA, FEEDBACK w/ 64-bit SACK/seq masks & NO_ECHO, DONE)
  controller.py     ControllerConfig, NetworkEstimator, Eloquent/Fixed/Dup/Adaptive controllers
  pacer.py          shared playout buffer and pacer used identically by TCP and UDP
  receiver.py       deduplication, in-order reassembly, periodic/triggered feedback, playout
  sender.py         shared Sender state machine, TokenBucket rate limiter, RTO recovery, k_log
  sim.py            virtual-time simulator (RFC 8312 TCP CUBIC + shared UDP v2)
  realrun.py        real OS UDP socket driver reusing Sender/Receiver
  tcp_sse.py        real TCP + SSE baseline (CUBIC and BBR)
  metrics.py        stall ratio, underrun, TTFT, TTLT, jitter, redundancy, Andes QoE, CI95, Jain
experiments/        tune_controller.py, eval_phase3.py, run_matrix.py, fairness_test.py,
                    run_secondary_and_plots.py, reproduce_one.py, netem_setup.sh, capture_wireshark.sh
traces/             17 real Ollama traces (llama3.2:1b ~86.6 tok/s, qwen2.5:1.5b ~98.7 tok/s)
traces_synthetic/   synthetic fallback traces
results/            simulator + Linux CSVs, PNG figures, and .pcap captures
report/             final_report.md, presentation_slides.md, viva_notes.md
tests/              72 unit, simulator, real-socket, and web-app tests
```

---

## Notes on Scope and Citations

- Simulated TCP in `src/sim.py` models RFC 8312 CUBIC (`IW10`, SACK recovery, `cwnd = 1 MSS` RTO collapse, `tcp_collapse_retrans`) without TLP/RACK or BBR; real Linux kernel CUBIC and BBR measurements come from `src/tcp_sse.py` + `tc netem`.
- Eloquent-style is our re-implementation of Li et al., arXiv:2401.12961 (2024); Andes QoE and pacing follow Liu et al., arXiv:2404.16283 (2024).
- Traces come from small local Ollama models (`llama3.2:1b`, `qwen2.5:1.5b`); `qwen2.5-1.5b_short_0.json` was excluded due to cold-start latency.
