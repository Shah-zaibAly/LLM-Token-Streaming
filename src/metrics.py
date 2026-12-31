"""Metrics: what the user experienced, computed from a per-token log.

All times are SECONDS on one clock (the request is sent at request_t).

Inputs for one session (one run):
    gen_t[i]      when token i was generated at the server (from the trace)
    display_t[i]  when token i was shown to the user (math.inf if never)
    bytes_sent    bytes the sender put on the wire (all headers + tokens)
    unique_bytes  bytes of token text actually needed (no repeats)

Definitions (doc section 9.3)
-----------------------------
gap_i        = display_t[i] - display_t[i-1]
gen_gap_i    = gen_t[i]     - gen_t[i-1]
Stall        a display gap longer than STALL_THRESHOLD (200 ms, the threshold
             used in the Eloquent paper).
stalled time of gap i, network-attributed:
             excess = gap_i - max(gen_gap_i, 0.2); counted only if excess > 10 ms
             i.e. if the LLM itself paused for 350 ms we do NOT blame the
             network for a 350 ms gap; only the EXTRA delay counts.
stall_ratio  = total stalled time / (display_t[-1] - display_t[0])
stall_ratio_raw: same but without subtracting the generation gap
             (stalled time = max(0, gap - 0.2)).
TTFT         = display_t[0] - request_t
jitter       = standard deviation of the display gaps
overhead     = bytes_sent / unique_bytes - 1
QoE          = Andes: 1 - S_delay / S_whole  (see qoe())
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

STALL_THRESHOLD = 0.200   # seconds
LATE_SLACK = 0.200        # a token is "late" if shown >200 ms after its ideal time
MIN_EXCESS = 0.010        # delay beyond the generation gap must exceed 10 ms to count as a stall
                          # (filters microsecond serialization noise, far below what a user sees)

# Single-source-of-truth stall definition shown in UI and report
STALL_DEFINITION = (
    "A stall occurs on token i >= 1 when the inter-token display gap "
    "(display_t[i] - display_t[i-1]) exceeds max(gen_gap_i, 200 ms) by more than 10 ms. "
    "Stalled time is that excess; stall_ratio = sum(stalled_time) / (display_t[-1] - display_t[0]). "
    "Applied identically to every protocol in both raw and paced modes."
)


@dataclass
class SessionLog:
    request_t: float
    gen_t: List[float]
    display_t: List[float]
    bytes_sent: int = 0
    unique_bytes: int = 0


# ------------------------------------------------------------- helper timelines
def in_order_times(first_arrival: Sequence[Optional[float]]) -> List[float]:
    """Turn 'time token i first arrived at the receiver' (None if never) into
    'time token i can be shown, in order': a token cannot be shown before
    every earlier token has arrived, so it is the running maximum. A token
    that never arrives (and everything after it) becomes inf."""
    out, cur = [], 0.0
    for a in first_arrival:
        if a is None:
            cur = math.inf
        else:
            cur = max(cur, a)
        out.append(cur)
    return out


def ideal_from_trace(gen_t: Sequence[float], lag: float) -> List[float]:
    """Ideal timeline = the LLM's own generation times plus a fixed lag (use
    the one-way propagation delay: the best any network could do)."""
    return [g + lag for g in gen_t]


def ideal_from_speed(request_t: float, ttft_target: float, speed_tps: float, n: int) -> List[float]:
    """Andes-style ideal consumption timeline: first token at ttft_target,
    then one token every 1/speed_tps seconds."""
    return [request_t + ttft_target + i / speed_tps for i in range(n)]


# ------------------------------------------------------------------------ QoE
def qoe(display_t: Sequence[float], ideal_t: Sequence[float]) -> float:
    """Andes QoE (Liu et al. 2024, Eq. 1-3):

        S_delay = sum_i (T_i^actual - T_i^ideal)
        S_whole = sum_i (T_n^actual - T_i^ideal)
        QoE     = 1 - S_delay / S_whole

    T_i^actual is the time the user consumes token i. A user cannot consume a
    token before its ideal time, so T_i^actual = max(display_i, ideal_i).
    QoE = 1 means no delay at all; it falls toward 0 as tokens come later.
    """
    n = len(display_t)
    if n == 0 or n != len(ideal_t):
        raise ValueError("display_t and ideal_t must be the same non-zero length")
    actual = [max(d, i) for d, i in zip(display_t, ideal_t)]
    if any(math.isinf(a) for a in actual):
        # tokens that never arrive: Andes scores QoE 0 when no tokens arrive;
        # we score on the delivered prefix times the delivered fraction.
        k = next(j for j, a in enumerate(actual) if math.isinf(a))
        if k == 0:
            return 0.0
        return qoe(display_t[:k], ideal_t[:k]) * (k / n)
    s_delay = sum(a - i for a, i in zip(actual, ideal_t))
    s_whole = sum(actual[-1] - i for i in ideal_t)
    if s_whole <= 0:
        return 1.0
    return 1.0 - s_delay / s_whole


# ------------------------------------------------------------------ everything
def compute_metrics(log: SessionLog, ideal_t: Sequence[float]) -> Dict[str, float]:
    n_total = len(log.display_t)
    finite = [d for d in log.display_t if not math.isinf(d)]
    n = len(finite)
    m: Dict[str, float] = {
        "tokens": n_total,
        "delivered_fraction": n / n_total if n_total else 0.0,
    }
    if n == 0:
        m.update(ttft_s=math.inf, ttlt_s=math.inf, stall_ratio=1.0, stall_ratio_raw=1.0, stall_count=0,
                 any_stall=1.0, max_stall_s=math.inf, jitter_ms=0.0, gap_p95_ms=math.inf, gap_p99_ms=math.inf,
                 late_share=1.0, overhead=math.nan, qoe=0.0)
        return m

    disp = finite
    gen = log.gen_t[:n]
    gaps = [disp[i] - disp[i - 1] for i in range(1, n)]
    gen_gaps = [gen[i] - gen[i - 1] for i in range(1, n)]
    span = disp[-1] - disp[0]

    stalled_net = [e if e > MIN_EXCESS else 0.0
                   for e in (g - max(gg, STALL_THRESHOLD) for g, gg in zip(gaps, gen_gaps))]
    stalled_raw = [max(0.0, g - STALL_THRESHOLD) for g in gaps]

    sorted_gaps = sorted(gaps)
    def _pct(vals: Sequence[float], q: float) -> float:
        if not vals:
            return 0.0
        idx = q * (len(vals) - 1)
        lo = int(math.floor(idx))
        hi = min(len(vals) - 1, lo + 1)
        frac = idx - lo
        return vals[lo] * (1.0 - frac) + vals[hi] * frac

    m["ttft_s"] = disp[0] - log.request_t
    m["ttlt_s"] = disp[-1] - log.request_t
    m["stall_ratio"] = sum(stalled_net) / span if span > 0 else 0.0
    m["stall_ratio_raw"] = sum(stalled_raw) / span if span > 0 else 0.0
    m["stall_count"] = sum(1 for s in stalled_net if s > 0)
    m["any_stall"] = 1.0 if m["stall_count"] > 0 else 0.0
    m["max_stall_s"] = max(stalled_net) if stalled_net else 0.0
    m["jitter_ms"] = statistics.pstdev(gaps) * 1000.0 if len(gaps) > 1 else 0.0
    m["gap_p95_ms"] = _pct(sorted_gaps, 0.95) * 1000.0
    m["gap_p99_ms"] = _pct(sorted_gaps, 0.99) * 1000.0
    m["late_share"] = sum(1 for d, i in zip(disp, ideal_t[:n]) if d - i > LATE_SLACK) / n
    m["overhead"] = (log.bytes_sent / log.unique_bytes - 1.0) if log.unique_bytes else math.nan
    m["qoe"] = qoe(log.display_t, ideal_t)
    return m


def compute_paced_metrics(
    log: SessionLog,
    display_rate_tps: float,
    lag: float,
    underrun_count: int = 0,
    underrun_time_s: float = 0.0,
) -> Dict[str, float]:
    """Metrics specific to paced playout mode (Andes-style steady consumption)."""
    n_total = len(log.display_t)
    finite = [d for d in log.display_t if not math.isinf(d)]
    n = len(finite)
    if n == 0 or not log.gen_t or display_rate_tps <= 0:
        return {
            "qoe_paced": 0.0,
            "underrun_count": float(underrun_count),
            "underrun_time_s": float(underrun_time_s),
            "underrun_ratio": 1.0 if n_total else 0.0,
        }
    ideal_paced = ideal_from_speed(log.request_t, log.gen_t[0] + lag, display_rate_tps, n_total)
    span = finite[-1] - finite[0]
    return {
        "qoe_paced": qoe(log.display_t, ideal_paced),
        "underrun_count": float(underrun_count),
        "underrun_time_s": float(underrun_time_s),
        "underrun_ratio": (underrun_time_s / span) if span > 0 else 0.0,
    }


# --------------------------------------------------------------- statistics
# two-sided 97.5% Student t critical values, degrees of freedom 1..30
_T975 = [12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228,
         2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086,
         2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042]


def mean_ci95(values: Sequence[float]):
    """Return (mean, half_width) of the 95% confidence interval:
    mean +/- t(0.975, n-1) * s / sqrt(n). n=10 gives t = 2.262."""
    n = len(values)
    if n == 0:
        return math.nan, math.nan
    mu = sum(values) / n
    if n == 1:
        return mu, math.nan
    s = statistics.stdev(values)
    t = _T975[n - 2] if n - 1 <= 30 else 1.96
    return mu, t * s / math.sqrt(n)


def jain_index(*throughputs: float) -> float:
    """Jain's fairness index: 1.0 = perfectly equal split, 1/n = one flow gets all."""
    s = sum(throughputs)
    sq = sum(x * x for x in throughputs)
    return (s * s) / (len(throughputs) * sq) if sq > 0 else 1.0


def ci95_overlap(mu1: float, hw1: float, mu2: float, hw2: float) -> bool:
    """Return True if two 95% confidence intervals [mu-hw, mu+hw] overlap."""
    if any(math.isnan(x) for x in (mu1, hw1, mu2, hw2)):
        return True
    return (mu1 - hw1) <= (mu2 + hw2) and (mu2 - hw2) <= (mu1 + hw1)
