# LLM token streaming: buffer-aware adaptive redundancy  (EE353 project)

Status: Stage 2 milestone. Foundations + baselines (TCP model, Eloquent-style, fixed-k)
in a virtual-time simulator. The adaptive controller is the next stage.

Needs Python 3.9+. Only `matplotlib` is needed for plots (`pip install matplotlib`).
No other packages. (`playwright` is only needed to rebuild the report PDF.)

## Run (PowerShell, inside this folder)

    python -m unittest discover -s tests -v          # 34 tests, all should say ok
    python make_traces.py                             # synthetic traces -> traces_synthetic/
    python analysis/validate_netmodel.py              # network model check + plot
    python experiments/run_initial.py --seeds 30      # all baselines x 11 conditions (about 5 s)

Outputs go to `results/`: `initial_runs.csv` (one row per run), `initial_summary.csv`
(mean and 95% CI), `fig1_stall_redundancy.png`, `fig2_timeline.png`.
`run_initial.py` uses `traces/` (real Ollama traces) if it has files, otherwise
`traces_synthetic/`; the figure footer says which.

## Record REAL traces (needs Ollama running)

    ollama pull llama3.2:1b
    ollama pull qwen2.5:1.5b
    python record_trace.py --models llama3.2:1b --runs 1     # quick test first
    python record_trace.py                                    # 18 traces -> traces/

## Layout
    src/tokentrace.py   load / save / synthesize token traces
    src/netmodel.py     delay, jitter, Bernoulli + Gilbert-Elliott loss, rate limit, 11 conditions
    src/sim.py          event simulator: UDP sender (Eloquent-style, fixed-k), TCP+SACK model, receiver
    src/metrics.py      stall ratio, TTFT, jitter, redundancy, Andes QoE, 95% CI, Jain index
    experiments/        run_initial.py, netem_setup.sh (same conditions with tc netem; Linux, untested)
    tests/              unit tests
    analysis/           network-model validation plot + csv
    report/             milestone report builder and PDF

## Honest limitations (also stated in the report)
* TCP is a MODEL (SACK + RFC 6298 timer; no congestion window, no TLP/RACK), not the Linux kernel.
* Eloquent-style is our re-implementation from the paper, not the authors' code.
* Results so far use SYNTHETIC traces until real Ollama traces are recorded.
