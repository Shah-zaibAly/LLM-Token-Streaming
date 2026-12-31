"""Simulator-only Tier 2 publication experiment suite.

Covers:
  - B2: Rule-by-rule ablation (burst term, buffer scaling, holes-first, rate limiter)
  - B3: Non-stationary changing network state (0% -> 5% -> 15% with 1/3/10s dwell)
  - B4: Estimator accuracy (windows 16, 32, 64, 128 packets vs ground truth)
  - B5: Parameter sensitivity (+/-50% on loss_floor, burst_mult, buf thresholds, k_max)
  - B7: Early-stream loss (first 1, 5, 10 packets; initial k = 0, 1, 2)
  - C1: Loss x burst grid heatmap (0.5..15% x 1..16 burst)
  - C2: RTT sweep (10..400 ms at 5% bursty loss)
  - C3: Time-based burst loss (50, 100, 250, 500 ms bad periods; packet-count unbiased)
  - A7: Eloquent original 100 ms two-state loss settings (RTT 100 & 400 ms)
  - E1: Pacing trade-off grid (ratio 0.7..1.0 x prebuf 0..500 ms)
  - E3: Metric sensitivity (stall thresholds 100/200/300/500 ms + p95/p99 + Andes QoE)

All outputs are written under `results_sim/`.
Usage:
    python3 experiments/run_sim_tier2.py
    python3 experiments/run_sim_tier2.py --only b2,b4,b5,b7,c2,e1,e3
    python3 experiments/run_sim_tier2.py --only c1,c3,a7,b3
"""
from __future__ import annotations

import argparse
import csv
import math
import random
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import controller as C
import metrics as M
import netmodel as N
import pacer
import sim as S
import stats as ST
import tokentrace as T

OUT_DIR = ROOT / "results_sim"


def _load_medium_traces() -> List[T.TokenTrace]:
    paths = sorted((ROOT / "traces").glob("*medium*.json"))
    if not paths:
        paths = sorted((ROOT / "traces_synthetic").glob("*medium*.json"))
    return [T.load_trace(p) for p in paths]


def _write_csv(path: Path, rows: List[Dict[str, object]]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def _mean_ci(vals: Sequence[float], seed: int = 42, n_boot: int = 2000) -> Tuple[float, float, float]:
    return ST.bootstrap_ci95(vals, n_boot=n_boot, seed=seed)


# ---------------------------------------------------------------------------
# B2: Rule-by-rule ablation
# ---------------------------------------------------------------------------
class _NoHolesFirstAdaptive(C.AdaptiveController):
    """Ablation variant: identical to AdaptiveController except holes-first packing is disabled."""

    def select_tokens(self, est, unacked_older, newest, confirmed_holes=()):
        k_capped = self.choose_k(est, unacked_older, newest, confirmed_holes)
        picked: List[int] = []
        for i in reversed(unacked_older):
            if len(picked) >= k_capped:
                break
            if i != newest:
                picked.append(i)
        return sorted(picked + [newest]), k_capped


def run_b2(traces: Sequence[T.TokenTrace], base_cfg: C.ControllerConfig) -> None:
    t0 = time.perf_counter()
    conds = [6, 7, 10]
    variants = [
        "full",
        "no_burst_term",
        "no_buffer_scaling",
        "no_holes_first",
        "no_rate_limiter",
        "b1",
        "dup",
    ]
    rows: List[Dict[str, object]] = []
    orig_make = S._make_v2_controller_and_pacing

    for cid in conds:
        cond = N.condition_by_id(cid)
        for v in variants:
            stalls, reds, wire_bpts, p99s = [], [], [], []
            for idx, seed in enumerate(C.EVAL_SEEDS):
                tr = traces[idx % len(traces)]
                cfg = C.ControllerConfig(**asdict(base_cfg))
                if v == "no_burst_term":
                    cfg.burst_mult = 0.0
                    res = S.run_udp_v2(tr, cond, seed=seed, mode="full", cfg=cfg, paced=True)
                elif v == "no_buffer_scaling":
                    res = S.run_udp_v2(tr, cond, seed=seed, mode="adaptive_only", cfg=cfg, paced=True)
                elif v == "no_rate_limiter":
                    cfg.rate_limit_bps = 0.0
                    res = S.run_udp_v2(tr, cond, seed=seed, mode="full", cfg=cfg, paced=True)
                elif v == "no_holes_first":
                    def _patched_make(mode, c, paced_override=None):
                        if mode == "full":
                            return _NoHolesFirstAdaptive(c, buffer_aware=True), True
                        return orig_make(mode, c, paced_override)
                    S._make_v2_controller_and_pacing = _patched_make
                    try:
                        res = S.run_udp_v2(tr, cond, seed=seed, mode="full", cfg=cfg, paced=True)
                    finally:
                        S._make_v2_controller_and_pacing = orig_make
                else:
                    res = S.run_udp_v2(tr, cond, seed=seed, mode=v, cfg=cfg, paced=True)
                m = res.metrics()
                stalls.append(float(m["stall_ratio"]))
                reds.append(float(m["redundancy"]))
                wire_bpts.append(float(m["wire_bytes_per_token"]))
                p99s.append(float(m["gap_p99_ms"]))
            sm, slo, shi = _mean_ci(stalls, seed=10 + cid)
            rm, rlo, rhi = _mean_ci(reds, seed=20 + cid)
            rows.append({
                "cond": cid,
                "cond_label": cond.label(),
                "variant": v,
                "n": len(C.EVAL_SEEDS),
                "stall_mean_pct": round(sm * 100.0, 4),
                "stall_ci_lo_pct": round(slo * 100.0, 4),
                "stall_ci_hi_pct": round(shi * 100.0, 4),
                "redundancy_mean": round(rm, 4),
                "redundancy_ci_lo": round(rlo, 4),
                "redundancy_ci_hi": round(rhi, 4),
                "wire_bpt": round(sum(wire_bpts) / len(wire_bpts), 2),
                "gap_p99_ms": round(sum(p99s) / len(p99s), 2),
            })
    _write_csv(OUT_DIR / "b2_rule_ablation.csv", rows)
    print(f"B2 done in {time.perf_counter() - t0:.1f}s")


# ---------------------------------------------------------------------------
# B3: Non-stationary changing network state (0% -> 5% -> 15% with 1/3/10s dwell)
# ---------------------------------------------------------------------------
def _make_cond(
    cid: int,
    name: str,
    rtt_ms: float,
    jitter_ms: float,
    loss: float,
    burst: float,
    bw_mbps: Optional[float] = None,
) -> N.Condition:
    if loss <= 0.0:
        lm = "none"
    elif burst > 1.0:
        lm = "ge"
    else:
        lm = "bernoulli"
    return N.Condition(
        id=cid,
        name=name,
        loss_model=lm,
        loss=loss,
        burst=burst,
        rtt_ms=rtt_ms,
        bw_mbps=bw_mbps,
        jitter_ms=jitter_ms,
        queue_bytes=None,
    )


class _CustomLinkBase:
    def __init__(self):
        self.sent = 0
        self.dropped = 0
        self.bytes_sent = 0

    @property
    def loss_rate_measured(self) -> float:
        return (self.dropped / self.sent) if self.sent else 0.0


class _SwitchingPath(N.Path):
    """Time-varying Gilbert-Elliott path switching loss schedule every `dwell_s`."""

    def __init__(self, cond: N.Condition, seed: int, dwell_s: float, schedule_pcts=(0.0, 5.0, 15.0)):
        super().__init__(cond, seed)
        self._dwell_s = dwell_s
        self._subpaths = []
        for idx, lp in enumerate(schedule_pcts):
            sc = _make_cond(
                cid=900 + idx,
                name=f"phase_{lp}",
                rtt_ms=cond.rtt_ms,
                jitter_ms=cond.jitter_ms,
                loss=lp / 100.0,
                burst=4.0 if lp > 0 else 1.0,
                bw_mbps=cond.bw_mbps,
            )
            self._subpaths.append(N.Path(sc, seed * 31 + idx + 1))

        class _ProxyLink(_CustomLinkBase):
            def __init__(self, sublinks, dwell):
                super().__init__()
                self._sublinks = sublinks
                self._dwell = dwell

            def send(self, send_t: float, size_bytes: int) -> Optional[float]:
                self.sent += 1
                self.bytes_sent += size_bytes
                phase = int(send_t // self._dwell) % len(self._sublinks)
                res = self._sublinks[phase].send(send_t, size_bytes)
                if res is None:
                    self.dropped += 1
                return res

        self.fwd = _ProxyLink([p.fwd for p in self._subpaths], dwell_s)
        self.rev = _ProxyLink([p.rev for p in self._subpaths], dwell_s)


def run_b3(traces: Sequence[T.TokenTrace], base_cfg: C.ControllerConfig) -> None:
    t0 = time.perf_counter()
    long_paths = sorted((ROOT / "traces").glob("*long*.json"))
    tr = T.load_trace(long_paths[0]) if long_paths else traces[0]
    base_cond = _make_cond(900, "switching", rtt_ms=50.0, jitter_ms=5.0, loss=0.05, burst=4.0)
    orig_path_cls = S.Path

    rows: List[Dict[str, object]] = []
    for dwell_s in (1.0, 3.0, 10.0):
        speed = 0.25 if dwell_s >= 10.0 else 0.5
        for proto in ("tcp", "dup", "eloquent", "full", "b1"):
            stalls, reds, mean_ks = [], [], []
            for seed in C.EVAL_SEEDS[:20]:
                def _make_path(c, s):
                    return _SwitchingPath(c, s, dwell_s=dwell_s)
                S.Path = _make_path
                try:
                    if proto == "tcp":
                        res = S.run_tcp(tr, base_cond, seed=seed, speed=speed, cfg=base_cfg, paced=True)
                    else:
                        res = S.run_udp_v2(tr, base_cond, seed=seed, mode=proto, cfg=base_cfg, speed=speed, paced=True)
                finally:
                    S.Path = orig_path_cls
                m = res.metrics()
                stalls.append(float(m["stall_ratio"]))
                reds.append(float(m["redundancy"]))
                mean_ks.append(float(res.extra.get("mean_k", 0.0)))
            sm, slo, shi = _mean_ci(stalls, seed=int(dwell_s * 10))
            rm, rlo, rhi = _mean_ci(reds, seed=int(dwell_s * 20))
            rows.append({
                "dwell_s": dwell_s,
                "protocol": proto,
                "n": 20,
                "stall_mean_pct": round(sm * 100.0, 4),
                "stall_ci_lo_pct": round(slo * 100.0, 4),
                "stall_ci_hi_pct": round(shi * 100.0, 4),
                "redundancy_mean": round(rm, 4),
                "mean_k": round(sum(mean_ks) / len(mean_ks), 3),
            })
    _write_csv(OUT_DIR / "b3_changing_state.csv", rows)
    print(f"B3 done in {time.perf_counter() - t0:.1f}s")


# ---------------------------------------------------------------------------
# B4: Estimator accuracy (windows 16, 32, 64, 128 packets vs ground truth)
# ---------------------------------------------------------------------------
def run_b4(traces: Sequence[T.TokenTrace], base_cfg: C.ControllerConfig) -> None:
    t0 = time.perf_counter()
    rows: List[Dict[str, object]] = []
    for cid in (4, 6, 7, 10):
        cond = N.condition_by_id(cid)
        true_p = cond.loss
        true_b = cond.burst
        for win in (16, 32, 64, 128):
            p_errs, b_errs = [], []
            cfg_w = C.ControllerConfig(**asdict(base_cfg))
            cfg_w.loss_window = win
            for seed in range(30):
                path = N.Path(cond, seed=seed)
                est = C.NetworkEstimator(cfg_w)
                for i in range(400):
                    arr = path.fwd.send(i * 0.012, 60)
                    est.observe_packet(arr is None)
                    if i >= 100:
                        p_errs.append(abs(est.p_est - true_p))
                        b_errs.append(abs(est.effective_burst - true_b))
            pm, plo, phi = _mean_ci(p_errs, seed=win + cid)
            bm, blo, bhi = _mean_ci(b_errs, seed=win + cid + 100)
            rows.append({
                "cond": cid,
                "cond_label": cond.label(),
                "true_loss_pct": round(true_p * 100.0, 2),
                "true_burst": true_b,
                "loss_window": win,
                "p_mae_pct": round(pm * 100.0, 4),
                "p_mae_ci_lo_pct": round(plo * 100.0, 4),
                "p_mae_ci_hi_pct": round(phi * 100.0, 4),
                "burst_mae": round(bm, 4),
                "burst_mae_ci_lo": round(blo, 4),
                "burst_mae_ci_hi": round(bhi, 4),
            })
    _write_csv(OUT_DIR / "b4_estimator_accuracy.csv", rows)
    print(f"B4 done in {time.perf_counter() - t0:.1f}s")


# ---------------------------------------------------------------------------
# B5: Parameter sensitivity (+/-50%)
# ---------------------------------------------------------------------------
def run_b5(traces: Sequence[T.TokenTrace], base_cfg: C.ControllerConfig) -> None:
    t0 = time.perf_counter()
    sweeps = [
        ("baseline", {}),
        ("loss_floor_-50%", {"loss_floor": base_cfg.loss_floor * 0.5}),
        ("loss_floor_+50%", {"loss_floor": base_cfg.loss_floor * 1.5}),
        ("burst_mult_-50%", {"burst_mult": base_cfg.burst_mult * 0.5}),
        ("burst_mult_+50%", {"burst_mult": base_cfg.burst_mult * 1.5}),
        ("buf_thresh_-50%", {"buf_low_ms": base_cfg.buf_low_ms * 0.5, "buf_high_ms": base_cfg.buf_high_ms * 0.5}),
        ("buf_thresh_+50%", {"buf_low_ms": base_cfg.buf_low_ms * 1.5, "buf_high_ms": base_cfg.buf_high_ms * 1.5}),
        ("k_max_-50%", {"k_max": max(2, int(round(base_cfg.k_max * 0.5)))}),
        ("k_max_+50%", {"k_max": min(9, int(round(base_cfg.k_max * 1.5)))}),
    ]
    rows: List[Dict[str, object]] = []
    for cid in (6, 7, 10):
        cond = N.condition_by_id(cid)
        for label, overrides in sweeps:
            cfg = C.ControllerConfig(**asdict(base_cfg))
            for k, val in overrides.items():
                setattr(cfg, k, val)
            for proto in ("full", "b1"):
                stalls, reds = [], []
                for idx, seed in enumerate(C.EVAL_SEEDS):
                    res = S.run_udp_v2(traces[idx % len(traces)], cond, seed=seed, mode=proto, cfg=cfg, paced=True)
                    m = res.metrics()
                    stalls.append(float(m["stall_ratio"]))
                    reds.append(float(m["redundancy"]))
                sm, slo, shi = _mean_ci(stalls, seed=cid + 7)
                rm, rlo, rhi = _mean_ci(reds, seed=cid + 17)
                rows.append({
                    "cond": cid,
                    "cond_label": cond.label(),
                    "protocol": proto,
                    "perturbation": label,
                    "n": len(C.EVAL_SEEDS),
                    "stall_mean_pct": round(sm * 100.0, 4),
                    "stall_ci_lo_pct": round(slo * 100.0, 4),
                    "stall_ci_hi_pct": round(shi * 100.0, 4),
                    "redundancy_mean": round(rm, 4),
                })
    _write_csv(OUT_DIR / "b5_param_sensitivity.csv", rows)
    print(f"B5 done in {time.perf_counter() - t0:.1f}s")


# ---------------------------------------------------------------------------
# B7: Early-stream loss (force losses in first 1, 5, 10 packets; initial k=0,1,2)
# ---------------------------------------------------------------------------
class _EarlyLossPath(N.Path):
    def __init__(self, cond: N.Condition, seed: int, drop_first_n: int):
        super().__init__(cond, seed)
        orig_fwd = self.fwd

        class _DropFirstLink(_CustomLinkBase):
            def __init__(self):
                super().__init__()
                self._count = 0

            def send(self, send_t: float, size_bytes: int) -> Optional[float]:
                self.sent += 1
                self.bytes_sent += size_bytes
                idx = self._count
                self._count += 1
                if idx < drop_first_n:
                    self.dropped += 1
                    return None
                res = orig_fwd.send(send_t, size_bytes)
                if res is None:
                    self.dropped += 1
                return res

        self.fwd = _DropFirstLink()


def run_b7(traces: Sequence[T.TokenTrace], base_cfg: C.ControllerConfig) -> None:
    t0 = time.perf_counter()
    cond = N.condition_by_id(6)
    orig_path_cls = S.Path
    orig_make = S._make_v2_controller_and_pacing
    rows: List[Dict[str, object]] = []

    for drop_n in (1, 5, 10):
        for init_k in (0, 1, 2):
            stalls, ttfts, reds = [], [], []
            for idx, seed in enumerate(C.EVAL_SEEDS):
                tr = traces[idx % len(traces)]

                class _WarmStartB1(C.RevisedAdaptiveController):
                    def choose_k(self, est, unacked_older, newest, confirmed_holes=()):
                        if newest < 16:
                            return max(init_k, super().choose_k(est, unacked_older, newest, confirmed_holes))
                        return super().choose_k(est, unacked_older, newest, confirmed_holes)

                S.Path = lambda c, s: _EarlyLossPath(c, s, drop_first_n=drop_n)
                S._make_v2_controller_and_pacing = lambda mode, c, paced_override=None: (_WarmStartB1(c, buffer_aware=True), True)
                try:
                    res = S.run_udp_v2(tr, cond, seed=seed, mode="b1", cfg=base_cfg, paced=True)
                finally:
                    S.Path = orig_path_cls
                    S._make_v2_controller_and_pacing = orig_make
                m = res.metrics()
                stalls.append(float(m["stall_ratio"]))
                ttfts.append(float(m["ttft_s"]))
                reds.append(float(m["redundancy"]))
            sm, slo, shi = _mean_ci(stalls, seed=drop_n * 10 + init_k)
            tm, tlo, thi = _mean_ci(ttfts, seed=drop_n * 20 + init_k)
            rows.append({
                "drop_first_n": drop_n,
                "initial_k": init_k,
                "n": len(C.EVAL_SEEDS),
                "ttft_mean_ms": round(tm * 1000.0, 2),
                "ttft_ci_lo_ms": round(tlo * 1000.0, 2),
                "ttft_ci_hi_ms": round(thi * 1000.0, 2),
                "stall_mean_pct": round(sm * 100.0, 4),
                "stall_ci_lo_pct": round(slo * 100.0, 4),
                "stall_ci_hi_pct": round(shi * 100.0, 4),
                "redundancy_mean": round(sum(reds) / len(reds), 4),
            })
    _write_csv(OUT_DIR / "b7_early_loss.csv", rows)
    print(f"B7 done in {time.perf_counter() - t0:.1f}s")


# ---------------------------------------------------------------------------
# C1: Loss x burst grid heatmap
# ---------------------------------------------------------------------------
def run_c1(traces: Sequence[T.TokenTrace], base_cfg: C.ControllerConfig) -> None:
    t0 = time.perf_counter()
    losses = [0.5, 1.0, 2.0, 5.0, 10.0, 15.0]
    bursts = [1.0, 2.0, 4.0, 8.0, 16.0]
    protos = ["tcp", "dup", "fixed2", "eloquent", "full", "b1"]
    seeds = C.EVAL_SEEDS[:15]  # 30 cells * 6 protos * 15 = 2,700 runs (~25s)
    rows: List[Dict[str, object]] = []
    winners: List[Dict[str, object]] = []

    for lp in losses:
        for b in bursts:
            cond = _make_cond(
                cid=800,
                name=f"c1_l{lp}_b{b}",
                rtt_ms=50.0,
                jitter_ms=5.0,
                loss=lp / 100.0,
                burst=b,
            )
            cell_scores = []
            for proto in protos:
                stalls, reds = [], []
                for idx, seed in enumerate(seeds):
                    tr = traces[idx % len(traces)]
                    if proto == "tcp":
                        res = S.run_tcp(tr, cond, seed=seed, cfg=base_cfg, paced=True)
                    else:
                        res = S.run_udp_v2(tr, cond, seed=seed, mode=proto, cfg=base_cfg, paced=True)
                    m = res.metrics()
                    stalls.append(float(m["stall_ratio"]))
                    reds.append(float(m["redundancy"]))
                ms = sum(stalls) / len(stalls)
                mr = sum(reds) / len(reds)
                rows.append({
                    "loss_pct": lp,
                    "mean_burst": b,
                    "protocol": proto,
                    "n": len(seeds),
                    "stall_mean_pct": round(ms * 100.0, 4),
                    "redundancy_mean": round(mr, 4),
                })
                cell_scores.append((ms, mr, proto))
            # Best protocol: lowest stall; if within 0.05% stall of best, pick lowest redundancy
            min_s = min(c[0] for c in cell_scores)
            near_best = [c for c in cell_scores if c[0] <= min_s + 0.0005]
            near_best.sort(key=lambda c: (c[1], c[0]))
            best = near_best[0]
            winners.append({
                "loss_pct": lp,
                "mean_burst": b,
                "best_protocol": best[2],
                "best_stall_pct": round(best[0] * 100.0, 4),
                "best_redundancy": round(best[1], 4),
                "tcp_stall_pct": round(next(c[0] for c in cell_scores if c[2] == "tcp") * 100.0, 4),
                "b1_stall_pct": round(next(c[0] for c in cell_scores if c[2] == "b1") * 100.0, 4),
                "b1_redundancy": round(next(c[1] for c in cell_scores if c[2] == "b1"), 4),
            })

    _write_csv(OUT_DIR / "c1_loss_burst_grid.csv", rows)
    _write_csv(OUT_DIR / "c1_loss_burst_winners.csv", winners)
    print(f"C1 done in {time.perf_counter() - t0:.1f}s")


# ---------------------------------------------------------------------------
# C2: RTT sweep (10..400 ms at 5% bursty loss)
# ---------------------------------------------------------------------------
def run_c2(traces: Sequence[T.TokenTrace], base_cfg: C.ControllerConfig) -> None:
    t0 = time.perf_counter()
    rtts = [10.0, 20.0, 50.0, 100.0, 200.0, 300.0, 400.0]
    protos = ["tcp", "retx_only", "dup", "fixed2", "eloquent", "full", "b1"]
    rows: List[Dict[str, object]] = []
    for rtt in rtts:
        cond = _make_cond(810, f"rtt_{int(rtt)}", rtt_ms=rtt, jitter_ms=min(10.0, rtt * 0.1), loss=0.05, burst=4.0)
        for proto in protos:
            stalls, reds = [], []
            for idx, seed in enumerate(C.EVAL_SEEDS):
                tr = traces[idx % len(traces)]
                if proto == "tcp":
                    res = S.run_tcp(tr, cond, seed=seed, cfg=base_cfg, paced=True)
                else:
                    res = S.run_udp_v2(tr, cond, seed=seed, mode=proto, cfg=base_cfg, paced=True)
                m = res.metrics()
                stalls.append(float(m["stall_ratio"]))
                reds.append(float(m["redundancy"]))
            sm, slo, shi = _mean_ci(stalls, seed=int(rtt))
            rm, rlo, rhi = _mean_ci(reds, seed=int(rtt) + 500)
            rows.append({
                "rtt_ms": rtt,
                "protocol": proto,
                "n": len(C.EVAL_SEEDS),
                "stall_mean_pct": round(sm * 100.0, 4),
                "stall_ci_lo_pct": round(slo * 100.0, 4),
                "stall_ci_hi_pct": round(shi * 100.0, 4),
                "redundancy_mean": round(rm, 4),
                "redundancy_ci_lo": round(rlo, 4),
                "redundancy_ci_hi": round(rhi, 4),
            })
    _write_csv(OUT_DIR / "c2_rtt_sweep.csv", rows)
    print(f"C2 done in {time.perf_counter() - t0:.1f}s")


# ---------------------------------------------------------------------------
# C3: Time-based burst loss (continuous-time bad periods 50, 100, 250, 500 ms)
# ---------------------------------------------------------------------------
class _TimeBasedLossPath(N.Path):
    """Continuous-time 2-state Markov loss channel (removes packet-count bias)."""

    def __init__(self, cond: N.Condition, seed: int, bad_ms: float, target_loss: float = 0.05):
        super().__init__(cond, seed)
        rng = random.Random(seed ^ 0x5A3C9E1)
        bad_s = bad_ms / 1000.0
        good_s = bad_s * (1.0 - target_loss) / max(1e-6, target_loss)
        intervals: List[Tuple[float, float]] = []
        t = 0.0
        in_bad = rng.random() < target_loss
        while t < 120.0:
            dur = rng.expovariate(1.0 / (bad_s if in_bad else good_s))
            if in_bad:
                intervals.append((t, t + dur))
            t += dur
            in_bad = not in_bad

        def _is_bad(ts: float) -> bool:
            lo, hi = 0, len(intervals) - 1
            while lo <= hi:
                mid = (lo + hi) // 2
                a, b = intervals[mid]
                if a <= ts <= b:
                    return True
                if ts < a:
                    hi = mid - 1
                else:
                    lo = mid + 1
            return False

        class _TimeLink(_CustomLinkBase):
            def __init__(self, j_seed: int):
                super().__init__()
                self._rng_j = random.Random(j_seed)

            def send(self, send_t: float, size_bytes: int) -> Optional[float]:
                self.sent += 1
                self.bytes_sent += size_bytes
                if _is_bad(send_t):
                    self.dropped += 1
                    return None
                owd = (cond.rtt_ms / 2000.0) + self._rng_j.gauss(0.0, cond.jitter_ms / 1000.0)
                return send_t + max(0.001, owd)

        self.fwd = _TimeLink(seed ^ 0x1F2E3D4)
        self.rev = _TimeLink(seed ^ 0x9E8D7C6)


def run_c3(traces: Sequence[T.TokenTrace], base_cfg: C.ControllerConfig) -> None:
    t0 = time.perf_counter()
    orig_path_cls = S.Path
    cond = _make_cond(820, "time_burst", rtt_ms=50.0, jitter_ms=5.0, loss=0.05, burst=4.0)
    rows: List[Dict[str, object]] = []
    for bad_ms in (50.0, 100.0, 250.0, 500.0):
        for proto in ("tcp", "retx_only", "dup", "eloquent", "full", "b1"):
            stalls, reds = [], []
            for idx, seed in enumerate(C.EVAL_SEEDS):
                tr = traces[idx % len(traces)]
                S.Path = lambda c, s: _TimeBasedLossPath(c, s, bad_ms=bad_ms, target_loss=0.05)
                try:
                    if proto == "tcp":
                        res = S.run_tcp(tr, cond, seed=seed, cfg=base_cfg, paced=True)
                    else:
                        res = S.run_udp_v2(tr, cond, seed=seed, mode=proto, cfg=base_cfg, paced=True)
                finally:
                    S.Path = orig_path_cls
                m = res.metrics()
                stalls.append(float(m["stall_ratio"]))
                reds.append(float(m["redundancy"]))
            sm, slo, shi = _mean_ci(stalls, seed=int(bad_ms))
            rm, _, _ = _mean_ci(reds, seed=int(bad_ms) + 77)
            rows.append({
                "bad_period_ms": bad_ms,
                "protocol": proto,
                "n": len(C.EVAL_SEEDS),
                "stall_mean_pct": round(sm * 100.0, 4),
                "stall_ci_lo_pct": round(slo * 100.0, 4),
                "stall_ci_hi_pct": round(shi * 100.0, 4),
                "redundancy_mean": round(rm, 4),
            })
    _write_csv(OUT_DIR / "c3_time_based_burst.csv", rows)
    print(f"C3 done in {time.perf_counter() - t0:.1f}s")


# ---------------------------------------------------------------------------
# A7: Eloquent original 100 ms two-state loss settings (RTT 100 & 400 ms)
# ---------------------------------------------------------------------------
class _EloquentSlotPath(N.Path):
    """Discrete 100 ms time-slot 2-state Markov chain matching Eloquent [1] (p, q)."""

    def __init__(self, cond: N.Condition, seed: int, p_stay_good: float, q_stay_bad: float, slot_s: float = 0.1):
        super().__init__(cond, seed)
        rng = random.Random(seed ^ 0x771199)
        n_slots = int(120.0 / slot_s)
        states = [False] * n_slots
        pi_bad = (1.0 - p_stay_good) / max(1e-9, (1.0 - p_stay_good) + (1.0 - q_stay_bad))
        bad = rng.random() < pi_bad
        for i in range(n_slots):
            states[i] = bad
            if bad:
                bad = rng.random() < q_stay_bad
            else:
                bad = rng.random() >= p_stay_good

        class _SlotLink(_CustomLinkBase):
            def __init__(self, j_seed: int):
                super().__init__()
                self._rng_j = random.Random(j_seed)

            def send(self, send_t: float, size_bytes: int) -> Optional[float]:
                self.sent += 1
                self.bytes_sent += size_bytes
                slot = min(len(states) - 1, max(0, int(send_t / slot_s)))
                if states[slot]:
                    self.dropped += 1
                    return None
                owd = (cond.rtt_ms / 2000.0) + self._rng_j.gauss(0.0, cond.jitter_ms / 1000.0)
                return send_t + max(0.001, owd)

        self.fwd = _SlotLink(seed ^ 0x334455)
        self.rev = _SlotLink(seed ^ 0x667788)


def run_a7(traces: Sequence[T.TokenTrace], base_cfg: C.ControllerConfig) -> None:
    t0 = time.perf_counter()
    orig_path_cls = S.Path
    settings = [
        ("p0.9_q0.5", 0.9, 0.5),
        ("p0.5_q0.5", 0.5, 0.5),
        ("p0.9_q0.8", 0.9, 0.8),
    ]
    rows: List[Dict[str, object]] = []
    for label, p_g, q_b in settings:
        for rtt in (100.0, 400.0):
            cond = _make_cond(830, f"a7_{label}_{int(rtt)}", rtt_ms=rtt, jitter_ms=5.0, loss=0.1, burst=4.0)
            for proto in ("tcp", "dup", "eloquent", "full", "b1"):
                stalls, reds = [], []
                for idx, seed in enumerate(C.EVAL_SEEDS):
                    tr = traces[idx % len(traces)]
                    S.Path = lambda c, s: _EloquentSlotPath(c, s, p_stay_good=p_g, q_stay_bad=q_b)
                    try:
                        if proto == "tcp":
                            res = S.run_tcp(tr, cond, seed=seed, cfg=base_cfg, paced=True)
                        else:
                            res = S.run_udp_v2(tr, cond, seed=seed, mode=proto, cfg=base_cfg, paced=True)
                    finally:
                        S.Path = orig_path_cls
                    m = res.metrics()
                    stalls.append(float(m["stall_ratio"]))
                    reds.append(float(m["redundancy"]))
                sm, slo, shi = _mean_ci(stalls, seed=int(rtt) + 3)
                rm, _, _ = _mean_ci(reds, seed=int(rtt) + 13)
                rows.append({
                    "setting": label,
                    "p_stay_good": p_g,
                    "q_stay_bad": q_b,
                    "rtt_ms": rtt,
                    "protocol": proto,
                    "n": len(C.EVAL_SEEDS),
                    "stall_mean_pct": round(sm * 100.0, 4),
                    "stall_ci_lo_pct": round(slo * 100.0, 4),
                    "stall_ci_hi_pct": round(shi * 100.0, 4),
                    "redundancy_mean": round(rm, 4),
                })
    _write_csv(OUT_DIR / "a7_eloquent_original.csv", rows)
    print(f"A7 done in {time.perf_counter() - t0:.1f}s")


# ---------------------------------------------------------------------------
# E1: Pacing trade-off grid (ratio 0.7..1.0 x prebuf 0..500 ms)
# ---------------------------------------------------------------------------
def run_e1(traces: Sequence[T.TokenTrace], base_cfg: C.ControllerConfig) -> None:
    t0 = time.perf_counter()
    ratios = [0.7, 0.8, 0.9, 1.0]
    prebufs = [0.0, 50.0, 100.0, 200.0, 500.0]
    protos = ["tcp", "dup", "eloquent", "full", "b1"]
    rows: List[Dict[str, object]] = []
    for cid in (1, 6, 10):
        cond = N.condition_by_id(cid)
        cached: Dict[str, List[Tuple[T.TokenTrace, S.RunResult]]] = {}
        for proto in protos:
            lst = []
            for idx, seed in enumerate(C.EVAL_SEEDS):
                tr = traces[idx % len(traces)]
                if proto == "tcp":
                    res = S.run_tcp(tr, cond, seed=seed, cfg=base_cfg, paced=False)
                else:
                    res = S.run_udp_v2(tr, cond, seed=seed, mode=proto, cfg=base_cfg, paced=False)
                lst.append((tr, res))
            cached[proto] = lst

        for ratio in ratios:
            for pb in prebufs:
                for proto in protos:
                    stalls, ttfts, ttlts = [], [], []
                    for tr, res in cached[proto]:
                        arr = res.log.display_t
                        pr = pacer.pace_timeline(arr, max(1.0, tr.mean_rate_tps() * ratio), pb)
                        log_p = M.SessionLog(
                            request_t=res.log.request_t,
                            gen_t=res.log.gen_t,
                            display_t=pr.display_t,
                            bytes_sent=res.log.bytes_sent,
                            unique_bytes=res.log.unique_bytes,
                        )
                        mp = M.compute_metrics(log_p, res.ideal_t)
                        stalls.append(float(mp["stall_ratio"]))
                        ttfts.append(float(mp["ttft_s"]))
                        ttlts.append(float(mp["ttlt_s"]))
                    rows.append({
                        "cond": cid,
                        "cond_label": cond.label(),
                        "protocol": proto,
                        "pacing_ratio": ratio,
                        "prebuf_ms": pb,
                        "n": len(C.EVAL_SEEDS),
                        "stall_mean_pct": round(sum(stalls) / len(stalls) * 100.0, 4),
                        "ttft_mean_ms": round(sum(ttfts) / len(ttfts) * 1000.0, 2),
                        "ttlt_mean_s": round(sum(ttlts) / len(ttlts), 3),
                    })
    _write_csv(OUT_DIR / "e1_pacing_tradeoff.csv", rows)
    print(f"E1 done in {time.perf_counter() - t0:.1f}s")


# ---------------------------------------------------------------------------
# E3: Metric sensitivity (stall thresholds 100/200/300/500 ms + p95/p99 + QoE)
# ---------------------------------------------------------------------------
def _stall_ratio_at_threshold(disp_t: Sequence[float], gen_t: Sequence[float], thresh_s: float) -> float:
    finite = [t for t in disp_t if t is not None and math.isfinite(t)]
    if len(finite) < 2:
        return 0.0
    span = finite[-1] - finite[0]
    if span <= 0:
        return 0.0
    gaps = [b - a for a, b in zip(finite, finite[1:])]
    ggaps = [b - a for a, b in zip(gen_t[:len(finite)], gen_t[1:len(finite)])]
    stalled = [max(0.0, g - max(gg, thresh_s)) for g, gg in zip(gaps, ggaps)]
    return sum(stalled) / span


def run_e3(traces: Sequence[T.TokenTrace], base_cfg: C.ControllerConfig) -> None:
    t0 = time.perf_counter()
    protos = ["tcp", "retx_only", "dup", "fixed2", "eloquent", "full", "b1"]
    rows: List[Dict[str, object]] = []
    for cid in (6, 7, 10):
        cond = N.condition_by_id(cid)
        for proto in protos:
            s100, s200, s300, s500, p95s, p99s, qoes = [], [], [], [], [], [], []
            for idx, seed in enumerate(C.EVAL_SEEDS):
                tr = traces[idx % len(traces)]
                if proto == "tcp":
                    res = S.run_tcp(tr, cond, seed=seed, cfg=base_cfg, paced=True)
                else:
                    res = S.run_udp_v2(tr, cond, seed=seed, mode=proto, cfg=base_cfg, paced=True)
                m = res.metrics()
                gen = tr.gen_times(1.0)
                s100.append(_stall_ratio_at_threshold(res.log.display_t, gen, 0.100))
                s200.append(_stall_ratio_at_threshold(res.log.display_t, gen, 0.200))
                s300.append(_stall_ratio_at_threshold(res.log.display_t, gen, 0.300))
                s500.append(_stall_ratio_at_threshold(res.log.display_t, gen, 0.500))
                p95s.append(float(m["gap_p95_ms"]))
                p99s.append(float(m["gap_p99_ms"]))
                qoes.append(float(m["qoe"]))
            rows.append({
                "cond": cid,
                "cond_label": cond.label(),
                "protocol": proto,
                "n": len(C.EVAL_SEEDS),
                "stall_100ms_pct": round(sum(s100) / len(s100) * 100.0, 4),
                "stall_200ms_pct": round(sum(s200) / len(s200) * 100.0, 4),
                "stall_300ms_pct": round(sum(s300) / len(s300) * 100.0, 4),
                "stall_500ms_pct": round(sum(s500) / len(s500) * 100.0, 4),
                "gap_p95_ms": round(sum(p95s) / len(p95s), 2),
                "gap_p99_ms": round(sum(p99s) / len(p99s), 2),
                "andes_qoe": round(sum(qoes) / len(qoes), 4),
            })
    _write_csv(OUT_DIR / "e3_metric_sensitivity.csv", rows)
    print(f"E3 done in {time.perf_counter() - t0:.1f}s")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="b2,b3,b4,b5,b7,c1,c2,c3,a7,e1,e3")
    args = ap.parse_args()
    wanted = {x.strip().lower() for x in args.only.split(",") if x.strip()}

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    traces = _load_medium_traces()
    base_cfg = C.ControllerConfig.from_json(str(ROOT / "configs" / "pub_controller.json"))

    dispatch = {
        "b2": run_b2,
        "b3": run_b3,
        "b4": run_b4,
        "b5": run_b5,
        "b7": run_b7,
        "c1": run_c1,
        "c2": run_c2,
        "c3": run_c3,
        "a7": run_a7,
        "e1": run_e1,
        "e3": run_e3,
    }
    for name in ("b2", "b3", "b4", "b5", "b7", "c1", "c2", "c3", "a7", "e1", "e3"):
        if name in wanted:
            dispatch[name](traces, base_cfg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
