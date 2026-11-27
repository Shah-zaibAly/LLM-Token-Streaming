"""Record real token-timing traces from a local Ollama server.

Run this on your Windows laptop with Ollama running (it listens on
http://localhost:11434). Uses only the Python standard library.

Examples
--------
    python record_trace.py                      # 2 models x 3 lengths x 3 runs = 18 traces
    python record_trace.py --models llama3.2:1b --runs 1      # quick test
    python record_trace.py --list               # show what would run

Output: traces/<model>_<length>_<run>.json   (see src/tokentrace.py for format)
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))
from tokentrace import Token, Trace, save_trace  # noqa: E402

DEFAULT_MODELS = ["llama3.2:1b", "qwen2.5:1.5b"]

# (length_class, prompt, max tokens)
PROMPTS = [
    ("short", "In two sentences, what is TCP?", 60),
    ("medium", "Explain how TCP congestion control works, including slow start and "
              "congestion avoidance.", 300),
    ("long", "Write a detailed essay about the history of the Internet, from ARPANET "
             "to today, covering protocols, key people and major milestones.", 800),
]


def record_one(host: str, model: str, prompt: str, num_predict: int, seed: int) -> Trace:
    body = json.dumps({
        "model": model,
        "prompt": prompt,
        "stream": True,
        "options": {"num_predict": num_predict, "seed": seed},
    }).encode("utf-8")
    req = urllib.request.Request(
        host.rstrip("/") + "/api/generate",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    tokens = []
    t0 = time.perf_counter()  # the moment the request is sent
    with urllib.request.urlopen(req, timeout=300) as resp:
        for raw in resp:  # Ollama streams one JSON object per line
            now = time.perf_counter()
            raw = raw.strip()
            if not raw:
                continue
            obj = json.loads(raw)
            piece = obj.get("response", "")
            if piece:  # skip the final 'done' record, which has no text
                tokens.append(Token(len(tokens), piece, (now - t0) * 1000.0))
            if obj.get("done"):
                break
    return Trace(tokens=tokens, source="ollama", model=model, prompt=prompt, run=seed)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="http://localhost:11434")
    ap.add_argument("--models", nargs="+", default=DEFAULT_MODELS)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--out", default="traces")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()

    jobs = [(m, lc, p, n, r) for m in args.models for (lc, p, n) in PROMPTS for r in range(args.runs)]
    if args.list:
        for m, lc, _, n, r in jobs:
            print(f"{m}  {lc:6s} up to {n:3d} tokens  run {r}")
        print(f"{len(jobs)} traces")
        return 0

    out = Path(args.out)
    done = 0
    for m, lc, p, n, r in jobs:
        safe = m.replace(":", "-").replace("/", "-")
        path = out / f"{safe}_{lc}_{r}.json"
        if path.exists():
            print(f"skip (exists) {path}")
            continue
        print(f"recording {m} {lc} run {r} ...", flush=True)
        try:
            tr = record_one(args.host, m, p, n, seed=r)
        except urllib.error.URLError as e:
            print(f"\nCould not reach Ollama at {args.host}: {e}\n"
                  "Is Ollama running? Open a terminal and run:  ollama run " + m, file=sys.stderr)
            return 1
        except urllib.error.HTTPError as e:
            print(f"\nOllama error {e.code}. Did you pull the model?  ollama pull {m}", file=sys.stderr)
            return 1
        tr.length_class = lc
        save_trace(tr, path)
        done += 1
        print(f"   {len(tr)} tokens, {tr.duration_s():.1f}s, {tr.mean_rate_tps():.1f} tokens/s -> {path}")
    print(f"\nDone. {done} new traces in {out}/  (send me this folder)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
