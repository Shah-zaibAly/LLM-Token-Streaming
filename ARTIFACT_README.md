# Publication Artifact & Reproducibility Guide

This branch (`publication-experiments`) contains the complete codebase, real-Linux kernel datasets (`results_pub/`), simulator datasets (`results_sim/`), live-recorded LLM timing traces (`traces/`, `traces_d3/`), Mahimahi cellular LTE traces (`traces_network/`), Oracle Cloud WAN field-test kit (`experiments/oracle_cloud_setup.sh`, `experiments/run_field_f1_f2.py`), auto-generated LaTeX tables (`report/pub_linux_tables.tex`, `report/pub_sim_tables.tex`), and manuscript (`report/paper_draft.tex`, `report/paper_draft.pdf`).

The course submission branch (`origin/main`) is untouched.

---

## 1. Quick Verification (~9 seconds, No Root Required)

```bash
python3 -m unittest discover -s tests -v
```

Verifies all unit, simulator, online-pacer causality, reorder-guard, split-budget TFRC, Mann–Whitney U, loopback socket, and F1/F2 field-harness tests.

---

## 2. Reproducing Real-Linux Kernel Suites (Ubuntu Linux, `sudo` required)

All runners isolate traffic in parallel `ip netns` + `veth` pairs with root `tbf` shaping, flush + `fsync` every trial row-by-row, auto-resume on interruption, and tear down namespaces cleanly on exit/`SIGINT`:

```bash
# Tier 1 core matrix (A1, A2, A4, B1, D1, D2)
sudo python3 experiments/pub_runner.py --stage all --workers 4

# A3 real QUIC (aioquic CUBIC & BBR)
sudo python3 experiments/run_quic_a3.py --workers 4 --trials 30

# Tier 2 & 3 real Linux suites (A5, A6, A9, B2, B3, C2-C7, G1-G5, H1, H3)
sudo python3 experiments/run_linux_tier2.py --stage all --workers 4
sudo python3 experiments/run_linux_tier2_extra.py --stage all --workers 4
sudo python3 experiments/run_linux_c3_h1.py --stage all --workers 4
sudo python3 experiments/run_linux_c5_traces.py --workers 4 --trials 15
sudo python3 experiments/run_linux_c6_h3.py --stage all --workers 4
sudo python3 experiments/run_linux_c7_g4_g5.py --stage all --workers 4
sudo python3 experiments/run_fairness_g1_g3.py --stage all --workers 4
sudo python3 experiments/run_linux_g2_b2.py --stage all --workers 4
sudo python3 experiments/run_linux_fixes_verify.py --workers 4 --trials 15
sudo python3 experiments/run_linux_d3.py --workers 4 --trials 10
```

---

## 3. Recording Zero-Cost Live LLM Timing Traces (Experiment D3)

```bash
# Local Ollama (zero API key)
python3 experiments/record_d3_traces.py --provider ollama --model qwen2.5:1.5b --runs 5

# Free-tier hosted frontier APIs (optional — set one env var)
GEMINI_API_KEY=...     python3 experiments/record_d3_traces.py --provider gemini --runs 5
GROQ_API_KEY=...       python3 experiments/record_d3_traces.py --provider groq --runs 5
OPENROUTER_API_KEY=... python3 experiments/record_d3_traces.py --provider openrouter --runs 5
```

---

## 4. Oracle Cloud Always Free Field Experiments (F1 Wi-Fi / F2 4G-5G)

See [experiments/ORACLE_CLOUD_F1_F2_GUIDE.md](experiments/ORACLE_CLOUD_F1_F2_GUIDE.md) for the complete \$0 Oracle Cloud Always Free Ubuntu 24.04 setup and client commands.

---

## 5. Regenerating Statistics, SVG Figures, LaTeX Tables, and PDF

```bash
python3 experiments/compute_pub_stats.py
python3 experiments/plot_linux_pub_svg.py
python3 experiments/generate_linux_latex_tables.py
python3 experiments/build_paper_pdf.py
```
