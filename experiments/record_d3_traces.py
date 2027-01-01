"""Zero-cost Experiment D3 trace recorder (timing-only token traces in traces/*.json schema).

Supports 4 zero-cost providers with zero external dependencies (Python stdlib only):
  1. ollama     - Local Ollama daemon (e.g., llama3.2:1b / qwen2.5:1.5b on CPU for
                  realistic 15-45 tok/s decode timing + genuine prefill TTFT, or any 7B+ model)
  2. gemini     - Google AI Studio free tier (`GEMINI_API_KEY`, gemini-2.5-flash SSE)
  3. groq       - Groq free tier (`GROQ_API_KEY`, llama-3.3-70b-versatile OpenAI SSE)
  4. openrouter - OpenRouter free tier (`OPENROUTER_API_KEY`, `:free` models OpenAI SSE)

Saves recorded traces to `traces_d3/` using `tokentrace.save_trace()`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from pathlib import Path
from typing import Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import tokentrace as T

DEFAULT_PROMPTS: List[Tuple[str, str]] = [
    ("networking", "Explain why bursty packet loss hurts interactive TCP streams more than uniform random loss, using concrete examples of congestion window reduction and RTO backoff in about 220 words."),
    ("coding", "Write a clean Python implementation of a thread-safe token bucket rate limiter with burst capacity and unit tests, and explain its time complexity."),
    ("reasoning", "Step by step, compare head-of-line blocking in TCP, single-stream QUIC, and unreliable UDP datagrams with application-layer redundancy for 40 tokens/second streaming."),
    ("systems", "Describe how Linux tc netem and tbf qdiscs interact on veth pairs inside network namespaces, including common pitfalls when emulating 1 Mbps wireless bottlenecks."),
    ("structured", "Produce a concise engineering checklist (numbered points with brief explanations) for evaluating a low-latency transport protocol over campus Wi-Fi and 4G LTE links."),
]


def _record_ollama(host: str, model: str, prompt: str, max_tokens: int, cpu_only: bool = False) -> List[T.Token]:
    url = f"{host.rstrip('/')}/api/generate"
    opts: Dict[str, object] = {"num_predict": max_tokens, "temperature": 0.4, "num_ctx": 512}
    if cpu_only:
        opts["num_gpu"] = 0
        opts["num_thread"] = 6
    body = json.dumps({
        "model": model,
        "prompt": prompt,
        "stream": True,
        "options": opts,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    toks: List[T.Token] = []
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=180) as resp:
        for raw in resp:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            obj = json.loads(line)
            txt = obj.get("response", "")
            if txt:
                t_ms = (time.perf_counter() - t0) * 1000.0
                if toks and t_ms < toks[-1].t_ms:
                    t_ms = toks[-1].t_ms
                toks.append(T.Token(len(toks), txt, t_ms))
            if obj.get("done"):
                break
    return toks


def _record_gemini(api_key: str, model: str, prompt: str, max_tokens: int) -> List[T.Token]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse&key={api_key}"
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": max_tokens, "temperature": 0.4},
    }).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    toks: List[T.Token] = []
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=120) as resp:
        for raw in resp:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            obj = json.loads(payload)
            cands = obj.get("candidates") or []
            if not cands:
                continue
            parts = (cands[0].get("content") or {}).get("parts") or []
            for p in parts:
                txt = p.get("text", "")
                if txt:
                    t_ms = (time.perf_counter() - t0) * 1000.0
                    if toks and t_ms < toks[-1].t_ms:
                        t_ms = toks[-1].t_ms
                    toks.append(T.Token(len(toks), txt, t_ms))
    return toks


def _record_openai_sse(base_url: str, api_key: str, model: str, prompt: str, max_tokens: int) -> List[T.Token]:
    url = f"{base_url.rstrip('/')}/chat/completions"
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.4,
        "stream": True,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "llm-token-streaming-d3/1.0",
        },
    )
    toks: List[T.Token] = []
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=120) as resp:
        for raw in resp:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            obj = json.loads(payload)
            choices = obj.get("choices") or []
            if not choices:
                continue
            txt = (choices[0].get("delta") or {}).get("content") or ""
            if txt:
                t_ms = (time.perf_counter() - t0) * 1000.0
                if toks and t_ms < toks[-1].t_ms:
                    t_ms = toks[-1].t_ms
                toks.append(T.Token(len(toks), txt, t_ms))
    return toks


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", choices=["ollama", "gemini", "groq", "openrouter"], default="ollama")
    ap.add_argument("--model", default="")
    ap.add_argument("--ollama-host", default="http://127.0.0.1:11434")
    ap.add_argument("--out-dir", default=str(ROOT / "traces_d3"))
    ap.add_argument("--max-tokens", type=int, default=260)
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--tag", default="")
    ap.add_argument("--cpu", action="store_true", help="Force CPU decode (num_gpu=0, num_ctx=512)")
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    defaults = {
        "ollama": "qwen2.5:1.5b",
        "gemini": "gemini-2.5-flash",
        "groq": "llama-3.3-70b-versatile",
        "openrouter": "meta-llama/llama-3.3-70b-instruct:free",
    }
    model = args.model or defaults[args.provider]
    safe_model = model.replace(":", "-").replace("/", "_")
    tag = f"_{args.tag}" if args.tag else ""

    if args.provider == "ollama":
        # Warm up model into memory so cold-load latency does not distort trace 0 TTFT
        _record_ollama(args.ollama_host, model, "Say hi.", 4, cpu_only=args.cpu)

    for i in range(args.runs):
        pname, prompt = DEFAULT_PROMPTS[i % len(DEFAULT_PROMPTS)]
        out_path = out_dir / f"{args.provider}_{safe_model}{tag}_{pname}_{i}.json"
        if out_path.exists():
            print(f"[D3] skip existing {out_path.name}", flush=True)
            continue
        if args.provider == "ollama":
            toks = _record_ollama(args.ollama_host, model, prompt, args.max_tokens, cpu_only=args.cpu)
        elif args.provider == "gemini":
            key = os.environ.get("GEMINI_API_KEY", "").strip()
            if not key:
                raise SystemExit("Set GEMINI_API_KEY env var for --provider gemini")
            toks = _record_gemini(key, model, prompt, args.max_tokens)
        elif args.provider == "groq":
            key = os.environ.get("GROQ_API_KEY", "").strip()
            if not key:
                raise SystemExit("Set GROQ_API_KEY env var for --provider groq")
            toks = _record_openai_sse("https://api.groq.com/openai/v1", key, model, prompt, args.max_tokens)
        else:
            key = os.environ.get("OPENROUTER_API_KEY", "").strip()
            if not key:
                raise SystemExit("Set OPENROUTER_API_KEY env var for --provider openrouter")
            toks = _record_openai_sse("https://openrouter.ai/api/v1", key, model, prompt, args.max_tokens)

        if len(toks) < 10:
            print(f"[D3] WARN: too few tokens ({len(toks)}) for run {i}, skipping", flush=True)
            continue
        tr = T.Trace(
            tokens=toks,
            source=args.provider,
            model=model,
            length_class="d3_live",
            prompt=prompt,
            run=i,
            meta={"prompt_topic": pname, "tag": args.tag or "default"},
        )
        T.save_trace(tr, out_path)
        gaps = [toks[k].t_ms - toks[k - 1].t_ms for k in range(1, len(toks))]
        gaps_s = sorted(gaps)
        print(
            f"[D3] saved {out_path.name}: n={len(toks)} rate={tr.mean_rate_tps():.1f} tok/s | "
            f"TTFT={toks[0].t_ms:.0f} ms | gap med={gaps_s[len(gaps_s)//2]:.1f} p95={gaps_s[int(0.95*(len(gaps_s)-1))]:.1f} max={gaps_s[-1]:.1f} ms",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
