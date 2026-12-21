"""Reproduce a single scenario (used by the dashboard's 'Copy reproduce command' button).

Example:
    python experiments/reproduce_one.py --cond 7 --seed 1 --display-mode paced --driver sim
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

import controller as C
import netmodel as N
import sim as S
import tokentrace as T


def _git_hash() -> str:
    try:
        out = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=str(ROOT), stderr=subprocess.DEVNULL)
        return out.decode("ascii").strip()
    except Exception:
        return "unknown"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cond", type=int, default=7)
    ap.add_argument("--trace", default=None, help="trace filename inside traces/ (default: seed mod medium)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--display-mode", choices=["raw", "paced"], default="paced")
    ap.add_argument("--driver", choices=["sim", "real"], default="sim")
    ap.add_argument("--k-max", type=int, default=None)
    ap.add_argument("--config", default=None)
    args = ap.parse_args()

    tdir = ROOT / "traces" if any((ROOT / "traces").glob("*.json")) else ROOT / "traces_synthetic"
    if args.trace:
        tr_path = tdir / Path(args.trace).name
        if not tr_path.exists():
            raise SystemExit(f"trace not found: {tr_path}")
        tr = T.load_trace(tr_path)
        trace_name = tr_path.name
    else:
        med = [(p.name, T.load_trace(p)) for p in sorted(tdir.glob("*.json"))]
        med = [(nm, t) for nm, t in med if t.length_class == "medium"]
        trace_name, tr = med[args.seed % len(med)]

    cfg = C.ControllerConfig.from_json(args.config) if args.config else C.ControllerConfig()
    if args.k_max is not None:
        cfg.k_max = args.k_max

    cond = N.condition_by_id(args.cond)
    paced = args.display_mode == "paced"
    seed_set = "tuning (1000..1009)" if args.seed in C.TUNING_SEEDS else (
        "held-out (0..29)" if args.seed in C.EVAL_SEEDS else "custom"
    )

    if args.driver == "real":
        if not sys.platform.startswith("linux"):
            raise SystemExit("real Linux tc netem driver requires Linux (run on Ubuntu with netem_setup.sh)")
        import realrun, tcp_sse
        r_tcp = tcp_sse.run_tcp_real(tr, cc="cubic", rtt_ms=cond.rtt_ms)
        if paced:
            from pacer import pace_timeline
            import metrics as M
            rate = max(1.0, cfg.display_rate_ratio * tr.mean_rate_tps())
            pr = pace_timeline(r_tcp.log.display_t, rate, cfg.prebuf_ms)
            r_tcp.log.display_t = pr.display_t
        r_elo = realrun.run_udp_real(tr, "eloquent", cfg=cfg, rtt_ms=cond.rtt_ms, paced=paced)
        r_full = realrun.run_udp_real(tr, "full", cfg=cfg, rtt_ms=cond.rtt_ms, paced=paced)
    else:
        r_tcp = S.run_tcp(tr, cond, args.seed, paced=paced, cfg=cfg)
        r_elo = S.run_udp_v2(tr, cond, args.seed, "eloquent", cfg=cfg, paced=paced)
        r_full = S.run_udp_v2(tr, cond, args.seed, "full", cfg=cfg, paced=paced)

    out = {
        "git_commit": _git_hash(),
        "condition": cond.label(),
        "trace": trace_name,
        "seed": args.seed,
        "seed_set": seed_set,
        "display_mode": args.display_mode,
        "driver": args.driver,
        "k_max": cfg.k_max,
        "rate_limit_bps": cfg.rate_limit_bps,
        "results": {},
    }
    for name, res in (("tcp", r_tcp), ("eloquent", r_elo), ("full", r_full)):
        m = res.metrics()
        out["results"][name] = {
            "stall_ratio_pct": round(m["stall_ratio"] * 100.0, 3),
            "stall_events": int(m["stall_count"]),
            "ttft_ms": round(m["ttft_s"] * 1000.0, 2),
            "ttlt_s": round(m["ttlt_s"], 3),
            "redundancy": round(m["redundancy"], 3),
            "wire_bytes_per_token": round(m["wire_bytes_per_token"], 2),
            "peak_buffer_ms": round(m.get("peak_buffer_ms", 0.0), 1),
        }
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
