"""Shared playout buffer and token pacer usable by ANY protocol (Part 1, #1).

Both TCP (batch post-processing of in-order arrival times) and UDP (online
clock-driven receiver) use this exact rule so display pacing is identical across
every protocol:

* Pre-buffer: token 0 (first ready at a_0) is held for `prebuf_ms` ms, so
      display_t[0] = a_0 + prebuf_ms / 1000.
* Steady pacing: token i >= 1 is due at `due = display_t[i-1] + 1 / display_rate_tps`.
    - If in_order_t[i] <= due: display_t[i] = due (buffer absorbs arrival jitter).
    - If in_order_t[i] >  due: buffer underrun of (in_order_t[i] - due) s;
      display_t[i] = in_order_t[i] and pacing resumes from there.
* Buffer level (ms) at time t = (ready_contiguous_tokens - displayed_tokens) / display_rate_tps * 1000.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple


@dataclass
class PacedResult:
    display_t: List[float]
    underrun_count: int
    underrun_time_s: float
    buffer_trace: List[Tuple[float, float]]
    peak_buffer_ms: float


def pace_timeline(
    in_order_t: Sequence[Optional[float]],
    display_rate_tps: float,
    prebuf_ms: float = 50.0,
) -> PacedResult:
    """Apply the shared playout buffer and pacer to any protocol's in-order arrival timeline."""
    n = len(in_order_t)
    if n == 0:
        return PacedResult([], 0, 0.0, [], 0.0)
    if display_rate_tps <= 0:
        raise ValueError("display_rate_tps must be > 0")

    interval = 1.0 / display_rate_tps
    prebuf_s = max(0.0, prebuf_ms) / 1000.0
    display_t: List[float] = [math.inf] * n
    underrun_count = 0
    underrun_time_s = 0.0

    arrivals: List[float] = [
        math.inf if (a is None or math.isinf(a)) else float(a) for a in in_order_t
    ]

    for i in range(n):
        a = arrivals[i]
        if math.isinf(a):
            break
        if i == 0:
            display_t[0] = a + prebuf_s
        else:
            due = display_t[i - 1] + interval
            if a <= due + 1e-12:
                display_t[i] = due
            else:
                underrun_count += 1
                underrun_time_s += a - due
                display_t[i] = a

    # Build buffer level trace by sweeping arrival and display events in time order
    events: List[Tuple[float, int]] = []
    for i in range(n):
        if not math.isinf(arrivals[i]):
            events.append((arrivals[i], 1))
        if not math.isinf(display_t[i]):
            events.append((display_t[i], -1))
    # On ties, process arrivals (+1) before displays (-1)
    events.sort(key=lambda e: (e[0], -e[1]))

    buf_toks = 0
    peak_buf_ms = 0.0
    buffer_trace: List[Tuple[float, float]] = []
    for t, delta in events:
        buf_toks = max(0, buf_toks + delta)
        b_ms = buf_toks / display_rate_tps * 1000.0
        if b_ms > peak_buf_ms:
            peak_buf_ms = b_ms
        if buffer_trace and abs(buffer_trace[-1][0] - t) < 1e-9:
            buffer_trace[-1] = (t, b_ms)
        else:
            buffer_trace.append((t, b_ms))

    return PacedResult(
        display_t=display_t,
        underrun_count=underrun_count,
        underrun_time_s=underrun_time_s,
        buffer_trace=buffer_trace,
        peak_buffer_ms=peak_buf_ms,
    )


def pace_timeline_online(
    in_order_t: Sequence[Optional[float]],
    display_rate_ratio: float = 0.8,
    prebuf_ms: float = 50.0,
    window_tokens: int = 24,
    ewma_alpha: float = 0.20,
    init_rate_tps: float = 25.0,
    min_rate_tps: float = 5.0,
    max_rate_tps: float = 250.0,
) -> PacedResult:
    """Strictly causal online pacer (D2): estimates token arrival rate from
    observed in-order arrivals only, without knowing trace_rate ahead of time.
    """
    n = len(in_order_t)
    if n == 0:
        return PacedResult([], 0, 0.0, [], 0.0)

    prebuf_s = max(0.0, prebuf_ms) / 1000.0
    arrivals: List[float] = [
        math.inf if (a is None or math.isinf(a)) else float(a) for a in in_order_t
    ]
    display_t: List[float] = [math.inf] * n
    underrun_count = 0
    underrun_time_s = 0.0

    # Causal arrival cursor: only arrivals <= t_now are visible at decision time t_now
    obs_idx = 0
    obs_times: List[float] = []
    rate_est = max(min_rate_tps, min(max_rate_tps, float(init_rate_tps)))
    rate_initialized = False

    def _observe_up_to(t_now: float) -> None:
        nonlocal obs_idx, rate_est, rate_initialized
        added = False
        while obs_idx < n and arrivals[obs_idx] <= t_now + 1e-12:
            obs_times.append(arrivals[obs_idx])
            obs_idx += 1
            added = True
        if not added or len(obs_times) < 3:
            return
        win = obs_times[-window_tokens:]
        span = win[-1] - win[0]
        if span >= 0.05:
            raw_r = (len(win) - 1) / span
            raw_r = max(min_rate_tps, min(max_rate_tps, raw_r))
            if not rate_initialized:
                rate_est = raw_r
                rate_initialized = True
            else:
                rate_est = (1.0 - ewma_alpha) * rate_est + ewma_alpha * raw_r

    rates_used: List[float] = []
    for i in range(n):
        a = arrivals[i]
        if math.isinf(a):
            break
        if i == 0:
            t_disp = a + prebuf_s
            _observe_up_to(t_disp)
            display_t[0] = t_disp
            rates_used.append(max(1.0, display_rate_ratio * rate_est))
        else:
            disp_rate = max(1.0, display_rate_ratio * rate_est)
            due = display_t[i - 1] + 1.0 / disp_rate
            if a <= due + 1e-12:
                display_t[i] = due
            else:
                underrun_count += 1
                underrun_time_s += a - due
                display_t[i] = a
            _observe_up_to(display_t[i])
            rates_used.append(disp_rate)

    # Build buffer trace using the instantaneous online display rate
    events: List[Tuple[float, int, float]] = []
    for i in range(n):
        if not math.isinf(arrivals[i]):
            r_i = rates_used[min(i, len(rates_used) - 1)] if rates_used else max(1.0, display_rate_ratio * init_rate_tps)
            events.append((arrivals[i], 1, r_i))
        if not math.isinf(display_t[i]):
            r_i = rates_used[min(i, len(rates_used) - 1)] if rates_used else max(1.0, display_rate_ratio * init_rate_tps)
            events.append((display_t[i], -1, r_i))
    events.sort(key=lambda e: (e[0], -e[1]))

    buf_toks = 0
    peak_buf_ms = 0.0
    buffer_trace: List[Tuple[float, float]] = []
    for t, delta, r_i in events:
        buf_toks = max(0, buf_toks + delta)
        b_ms = buf_toks / max(1.0, r_i) * 1000.0
        if b_ms > peak_buf_ms:
            peak_buf_ms = b_ms
        if buffer_trace and abs(buffer_trace[-1][0] - t) < 1e-9:
            buffer_trace[-1] = (t, b_ms)
        else:
            buffer_trace.append((t, b_ms))

    return PacedResult(
        display_t=display_t,
        underrun_count=underrun_count,
        underrun_time_s=underrun_time_s,
        buffer_trace=buffer_trace,
        peak_buffer_ms=peak_buf_ms,
    )
