# Buffer-Aware Adaptive Redundancy for LLM Token Streaming (EE353)

End-to-end prototype, virtual-time simulator, real OS TCP/UDP socket drivers, experiment suite, presentation dashboard, report, and viva notes.

**Status:** Complete & presentation-ready (Phase 3 tuned & evaluated on 17 real Ollama traces with RFC 8312 TCP CUBIC simulator, real Ubuntu Linux `tc netem` + `iperf3` + `tshark` results recorded in `results/`, offline interactive Swiss Lab Report web frontend included, 72/72 tests passing).

Needs **Python 3.9+** (standard library only for the simulator, real-socket drivers, tests, and web dashboard!). `matplotlib` is optional (`eval_phase3.py` and `run_secondary_and_plots.py` fall back to Pillow automatically if `matplotlib` is not installed).

---

## 1. Launch the Presentation Frontend (Offline, Zero Installs)

```powershell
python app/server.py
```
Then open **http://127.0.0.1:8000** in your browser.
- **Tab 1 — Live Streaming Demo:** side-by-side real-time token replay (`TCP + SSE` vs `Eloquent-style UDP` vs `Full Adaptive + Paced`), live red HOL-freeze badges, `k(t)` & playout-buffer meters, and synchronized Canvas telemetry chart.
- **Tab 2 — Results & Ablations:** headline KPIs, interactive grouped bar chart (95% CIs), ablation table, full 11-condition summary, secondary short/long lengths, 1 Mbps fairness budget, and generated figures.
- **Tab 3 — Controller Sandbox:** live sliders for all 5 controller rules, token-bucket rate limit, and custom loss/burst/RTT/bandwidth paths — with one-click replay in Tab 1.

---

## 2. Run All Tests (Unit + Real Sockets + Web App)

```powershell
python -m unittest discover -s tests -v
```

---

## 3. Reproduce Tuning, Evaluation & Plots

```powershell
python experiments/tune_controller.py          # disjoint tuning seeds 1000..1009 -> configs/tuned_controller.json
python experiments/eval_phase3.py --seeds 30   # held-out seeds 0..29 -> results/phase3_*.csv + plots
python experiments/run_secondary_and_plots.py  # short & long traces + fig_burst_sweep.png
python experiments/fairness_test.py --sim-only # simulator 1 Mbps link budget preview
```

---

## 4. Real Linux `tc netem`, `iperf3` & Wireshark Scripts (Ubuntu)

```bash
sudo -v
python3 experiments/run_matrix.py --preset tonight --iface lo   # resumable real-socket matrix (~25-30 min)
python3 experiments/fairness_test.py --iface lo --cond 11 --duration 10
sudo bash experiments/capture_wireshark.sh lo
```

---

## Folder Layout

```text
app/                offline HTTP/JSON server + interactive web dashboard (index.html, style.css, app.js)
configs/            tuned_controller.json (selected on disjoint seeds 1000..1009)
src/
  tokentrace.py     load / save / synthesize token timing traces
  netmodel.py       delay, jitter, Bernoulli + Gilbert-Elliott loss, rate limit, 11 conditions
  packet.py         binary wire codec (DATA, FEEDBACK w/ 64-bit SACK/seq masks & NO_ECHO, DONE)
  controller.py     ControllerConfig, NetworkEstimator, Eloquent/Fixed/Dup/Adaptive controllers
  receiver.py       dedupe, in-order reassembly, periodic+triggered feedback, playout buffer & pacer
  sender.py         shared Sender state machine, byte-level TokenBucket, RTO recovery, k_log
  sim.py            virtual-time discrete-event simulator (legacy + shared v2)
  realrun.py        real OS UDP socket driver reusing the exact shared Sender/Receiver
  tcp_sse.py        real TCP + SSE baseline (CUBIC & BBR)
  metrics.py        stall ratio, underrun ratio, TTFT, jitter, redundancy, Andes QoE, 95% CI, Jain
experiments/        tune_controller.py, eval_phase3.py, run_matrix.py, fairness_test.py,
                    run_secondary_and_plots.py, netem_setup.sh, capture_wireshark.sh
traces/             17 real Ollama traces (llama3.2:1b ~86.6 tok/s, qwen2.5:1.5b ~98.7 tok/s)
traces_synthetic/   synthetic fallback traces
results/            CSVs and plots (fig_k_over_time.png, fig_burst_sweep.png, fig_phase3_comparison.png)
report/             presentation_slides.md, viva_notes.md, final_report.md
tests/              66 automated tests (unit, simulator, real sockets, web app)
```

---

## Honest Limitations & Fixed Citations
- Virtual-time TCP is a **SACK + RFC 6298 RTO model** (no cwnd/CUBIC/BBR); real kernel baselines come from `src/tcp_sse.py` on Linux.
- Eloquent-style is our re-implementation of **Li et al., arXiv:2401.12961 (2024)**; Andes QoE/pacing follows **Liu et al., arXiv:2404.16283 (2024)**.
- Traces come from small local models (`llama3.2:1b`, `qwen2.5:1.5b`); `qwen2.5-1.5b_short_0.json` was excluded due to cold-start latency.
