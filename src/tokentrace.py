"""Token traces: load, save, replay, synthesize.

A trace records WHEN each token of an LLM answer was generated, so every
protocol can be fed identical input. Times are stored in milliseconds since
the request was sent.

File format (JSON):
{
  "source": "ollama" | "synthetic",
  "model": "llama3.2:1b",
  "length_class": "short" | "medium" | "long",
  "prompt": "...",
  "run": 0,
  "tokens": [ {"i": 0, "text": " The", "t_ms": 312.4}, ... ]
}
"""
from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import List


@dataclass
class Token:
    i: int
    text: str
    t_ms: float

    @property
    def nbytes(self) -> int:
        return len(self.text.encode("utf-8"))


@dataclass
class Trace:
    tokens: List[Token]
    source: str = "synthetic"
    model: str = ""
    length_class: str = ""
    prompt: str = ""
    run: int = 0
    meta: dict = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.tokens)

    def gen_times(self, speed: float = 1.0) -> List[float]:
        """Generation time of each token in SECONDS. speed=2.0 means the LLM
        is twice as fast (all gaps halved); 0.5 means twice as slow."""
        return [t.t_ms / 1000.0 / speed for t in self.tokens]

    def duration_s(self, speed: float = 1.0) -> float:
        return self.tokens[-1].t_ms / 1000.0 / speed if self.tokens else 0.0

    def mean_rate_tps(self) -> float:
        """Average generation rate in tokens/second, measured after the
        first token (so time-to-first-token does not distort it)."""
        if len(self.tokens) < 2:
            return 0.0
        span = (self.tokens[-1].t_ms - self.tokens[0].t_ms) / 1000.0
        return (len(self.tokens) - 1) / span if span > 0 else 0.0

    def payload_bytes(self) -> int:
        return sum(t.nbytes for t in self.tokens)

    def to_json(self) -> dict:
        return {
            "source": self.source,
            "model": self.model,
            "length_class": self.length_class,
            "prompt": self.prompt,
            "run": self.run,
            "meta": self.meta,
            "tokens": [{"i": t.i, "text": t.text, "t_ms": round(t.t_ms, 3)} for t in self.tokens],
        }


def save_trace(trace: Trace, path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(trace.to_json(), f, ensure_ascii=False)


def load_trace(path) -> Trace:
    with open(path, "r", encoding="utf-8") as f:
        d = json.load(f)
    toks = [Token(int(t["i"]), t["text"], float(t["t_ms"])) for t in d["tokens"]]
    # Safety: token indices must be 0..n-1 and times non-decreasing.
    for k, t in enumerate(toks):
        if t.i != k:
            raise ValueError(f"{path}: token index {t.i} at position {k}")
        if k and t.t_ms < toks[k - 1].t_ms:
            raise ValueError(f"{path}: time goes backwards at token {k}")
    return Trace(
        tokens=toks,
        source=d.get("source", "unknown"),
        model=d.get("model", ""),
        length_class=d.get("length_class", ""),
        prompt=d.get("prompt", ""),
        run=int(d.get("run", 0)),
        meta=d.get("meta", {}),
    )


def load_dir(directory, length_class: str | None = None) -> List[Trace]:
    out = []
    for p in sorted(Path(directory).glob("*.json")):
        tr = load_trace(p)
        if length_class is None or tr.length_class == length_class:
            out.append(tr)
    return out


# ----------------------------------------------------------------- synthetic
_WORDS = (
    " the of and to a in is that it for on as with be are this by from or an "
    "network packet token stream loss buffer delay protocol reliable order "
    "data send receive window rate path user text model answer time "
).split(" ")
_WORDS = [w for w in _WORDS if w]


def synth_trace(
    n_tokens: int,
    rate_tps: float,
    seed: int = 0,
    ttft_ms: float = 350.0,
    sigma: float = 0.5,
    pause_prob: float = 0.02,
    pause_ms: tuple = (80.0, 300.0),
    model: str = "synthetic",
    length_class: str = "",
) -> Trace:
    """Synthetic LLM token timing.

    Gaps between tokens are log-normal with mean 1/rate_tps (so the average
    speed matches rate_tps), plus occasional longer pauses (as seen when a
    real model batches or swaps). The first token appears at ttft_ms.
    """
    import math

    rng = random.Random(seed)
    mean_gap = 1000.0 / rate_tps
    # log-normal with the requested mean: mean = exp(mu + sigma^2/2)
    mu = math.log(mean_gap) - sigma * sigma / 2.0
    t = ttft_ms
    toks: List[Token] = []
    for i in range(n_tokens):
        if i > 0:
            gap = rng.lognormvariate(mu, sigma)
            if rng.random() < pause_prob:
                gap += rng.uniform(*pause_ms)
            t += gap
        word = rng.choice(_WORDS)
        toks.append(Token(i, word, t))
    return Trace(
        tokens=toks,
        source="synthetic",
        model=model,
        length_class=length_class,
        prompt="(synthetic)",
        run=seed,
        meta={"rate_tps": rate_tps, "ttft_ms": ttft_ms, "sigma": sigma, "pause_prob": pause_prob},
    )
