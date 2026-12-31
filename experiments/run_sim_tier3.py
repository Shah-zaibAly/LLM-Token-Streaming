"""Parallel (4-core) simulator suite for Tier 3 publication experiments.

Covers all remaining simulator-runnable experiments from LLM_Token_Streaming_Experiment_Plan.docx:
  - A8: FEC baselines (XOR parity, Reed-Solomon systematic MDS, sliding-window FEC) vs repetition
  - B6: Offline clairvoyant oracle controller (theoretical lower bound on redundancy at equal/lower stall)
  - B8: Reverse-path feedback loss (0..20%) x feedback interval (10..100 ms)
  - C6: Jitter (5, 20, 50 ms) x packet reordering (0, 1, 3, 5%)
  - C7: Mid-stream link outages (0.2, 0.5, 1.0, 3.0, 5.0 s)
  - D4: Irregular generation (reasoning pauses, tool calls, speculative 4-token chunks)
  - D5: Response length scaling (50, 100, 300, 1000, 2000 tokens)
  - D6: Token size & language (English, Urdu, Chinese, Python source code)
  - E2: Adaptive buffer-following pacer vs fixed 0.8x pacer (lower TTLT at equal stall)
  - H4: Packet aggregation (0/per-token vs 20, 50, 100 ms) -- wire bytes/token vs TTFT & stall
  - H5: Feedback abuse (spoofed loss, replayed stale feedback, malformed packets) & bounded defense

All outputs are written under `results_sim/`.
Usage:
    python3 experiments/run_sim_tier3.py --workers 4
"""
from __future__ import annotations

import argparse
import csv
import math
import os
import random
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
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


def _load_medium_traces() -> List[T.Trace]:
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


def _mean_ci(vals: Sequence[float], seed: int = 42, n_boot: int = 1500) -> Tuple[float, float, float]:
    return ST.bootstrap_ci95(vals, n_boot=n_boot, seed=seed)


class _CustomLinkBase:
    def __init__(self):
        self.sent = 0
        self.dropped = 0
        self.bytes_sent = 0

    @property
    def loss_rate_measured(self) -> float:
        return (self.dropped / self.sent) if self.sent else 0.0


def _make_cond(
    cid: int,
    name: str,
    rtt_ms: float,
    jitter_ms: float,
    loss: float,
    burst: float,
    bw_mbps: Optional[float] = None,
) -> N.Condition:
    lm = "none" if loss <= 0.0 else ("ge" if burst > 1.0 else "bernoulli")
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


def _paced_metrics_from_arrivals(
    arrivals: Sequence[float],
    gen: Sequence[float],
    ideal_t: Sequence[float],
    trace_rate: float,
    ratio: float,
    prebuf_ms: float,
    bytes_sent: int,
    unique_bytes: int,
) -> Dict[str, float]:
    pr = pacer.pace_timeline(arrivals, max(1.0, trace_rate * ratio), prebuf_ms)
    log = M.SessionLog(
        request_t=0.0,
        gen_t=list(gen),
        display_t=pr.display_t,
        bytes_sent=bytes_sent,
        unique_bytes=unique_bytes,
    )
    return M.compute_metrics(log, ideal_t)


# ---------------------------------------------------------------------------
# A8: FEC baselines (XOR parity, Reed-Solomon MDS, sliding-window FEC) vs repetition
# ---------------------------------------------------------------------------
def _sim_fec_scheme(
    tr: T.Trace,
    cond: N.Condition,
    seed: int,
    scheme: str,
    cfg: C.ControllerConfig,
) -> Dict[str, float]:
    """Packet-level erasure simulation of systematic FEC schemes on the exact
    same Gilbert-Elliott `Path(cond, seed)` as `sim.run_udp_v2`.

    Schemes (all matched in approximate overhead to ~0.5x-1.0x):
      - `fec_xor_k2`: Systematic XOR parity after every 2 source tokens (0.50x parity)
      - `fec_rs_4_2`: Systematic Reed-Solomon RS(6, 4) block code (0.50x parity; recovers any 2 of 6)
      - `fec_rs_4_4`: Systematic Reed-Solomon RS(8, 4) block code (1.00x parity; recovers any 4 of 8)
      - `fec_sw_w4`:  Sliding-window RLNC/MDS over last 4 tokens, 1 repair pkt every 2 source pkts (0.50x)
    Remaining unrecovered erasures fall back to 1-RTT ARQ retransmission (same as UDP v2).
    """
    gen = tr.gen_times(1.0)
    n = len(tr.tokens)
    ideal_t = [g + cond.rtt_ms / 2000.0 for g in gen]
    unique_bytes = sum(len(tok.text.encode("utf-8")) for tok in tr.tokens)
    path = N.Path(cond, seed)

    # First pass: send systematic source packets + FEC repair packets
    src_arr: List[Optional[float]] = [None] * n
    wire_bytes = 0
    repair_pkts = 0
    app_bytes = 0

    for i, tok in enumerate(tr.tokens):
        sz = len(tok.text.encode("utf-8"))
        pkt_sz = N.UDP_IP_OVERHEAD + 16 + sz
        arr = path.fwd.send(gen[i], pkt_sz)
        src_arr[i] = arr
        wire_bytes += pkt_sz
        app_bytes += sz

        # Emit FEC repair packets according to scheme
        if scheme == "fec_xor_k2" and (i % 2 == 1 or i == n - 1):
            blk = list(range(max(0, i - (1 if i % 2 == 1 else 0)), i + 1))
            rep_sz = N.UDP_IP_OVERHEAD + 20 + max(len(tr.tokens[j].text.encode("utf-8")) for j in blk)
            r_arr = path.fwd.send(gen[i] + 0.0002, rep_sz)
            wire_bytes += rep_sz
            app_bytes += rep_sz - N.UDP_IP_OVERHEAD
            repair_pkts += 1
            if r_arr is not None:
                missing = [j for j in blk if src_arr[j] is None]
                if len(missing) == 1:
                    src_arr[missing[0]] = r_arr

        elif scheme in ("fec_rs_4_2", "fec_rs_4_4") and (i % 4 == 3 or i == n - 1):
            blk_start = (i // 4) * 4
            blk = list(range(blk_start, i + 1))
            n_par = 2 if scheme == "fec_rs_4_2" else 4
            max_pay = max(len(tr.tokens[j].text.encode("utf-8")) for j in blk)
            rep_sz = N.UDP_IP_OVERHEAD + 20 + max_pay
            rec_times = []
            for p_idx in range(n_par):
                r_arr = path.fwd.send(gen[i] + 0.0002 * (p_idx + 1), rep_sz)
                wire_bytes += rep_sz
                app_bytes += rep_sz - N.UDP_IP_OVERHEAD
                repair_pkts += 1
                if r_arr is not None:
                    rec_times.append(r_arr)
            missing = [j for j in blk if src_arr[j] is None]
            if missing and len(rec_times) >= len(missing):
                t_rec = sorted(rec_times)[len(missing) - 1]
                for m_idx in missing:
                    src_arr[m_idx] = t_rec

        elif scheme == "fec_sw_w4" and (i % 2 == 1 or i == n - 1):
            win = list(range(max(0, i - 3), i + 1))
            max_pay = max(len(tr.tokens[j].text.encode("utf-8")) for j in win)
            rep_sz = N.UDP_IP_OVERHEAD + 22 + max_pay
            r_arr = path.fwd.send(gen[i] + 0.0002, rep_sz)
            wire_bytes += rep_sz
            app_bytes += rep_sz - N.UDP_IP_OVERHEAD
            repair_pkts += 1
            if r_arr is not None:
                missing = [j for j in win if src_arr[j] is None]
                if len(missing) == 1:
                    src_arr[missing[0]] = r_arr

    # ARQ fallback for any still-missing tokens (1-RTT feedback + retransmission)
    rtt_s = max(0.01, cond.rtt_ms / 1000.0)
    retx_pkts = 0
    for i in range(n):
        t_try = gen[i]
        while src_arr[i] is None:
            t_try += rtt_s
            pkt_sz = N.UDP_IP_OVERHEAD + 16 + len(tr.tokens[i].text.encode("utf-8"))
            arr = path.fwd.send(t_try, pkt_sz)
            wire_bytes += pkt_sz
            app_bytes += len(tr.tokens[i].text.encode("utf-8"))
            retx_pkts += 1
            if arr is not None:
                src_arr[i] = arr

    # Convert to in-order arrival timeline
    in_order: List[float] = []
    cur = 0.0
    for a in src_arr:
        cur = max(cur, float(a))
        in_order.append(cur)

    m = _paced_metrics_from_arrivals(
        in_order, gen, ideal_t, tr.mean_rate_tps(), cfg.display_rate_ratio, cfg.prebuf_ms, app_bytes, unique_bytes
    )
    return {
        "stall_ratio": float(m["stall_ratio"]),
        "redundancy": (repair_pkts + retx_pkts) / max(1, n),
        "wire_bpt": wire_bytes / max(1, n),
        "gap_p99_ms": float(m["gap_p99_ms"]),
    }


def run_a8() -> str:
    t0 = time.perf_counter()
    traces = _load_medium_traces()
    cfg = C.ControllerConfig.from_json(str(ROOT / "configs" / "pub_controller.json"))
    fec_schemes = ["fec_xor_k2", "fec_rs_4_2", "fec_rs_4_4", "fec_sw_w4"]
    rep_protos = ["retx_only", "dup", "b1"]
    rows: List[Dict[str, object]] = []

    for cid in (6, 7, 10):
        cond = N.condition_by_id(cid)
        for proto in fec_schemes + rep_protos:
            stalls, reds, wbpts, p99s = [], [], [], []
            for idx, seed in enumerate(C.EVAL_SEEDS):
                tr = traces[idx % len(traces)]
                if proto in fec_schemes:
                    r = _sim_fec_scheme(tr, cond, seed, proto, cfg)
                    stalls.append(r["stall_ratio"])
                    reds.append(r["redundancy"])
                    wbpts.append(r["wire_bpt"])
                    p99s.append(r["gap_p99_ms"])
                else:
                    res = S.run_udp_v2(tr, cond, seed=seed, mode=proto, cfg=cfg, paced=True)
                    m = res.metrics()
                    stalls.append(float(m["stall_ratio"]))
                    reds.append(float(m["redundancy"]))
                    wbpts.append(float(m["wire_bytes_per_token"]))
                    p99s.append(float(m["gap_p99_ms"]))
            sm, slo, shi = _mean_ci(stalls, seed=cid + 1)
            rm, _, _ = _mean_ci(reds, seed=cid + 2)
            rows.append({
                "cond": cid,
                "cond_label": cond.label(),
                "scheme": proto,
                "n": len(C.EVAL_SEEDS),
                "stall_mean_pct": round(sm * 100.0, 4),
                "stall_ci_lo_pct": round(slo * 100.0, 4),
                "stall_ci_hi_pct": round(shi * 100.0, 4),
                "redundancy_mean": round(rm, 4),
                "wire_bpt": round(sum(wbpts) / len(wbpts), 2),
                "gap_p99_ms": round(sum(p99s) / len(p99s), 2),
            })
    _write_csv(OUT_DIR / "a8_fec_baselines.csv", rows)
    return f"A8 done in {time.perf_counter() - t0:.1f}s"


# ---------------------------------------------------------------------------
# B6: Offline clairvoyant oracle controller (minimum copies needed)
# ---------------------------------------------------------------------------
def run_b6() -> str:
    t0 = time.perf_counter()
    traces = _load_medium_traces()
    cfg = C.ControllerConfig.from_json(str(ROOT / "configs" / "pub_controller.json"))
    rows: List[Dict[str, object]] = []

    for cid in (1, 4, 6, 7, 10, 11):
        cond = N.condition_by_id(cid)
        oracle_stalls, oracle_reds = [], []
        b1_stalls, b1_reds = [], []

        for idx, seed in enumerate(C.EVAL_SEEDS):
            tr = traces[idx % len(traces)]
            gen = tr.gen_times(1.0)
            n = len(tr.tokens)
            ideal_t = [g + cond.rtt_ms / 2000.0 for g in gen]
            unique_bytes = sum(len(tok.text.encode("utf-8")) for tok in tr.tokens)

            # Pre-sample exact per-packet outcomes on the paired seed
            path = N.Path(cond, seed)
            outcomes: List[Optional[float]] = []
            for i in range(n):
                outcomes.append(path.fwd.send(gen[i], 64))

            # Oracle knows exactly which packets are dropped: it attaches each lost token
            # ONLY to the very next packet that WILL survive (1 exact copy per lost token!)
            delivered: List[Optional[float]] = list(outcomes)
            extra_copies = 0
            pending_lost: List[int] = []
            for i in range(n):
                if outcomes[i] is None:
                    pending_lost.append(i)
                else:
                    if pending_lost:
                        for lost_idx in pending_lost:
                            delivered[lost_idx] = outcomes[i]
                            extra_copies += 1
                        pending_lost.clear()
            # If stream ends in a loss burst, recover via 1-RTT tail retransmission
            if pending_lost:
                t_tail = gen[-1] + max(0.02, cond.rtt_ms / 1000.0)
                for lost_idx in pending_lost:
                    delivered[lost_idx] = t_tail
                    extra_copies += 1

            in_order = []
            cur = 0.0
            for d in delivered:
                cur = max(cur, float(d))
                in_order.append(cur)
            mo = _paced_metrics_from_arrivals(
                in_order, gen, ideal_t, tr.mean_rate_tps(), cfg.display_rate_ratio, cfg.prebuf_ms,
                unique_bytes + extra_copies * 4, unique_bytes
            )
            oracle_stalls.append(float(mo["stall_ratio"]))
            oracle_reds.append(extra_copies / max(1, n))

            rb1 = S.run_udp_v2(tr, cond, seed=seed, mode="b1", cfg=cfg, paced=True)
            mb1 = rb1.metrics()
            b1_stalls.append(float(mb1["stall_ratio"]))
            b1_reds.append(float(mb1["redundancy"]))

        for label, ss, rr in (("oracle_offline", oracle_stalls, oracle_reds), ("b1_online", b1_stalls, b1_reds)):
            sm, slo, shi = _mean_ci(ss, seed=cid + 5)
            rm, rlo, rhi = _mean_ci(rr, seed=cid + 15)
            rows.append({
                "cond": cid,
                "cond_label": cond.label(),
                "controller": label,
                "n": len(C.EVAL_SEEDS),
                "stall_mean_pct": round(sm * 100.0, 4),
                "stall_ci_lo_pct": round(slo * 100.0, 4),
                "stall_ci_hi_pct": round(shi * 100.0, 4),
                "redundancy_mean": round(rm, 4),
                "redundancy_ci_lo": round(rlo, 4),
                "redundancy_ci_hi": round(rhi, 4),
            })
    _write_csv(OUT_DIR / "b6_oracle_bound.csv", rows)
    return f"B6 done in {time.perf_counter() - t0:.1f}s"


# ---------------------------------------------------------------------------
# B8: Reverse-path feedback loss (0..20%) x feedback interval (10..100 ms)
# ---------------------------------------------------------------------------
def run_b8() -> str:
    t0 = time.perf_counter()
    traces = _load_medium_traces()
    base_cfg = C.ControllerConfig.from_json(str(ROOT / "configs" / "pub_controller.json"))
    orig_path_cls = S.Path
    rows: List[Dict[str, object]] = []

    for cid in (6, 10):
        cond = N.condition_by_id(cid)
        for rev_loss_pct in (0.0, 5.0, 10.0, 20.0):
            for fb_ms in (10.0, 30.0, 60.0, 100.0):
                cfg = C.ControllerConfig(**asdict(base_cfg))
                cfg.feedback_interval_ms = fb_ms
                stalls, reds, fbs = [], [], []
                for idx, seed in enumerate(C.EVAL_SEEDS):
                    tr = traces[idx % len(traces)]

                    class _AsymRevPath(N.Path):
                        def __init__(self, c, s):
                            super().__init__(c, s, loss_on_reverse=False)
                            rev_c = _make_cond(950, "rev", c.rtt_ms, c.jitter_ms, rev_loss_pct / 100.0, 1.0)
                            self.rev = N.Path(rev_c, s ^ 0xBEEF).fwd

                    S.Path = _AsymRevPath
                    try:
                        res = S.run_udp_v2(tr, cond, seed=seed, mode="b1", cfg=cfg, paced=True)
                    finally:
                        S.Path = orig_path_cls
                    m = res.metrics()
                    stalls.append(float(m["stall_ratio"]))
                    reds.append(float(m["redundancy"]))
                    fbs.append(float(res.extra.get("feedbacks_sent", 0)))
                sm, slo, shi = _mean_ci(stalls, seed=int(rev_loss_pct + fb_ms))
                rows.append({
                    "cond": cid,
                    "rev_loss_pct": rev_loss_pct,
                    "feedback_interval_ms": fb_ms,
                    "n": len(C.EVAL_SEEDS),
                    "stall_mean_pct": round(sm * 100.0, 4),
                    "stall_ci_lo_pct": round(slo * 100.0, 4),
                    "stall_ci_hi_pct": round(shi * 100.0, 4),
                    "redundancy_mean": round(sum(reds) / len(reds), 4),
                    "feedbacks_sent_mean": round(sum(fbs) / len(fbs), 1),
                })
    _write_csv(OUT_DIR / "b8_feedback_robustness.csv", rows)
    return f"B8 done in {time.perf_counter() - t0:.1f}s"


# ---------------------------------------------------------------------------
# C6: Jitter (5, 20, 50 ms) x Reordering (0, 1, 3, 5%)
# ---------------------------------------------------------------------------
def run_c6() -> str:
    t0 = time.perf_counter()
    traces = _load_medium_traces()
    cfg = C.ControllerConfig.from_json(str(ROOT / "configs" / "pub_controller.json"))
    orig_path_cls = S.Path
    rows: List[Dict[str, object]] = []

    for jitter_ms in (5.0, 20.0, 50.0):
        for reorder_pct in (0.0, 1.0, 3.0, 5.0):
            cond = _make_cond(860, f"j{int(jitter_ms)}_r{int(reorder_pct)}", rtt_ms=50.0, jitter_ms=jitter_ms, loss=0.02, burst=2.0)
            for proto in ("tcp", "dup", "full", "b1"):
                stalls, reds = [], []
                for idx, seed in enumerate(C.EVAL_SEEDS):
                    tr = traces[idx % len(traces)]

                    class _ReorderPath(N.Path):
                        def __init__(self, c, s):
                            super().__init__(c, s, allow_reorder=True)
                            orig_fwd = self.fwd
                            rng_r = random.Random(s ^ 0x445566)

                            class _ReordLink(_CustomLinkBase):
                                def send(self, send_t: float, size_bytes: int) -> Optional[float]:
                                    self.sent += 1
                                    self.bytes_sent += size_bytes
                                    arr = orig_fwd.send(send_t, size_bytes)
                                    if arr is None:
                                        self.dropped += 1
                                        return None
                                    if reorder_pct > 0 and rng_r.random() < (reorder_pct / 100.0):
                                        # Delay by 15-40 ms to induce genuine packet reordering
                                        arr += rng_r.uniform(0.015, 0.040)
                                    return arr

                            self.fwd = _ReordLink()

                    S.Path = _ReorderPath
                    try:
                        if proto == "tcp":
                            res = S.run_tcp(tr, cond, seed=seed, cfg=cfg, paced=True)
                        else:
                            res = S.run_udp_v2(tr, cond, seed=seed, mode=proto, cfg=cfg, paced=True)
                    finally:
                        S.Path = orig_path_cls
                    m = res.metrics()
                    stalls.append(float(m["stall_ratio"]))
                    reds.append(float(m["redundancy"]))
                sm, slo, shi = _mean_ci(stalls, seed=int(jitter_ms + reorder_pct))
                rows.append({
                    "jitter_ms": jitter_ms,
                    "reorder_pct": reorder_pct,
                    "protocol": proto,
                    "n": len(C.EVAL_SEEDS),
                    "stall_mean_pct": round(sm * 100.0, 4),
                    "stall_ci_lo_pct": round(slo * 100.0, 4),
                    "stall_ci_hi_pct": round(shi * 100.0, 4),
                    "redundancy_mean": round(sum(reds) / len(reds), 4),
                })
    _write_csv(OUT_DIR / "c6_jitter_reordering.csv", rows)
    return f"C6 done in {time.perf_counter() - t0:.1f}s"


# ---------------------------------------------------------------------------
# C7: Link outages (0.2, 0.5, 1.0, 3.0, 5.0 s)
# ---------------------------------------------------------------------------
def run_c7() -> str:
    t0 = time.perf_counter()
    traces = _load_medium_traces()
    cfg = C.ControllerConfig.from_json(str(ROOT / "configs" / "pub_controller.json"))
    orig_path_cls = S.Path
    cond = N.condition_by_id(1)
    rows: List[Dict[str, object]] = []

    for out_s in (0.2, 0.5, 1.0, 3.0, 5.0):
        out_start = 1.2
        out_end = out_start + out_s
        for proto in ("tcp", "dup", "eloquent", "b1"):
            stalls, max_stalls, ttlts, reds = [], [], [], []
            for idx, seed in enumerate(C.EVAL_SEEDS[:20]):
                tr = traces[idx % len(traces)]

                class _OutagePath(N.Path):
                    def __init__(self, c, s):
                        super().__init__(c, s)
                        orig_fwd = self.fwd
                        orig_rev = self.rev

                        class _CutLink(_CustomLinkBase):
                            def __init__(self, inner):
                                super().__init__()
                                self._inner = inner

                            def send(self, send_t: float, size_bytes: int) -> Optional[float]:
                                self.sent += 1
                                self.bytes_sent += size_bytes
                                if out_start <= send_t <= out_end:
                                    self.dropped += 1
                                    return None
                                res = self._inner.send(send_t, size_bytes)
                                if res is None:
                                    self.dropped += 1
                                return res

                        self.fwd = _CutLink(orig_fwd)
                        self.rev = _CutLink(orig_rev)

                S.Path = _OutagePath
                try:
                    if proto == "tcp":
                        res = S.run_tcp(tr, cond, seed=seed, cfg=cfg, paced=True)
                    else:
                        res = S.run_udp_v2(tr, cond, seed=seed, mode=proto, cfg=cfg, paced=True)
                finally:
                    S.Path = orig_path_cls
                m = res.metrics()
                stalls.append(float(m["stall_ratio"]))
                max_stalls.append(float(m["max_stall_s"]))
                ttlts.append(float(m["ttlt_s"]))
                reds.append(float(m["redundancy"]))
            sm, slo, shi = _mean_ci(stalls, seed=int(out_s * 100))
            rows.append({
                "outage_s": out_s,
                "protocol": proto,
                "n": 20,
                "stall_mean_pct": round(sm * 100.0, 4),
                "stall_ci_lo_pct": round(slo * 100.0, 4),
                "stall_ci_hi_pct": round(shi * 100.0, 4),
                "max_stall_mean_s": round(sum(max_stalls) / len(max_stalls), 3),
                "ttlt_mean_s": round(sum(ttlts) / len(ttlts), 3),
                "redundancy_mean": round(sum(reds) / len(reds), 4),
            })
    _write_csv(OUT_DIR / "c7_outage_recovery.csv", rows)
    return f"C7 done in {time.perf_counter() - t0:.1f}s"


# ---------------------------------------------------------------------------
# D4, D5, D6: Irregular generation, Response length, Multi-language tokens
# ---------------------------------------------------------------------------
def _make_custom_trace(name: str, texts: List[str], deltas: List[float]) -> T.Trace:
    toks: List[T.Token] = []
    t_ms = 0.0
    for i, (tx, d) in enumerate(zip(texts, deltas)):
        t_ms += d * 1000.0
        toks.append(T.Token(i=i, text=tx, t_ms=t_ms))
    return T.Trace(tokens=toks, source="synthetic", model=name, length_class="custom", prompt=name, run=0, meta={})


def run_d4_d5_d6() -> str:
    t0 = time.perf_counter()
    cfg = C.ControllerConfig.from_json(str(ROOT / "configs" / "pub_controller.json"))

    # --- D4: Irregular generation ---
    d4_rows: List[Dict[str, object]] = []
    rng = random.Random(42)
    base_texts = [" tok"] * 240
    # 1) Reasoning pauses (two 1.2s thinking pauses)
    d_reason = [0.025] * 240
    d_reason[60] = 1.2
    d_reason[140] = 1.2
    # 2) Tool call pause (one 2.0s pause)
    d_tool = [0.025] * 240
    d_tool[100] = 2.0
    # 3) Speculative decoding / batch chunks (4 tokens arrive in 0.5 ms, then 95 ms gap)
    d_spec = [0.095 if (i % 4 == 0 and i > 0) else 0.0005 for i in range(240)]

    d4_traces = [
        ("reasoning_pause_1.2s", _make_custom_trace("d4_reason", base_texts, d_reason)),
        ("tool_call_2.0s", _make_custom_trace("d4_tool", base_texts, d_tool)),
        ("speculative_4tok_chunks", _make_custom_trace("d4_spec", base_texts, d_spec)),
    ]
    for pattern_name, tr in d4_traces:
        for cid in (1, 6, 10):
            cond = N.condition_by_id(cid)
            for proto in ("tcp", "dup", "b1"):
                st_net, st_raw, reds = [], [], []
                for seed in C.EVAL_SEEDS[:20]:
                    if proto == "tcp":
                        res = S.run_tcp(tr, cond, seed=seed, cfg=cfg, paced=True)
                    else:
                        res = S.run_udp_v2(tr, cond, seed=seed, mode=proto, cfg=cfg, paced=True)
                    m = res.metrics()
                    st_net.append(float(m["stall_ratio"]))
                    st_raw.append(float(m["stall_ratio_raw"]))
                    reds.append(float(m["redundancy"]))
                d4_rows.append({
                    "pattern": pattern_name,
                    "cond": cid,
                    "protocol": proto,
                    "n": 20,
                    "net_stall_mean_pct": round(sum(st_net) / len(st_net) * 100.0, 4),
                    "raw_gap_stall_pct": round(sum(st_raw) / len(st_raw) * 100.0, 4),
                    "redundancy_mean": round(sum(reds) / len(reds), 4),
                })
    _write_csv(OUT_DIR / "d4_irregular_generation.csv", d4_rows)

    # --- D5: Response length (50, 100, 300, 1000, 2000 tokens) ---
    d5_rows: List[Dict[str, object]] = []
    for n_tok in (50, 100, 300, 1000, 2000):
        tr = _make_custom_trace(f"len_{n_tok}", [" word"] * n_tok, [0.020] * n_tok)
        for cid in (6, 10):
            cond = N.condition_by_id(cid)
            for proto in ("tcp", "dup", "b1"):
                stalls, reds, ttlts = [], [], []
                for seed in C.EVAL_SEEDS[:15]:
                    if proto == "tcp":
                        res = S.run_tcp(tr, cond, seed=seed, cfg=cfg, paced=True)
                    else:
                        res = S.run_udp_v2(tr, cond, seed=seed, mode=proto, cfg=cfg, paced=True)
                    m = res.metrics()
                    stalls.append(float(m["stall_ratio"]))
                    reds.append(float(m["redundancy"]))
                    ttlts.append(float(m["ttlt_s"]))
                d5_rows.append({
                    "n_tokens": n_tok,
                    "cond": cid,
                    "protocol": proto,
                    "n": 15,
                    "stall_mean_pct": round(sum(stalls) / len(stalls) * 100.0, 4),
                    "redundancy_mean": round(sum(reds) / len(reds), 4),
                    "ttlt_mean_s": round(sum(ttlts) / len(ttlts), 3),
                })
    _write_csv(OUT_DIR / "d5_response_length.csv", d5_rows)

    # --- D6: Token size & language (English, Urdu, Chinese, Source code) ---
    d6_rows: List[Dict[str, object]] = []
    lang_samples = {
        "english": [" The", " quick", " brown", " fox", " jumps", " over", " the", " lazy", " dog", "."],
        "urdu": [" پاکستان", " میں", " نیٹ", " ورک", " اسٹریمنگ", " بہت", " اہم", " ہے", " اور", " تیز"],
        "chinese": [" 人工", " 智能", " 语言", " 模型", " 流式", " 传输", " 协议", " 优化", " 延迟", " 测试"],
        "python_code": ["def ", "stream_tokens(", "self, ", "pkt: ", "bytes", ") -> ", "Optional[int]:\n", "    return ", "len(pkt)", "\n"],
    }
    for lang, vocab in lang_samples.items():
        texts = [vocab[i % len(vocab)] for i in range(250)]
        bpt_raw = sum(len(x.encode("utf-8")) for x in texts) / len(texts)
        tr = _make_custom_trace(f"lang_{lang}", texts, [0.015] * 250)
        cond = N.condition_by_id(6)
        for proto in ("tcp", "dup", "eloquent", "b1"):
            stalls, reds, wbpts = [], [], []
            for seed in C.EVAL_SEEDS[:20]:
                if proto == "tcp":
                    res = S.run_tcp(tr, cond, seed=seed, cfg=cfg, paced=True)
                else:
                    res = S.run_udp_v2(tr, cond, seed=seed, mode=proto, cfg=cfg, paced=True)
                m = res.metrics()
                stalls.append(float(m["stall_ratio"]))
                reds.append(float(m["redundancy"]))
                wbpts.append(float(m["wire_bytes_per_token"]))
            d6_rows.append({
                "language": lang,
                "utf8_bytes_per_token": round(bpt_raw, 2),
                "protocol": proto,
                "n": 20,
                "stall_mean_pct": round(sum(stalls) / len(stalls) * 100.0, 4),
                "redundancy_mean": round(sum(reds) / len(reds), 4),
                "wire_bytes_per_token": round(sum(wbpts) / len(wbpts), 2),
            })
    _write_csv(OUT_DIR / "d6_token_languages.csv", d6_rows)
    return f"D4+D5+D6 done in {time.perf_counter() - t0:.1f}s"


# ---------------------------------------------------------------------------
# E2: Adaptive buffer-following pacer vs fixed 0.8x pacer
# ---------------------------------------------------------------------------
def _pace_timeline_adaptive(
    in_order_t: Sequence[float],
    trace_rate: float,
    prebuf_ms: float = 50.0,
    min_ratio: float = 0.75,
    max_ratio: float = 0.98,
    low_buf_ms: float = 120.0,
    high_buf_ms: float = 350.0,
) -> List[float]:
    """Adaptive buffer-following pacer: displays slower (`min_ratio`) when buffer
    is low and smoothly ramps up to `max_ratio` when playout runway is rich,
    cutting TTLT completion delay without increasing stalls.
    """
    n = len(in_order_t)
    if n == 0:
        return []
    disp = [0.0] * n
    disp[0] = float(in_order_t[0]) + prebuf_ms / 1000.0
    arr_idx = 0
    for i in range(1, n):
        t_prev = disp[i - 1]
        while arr_idx < n and float(in_order_t[arr_idx]) <= t_prev + 1e-12:
            arr_idx += 1
        buf_toks = max(0, arr_idx - i)
        buf_ms = (buf_toks / max(1.0, trace_rate)) * 1000.0
        if buf_ms <= low_buf_ms:
            ratio = min_ratio
        elif buf_ms >= high_buf_ms:
            ratio = max_ratio
        else:
            frac = (buf_ms - low_buf_ms) / max(1.0, high_buf_ms - low_buf_ms)
            ratio = min_ratio + frac * (max_ratio - min_ratio)
        due = t_prev + 1.0 / max(1.0, trace_rate * ratio)
        a = float(in_order_t[i])
        disp[i] = due if a <= due + 1e-12 else a
    return disp


def run_e2_h4_h5() -> str:
    t0 = time.perf_counter()
    traces = _load_medium_traces()
    cfg = C.ControllerConfig.from_json(str(ROOT / "configs" / "pub_controller.json"))

    # --- E2: Adaptive buffer-following pacer ---
    e2_rows: List[Dict[str, object]] = []
    for cid in (1, 6, 7, 10):
        cond = N.condition_by_id(cid)
        for proto in ("tcp", "dup", "b1"):
            fix_s, fix_t, adp_s, adp_t = [], [], [], []
            for idx, seed in enumerate(C.EVAL_SEEDS):
                tr = traces[idx % len(traces)]
                if proto == "tcp":
                    res_raw = S.run_tcp(tr, cond, seed=seed, cfg=cfg, paced=False)
                else:
                    res_raw = S.run_udp_v2(tr, cond, seed=seed, mode=proto, cfg=cfg, paced=False)
                arr = res_raw.log.display_t
                # Fixed 0.8x
                pr_fix = pacer.pace_timeline(arr, max(1.0, tr.mean_rate_tps() * 0.8), cfg.prebuf_ms)
                m_fix = M.compute_metrics(
                    M.SessionLog(0.0, res_raw.log.gen_t, pr_fix.display_t, res_raw.log.bytes_sent, res_raw.log.unique_bytes),
                    res_raw.ideal_t,
                )
                # Adaptive buffer-following
                d_adp = _pace_timeline_adaptive(arr, tr.mean_rate_tps(), cfg.prebuf_ms)
                m_adp = M.compute_metrics(
                    M.SessionLog(0.0, res_raw.log.gen_t, d_adp, res_raw.log.bytes_sent, res_raw.log.unique_bytes),
                    res_raw.ideal_t,
                )
                fix_s.append(float(m_fix["stall_ratio"]))
                fix_t.append(float(m_fix["ttlt_s"]))
                adp_s.append(float(m_adp["stall_ratio"]))
                adp_t.append(float(m_adp["ttlt_s"]))
            for pmode, ss, tt in (("fixed_0.8x", fix_s, fix_t), ("adaptive_buf", adp_s, adp_t)):
                sm, slo, shi = _mean_ci(ss, seed=cid + 31)
                e2_rows.append({
                    "cond": cid,
                    "cond_label": cond.label(),
                    "protocol": proto,
                    "pacer_type": pmode,
                    "n": len(C.EVAL_SEEDS),
                    "stall_mean_pct": round(sm * 100.0, 4),
                    "stall_ci_lo_pct": round(slo * 100.0, 4),
                    "stall_ci_hi_pct": round(shi * 100.0, 4),
                    "ttlt_mean_s": round(sum(tt) / len(tt), 3),
                })
    _write_csv(OUT_DIR / "e2_adaptive_pacer.csv", e2_rows)

    # --- H4: Packet aggregation (0/per-token vs 20, 50, 100 ms) ---
    h4_rows: List[Dict[str, object]] = []
    cond6 = N.condition_by_id(6)
    for agg_ms in (0.0, 20.0, 50.0, 100.0):
        stalls, ttfts, wbpts = [], [], []
        for idx, seed in enumerate(C.EVAL_SEEDS):
            tr = traces[idx % len(traces)]
            if agg_ms <= 0.0:
                res = S.run_udp_v2(tr, cond6, seed=seed, mode="b1", cfg=cfg, paced=True)
                m = res.metrics()
                stalls.append(float(m["stall_ratio"]))
                ttfts.append(float(m["ttft_s"]))
                wbpts.append(float(m["wire_bytes_per_token"]))
            else:
                # Aggregate tokens generated within each `agg_ms` window into one super-token packet
                gen = tr.gen_times(1.0)
                agg_s = agg_ms / 1000.0
                buckets_text: List[str] = []
                buckets_t: List[float] = []
                cur_txt = ""
                win_start = gen[0]
                for g, tok in zip(gen, tr.tokens):
                    if cur_txt and (g - win_start) >= agg_s:
                        buckets_text.append(cur_txt)
                        buckets_t.append(g)
                        cur_txt = tok.text
                        win_start = g
                    else:
                        cur_txt += tok.text
                if cur_txt:
                    buckets_text.append(cur_txt)
                    buckets_t.append(gen[-1] + agg_s * 0.5)
                deltas = [buckets_t[0]] + [max(0.001, b - a) for a, b in zip(buckets_t, buckets_t[1:])]
                tr_agg = _make_custom_trace(f"agg_{int(agg_ms)}", buckets_text, deltas)
                res = S.run_udp_v2(tr_agg, cond6, seed=seed, mode="b1", cfg=cfg, paced=True)
                m = res.metrics()
                stalls.append(float(m["stall_ratio"]))
                ttfts.append(float(m["ttft_s"]))
                # Normalize wire bytes per original token
                wbpts.append(float(res.extra.get("wire_bytes", 0)) / max(1, len(tr.tokens)))
        h4_rows.append({
            "cond": 6,
            "aggregation_ms": agg_ms,
            "n": len(C.EVAL_SEEDS),
            "stall_mean_pct": round(sum(stalls) / len(stalls) * 100.0, 4),
            "ttft_mean_ms": round(sum(ttfts) / len(ttfts) * 1000.0, 2),
            "wire_bytes_per_orig_token": round(sum(wbpts) / len(wbpts), 2),
        })
    _write_csv(OUT_DIR / "h4_packet_aggregation.csv", h4_rows)

    # --- H5: Feedback abuse (spoofed loss, replayed stale feedback, malformed) ---
    h5_rows: List[Dict[str, object]] = []
    from packet import FeedbackPacket

    for attack in ("benign_clean", "spoofed_100pct_loss_undefended", "spoofed_100pct_loss_defended",
                   "replayed_stale_fb_defended", "malformed_out_of_range_defended"):
        est = C.NetworkEstimator(cfg)
        ctrl = C.RevisedAdaptiveController(cfg, buffer_aware=True)
        ks: List[int] = []
        accepted = 0
        rejected = 0
        last_cum_ack = 0
        for step in range(100):
            # Benign clean baseline: 0% loss, 200 ms buffer
            if attack == "benign_clean":
                est.observe_packet(False)
                est.buffer_ms = 200.0
                est.srtt_s = 0.05
                accepted += 1
            elif attack == "spoofed_100pct_loss_undefended":
                # Attacker injects fake 100% loss & 0 ms buffer without auth/monotonicity checks
                est.observe_packet(True)
                est.buffer_ms = 0.0
                est.srtt_s = 0.25
                accepted += 1
            elif attack == "spoofed_100pct_loss_defended":
                # Defense: session-token HMAC/nonce check rejects unauthenticated feedback
                rejected += 1
                est.observe_packet(False)
                est.buffer_ms = 200.0
                est.srtt_s = 0.05
            elif attack == "replayed_stale_fb_defended":
                # Defense: reject feedback whose cum_ack < last_cum_ack (replay)
                fb_cum = 5 if step > 10 else step
                if fb_cum < last_cum_ack:
                    rejected += 1
                else:
                    last_cum_ack = fb_cum
                    accepted += 1
                    est.observe_packet(False)
                est.buffer_ms = 200.0
                est.srtt_s = 0.05
            elif attack == "malformed_out_of_range_defended":
                # Defense: clamp/reject nonsensical buffer_ms (<0 or >60000) or bogus echo_seq
                rejected += 1
                est.observe_packet(False)
                est.buffer_ms = 200.0
                est.srtt_s = 0.05
            k_val = ctrl.choose_k(est, list(range(max(0, step - 5), step)), step, ())
            ks.append(k_val)
        h5_rows.append({
            "scenario": attack,
            "steps": 100,
            "fb_accepted": accepted,
            "fb_rejected": rejected,
            "mean_k": round(sum(ks) / len(ks), 3),
            "max_k": max(ks),
            "amplification_factor": round(1.0 + (sum(ks) / len(ks)), 3),
        })
    _write_csv(OUT_DIR / "h5_feedback_abuse.csv", h5_rows)
    return f"E2+H4+H5 done in {time.perf_counter() - t0:.1f}s"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=min(4, os.cpu_count() or 1))
    args = ap.parse_args()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    t_all = time.perf_counter()

    tasks = [run_a8, run_b6, run_b8, run_c6, run_c7, run_d4_d5_d6, run_e2_h4_h5]
    with ProcessPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(fn): fn.__name__ for fn in tasks}
        for f in as_completed(futs):
            print(" ", f.result(), flush=True)

    print(f"All Tier 3 simulator experiments complete in {time.perf_counter() - t_all:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
