"""Generate synthetic traces (fallback when Ollama is unavailable).

    python make_traces.py            # writes 18 traces to traces_synthetic/

Two pretend 'models' with different speeds (fast ~35 tokens/s, slow ~15) x
three lengths (60 / 300 / 800 tokens) x 3 runs. The report must say these
are synthetic whenever they are used.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))
from tokentrace import save_trace, synth_trace  # noqa: E402

MODELS = {"synth-fast": 35.0, "synth-slow": 15.0}
LENGTHS = {"short": 60, "medium": 300, "long": 800}


def main(out="traces_synthetic", runs=3):
    n = 0
    for mi, (model, rate) in enumerate(MODELS.items()):
        for lc, ntok in LENGTHS.items():
            for r in range(runs):
                seed = mi * 100000 + ntok * 10 + r  # deterministic and distinct
                tr = synth_trace(ntok, rate, seed=seed, model=model, length_class=lc)
                tr.run = r
                save_trace(tr, Path(out) / f"{model}_{lc}_{r}.json")
                n += 1
    print(f"wrote {n} traces to {out}/")


if __name__ == "__main__":
    main()
