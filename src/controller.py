"""Network estimator and redundancy controllers (PDF sections 4.4, 7).

All tunable thresholds live in ControllerConfig so tuning never touches logic.
"""
from __future__ import annotations

import json
import math
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Deque, List, Optional, Sequence, Tuple

from packet import FeedbackPacket


# Canonical strictly disjoint seed sets (Part 1, #5; Publication Section 4)
TUNING_SEEDS: Tuple[int, ...] = tuple(range(1000, 1020))
VAL_SEEDS: Tuple[int, ...] = tuple(range(2000, 2020))
EVAL_SEEDS: Tuple[int, ...] = tuple(range(0, 30))


@dataclass
class ControllerConfig:
    # Rule 2: loss-driven window (PDF section 4.4 spec defaults)
    loss_floor: float = 0.005          # below 0.5% -> k_loss = 0
    burst_mult: float = 1.5            # k_loss = 1 + ceil(burst_mult * b)
    # Rule 3: buffer scaling (ms of buffered text; PDF section 4.4 spec defaults)
    buf_high_ms: float = 400.0         # > buf_high_ms -> halve k
    buf_low_ms: float = 150.0          # < buf_low_ms -> double k
    # Rule 5: cap (same per-packet cap as Eloquent = 10 tokens total)
    k_max: int = 10                    # upper bound on k (total pkt capped at max_tokens_per_pkt = 10)
    max_tokens_per_pkt: int = 10       # total token cap (matches Eloquent)
    # Estimator smoothing
    loss_window: int = 64
    ewma_alpha_p: float = 0.25
    ewma_alpha_b: float = 0.35
    rtt_alpha: float = 0.125
    # Shared playout buffer & pacer (identical for all paced protocols; Part 1, #1)
    display_rate_ratio: float = 0.8
    prebuf_ms: float = 50.0
    prebuf_min_ms: float = 50.0        # kept for backwards compatibility with older configs
    prebuf_max_ms: float = 300.0
    prebuf_rtt_mult: float = 1.0
    prebuf_burst_mult: float = 1.0
    # Feedback cadence
    feedback_interval_ms: float = 30.0
    # Token-bucket rate limit ON by default (Part 1, #6)
    rate_limit_bps: Optional[float] = 120_000.0
    bucket_burst_bytes: int = 1024
    # Fixed k used by pacing_only ablation mode
    fixed_k: int = 4
    # B1 revised controller RTT-normalized buffer runway parameters
    rtt_safe_mult: float = 3.0
    rtt_high_ms: float = 100.0
    # G2: RFC 5348 TFRC dynamic rate control (replaces fixed rate_limit_bps when True)
    use_tfrc: bool = False
    tfrc_min_bps: float = 24_000.0
    tfrc_proactive_only: bool = False
    # C6: RACK-style reorder window (packets) before declaring a sequence gap lost
    reorder_threshold: int = 0
    hole_reorder_thresh: int = 1

    def to_json(self, path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(asdict(self), f, indent=2)

    @classmethod
    def from_json(cls, path) -> "ControllerConfig":
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)


class NetworkEstimator:
    """Estimates forward-path loss rate p, mean burst length b, RTT, and receiver buffer."""

    def __init__(self, cfg: Optional[ControllerConfig] = None):
        self.cfg = cfg or ControllerConfig()
        self._window: Deque[int] = deque(maxlen=self.cfg.loss_window)
        self._last_seq: int = -1
        self._seen_seqs: set[int] = set()
        self._cur_run: int = 0
        # Smoothed estimates used by the controller
        self.p_est: float = 0.0
        self.b_est: float = 1.0
        self.buffer_ms: float = 0.0
        # RFC 6298 RTT state
        self.srtt_s: Optional[float] = None
        self.rttvar_s: Optional[float] = None
        # Lifetime counters (diagnostics & convergence checks)
        self._total_obs: int = 0
        self._total_lost: int = 0
        self._total_bursts: int = 0
        self._sum_bursts: int = 0

    def observe_packet(self, lost: bool) -> None:
        """Record the delivery outcome (lost=True/False) of one forward DATA packet."""
        self._total_obs += 1
        flag = 1 if lost else 0
        self._window.append(flag)
        p_win = sum(self._window) / len(self._window)
        if self._total_obs == 1:
            self.p_est = p_win
        else:
            a = self.cfg.ewma_alpha_p
            self.p_est = (1.0 - a) * self.p_est + a * p_win

        if lost:
            self._total_lost += 1
            self._cur_run += 1
        else:
            if self._cur_run > 0:
                r = float(self._cur_run)
                self._total_bursts += 1
                self._sum_bursts += self._cur_run
                if self._total_bursts == 1:
                    self.b_est = r
                else:
                    ab = self.cfg.ewma_alpha_b
                    self.b_est = (1.0 - ab) * self.b_est + ab * r
                self._cur_run = 0

    def observe_seq_outcomes(self, outcomes: Sequence[bool]) -> None:
        """Feed a sequence of lost flags (True = lost, False = received)."""
        for lost in outcomes:
            self.observe_packet(bool(lost))

    def on_feedback(self, now: float, fb: FeedbackPacket, tx_time: Optional[float] = None) -> None:
        """Update estimates from a receiver FeedbackPacket."""
        self.buffer_ms = float(fb.buffer_ms)

        if tx_time is not None and now >= tx_time:
            sample = now - tx_time
            if self.srtt_s is None:
                self.srtt_s = sample
                self.rttvar_s = sample / 2.0
            else:
                g = self.cfg.rtt_alpha
                self.rttvar_s = 0.75 * self.rttvar_s + 0.25 * abs(self.srtt_s - sample)
                self.srtt_s = (1.0 - g) * self.srtt_s + g * sample

        if fb.highest_seq != 0xFFFFFFFF:
            hi = fb.highest_seq
            for d in range(64):
                if (fb.seq_recv_mask >> d) & 1:
                    s_rx = hi - d
                    if s_rx >= 0:
                        self._seen_seqs.add(s_rx)
            commit_hi = hi - max(0, int(self.cfg.reorder_threshold))
            if commit_hi > self._last_seq:
                start = self._last_seq + 1
                for s in range(start, commit_hi + 1):
                    if s in self._seen_seqs:
                        self._seen_seqs.discard(s)
                        self.observe_packet(lost=False)
                    else:
                        self.observe_packet(lost=True)
                self._last_seq = commit_hi
                if len(self._seen_seqs) > 128:
                    self._seen_seqs = {x for x in self._seen_seqs if x > self._last_seq}

    @property
    def effective_burst(self) -> float:
        """Current burst estimate, immediately reflecting an ongoing loss run."""
        return max(self.b_est, float(self._cur_run))

    @property
    def p_total(self) -> float:
        return self._total_lost / self._total_obs if self._total_obs else 0.0

    @property
    def b_mean(self) -> float:
        if self._total_bursts:
            return self._sum_bursts / self._total_bursts
        return float(self._cur_run) if self._cur_run else 1.0

    def rto(self, floor: float = 0.05, default: float = 0.2) -> float:
        if self.srtt_s is None or self.rttvar_s is None:
            return default
        return max(floor, self.srtt_s + max(0.001, 4.0 * self.rttvar_s))


# ================================================================ Controllers
class BaseController:
    name: str = "base"
    is_dup: bool = False

    def choose_k(
        self,
        est: NetworkEstimator,
        unacked_older: Sequence[int],
        newest: int,
        confirmed_holes: Sequence[int] = (),
    ) -> int:
        raise NotImplementedError

    def select_tokens(
        self,
        est: NetworkEstimator,
        unacked_older: Sequence[int],
        newest: int,
        confirmed_holes: Sequence[int] = (),
    ) -> Tuple[List[int], int]:
        """Return (sorted token indices including newest, chosen_k)."""
        raise NotImplementedError


class EloquentController(BaseController):
    """Newest token + earliest unacked tokens that fit, up to max_tokens (default 10)."""

    def __init__(self, max_tokens: int = 10):
        self.max_tokens = max_tokens
        self.name = "eloquent"

    def choose_k(self, est, unacked_older, newest, confirmed_holes=()) -> int:
        return min(len(unacked_older), self.max_tokens - 1)

    def select_tokens(self, est, unacked_older, newest, confirmed_holes=()):
        room = self.max_tokens - 1
        picked = list(unacked_older[:room])
        return sorted(set(picked + [newest])), len(picked)


class FixedController(BaseController):
    """Newest token + unacked tokens within [newest - k .. newest - 1]."""

    def __init__(self, k: int, max_tokens: int = 10):
        self.k = k
        self.max_tokens = max_tokens
        self.name = f"fixed{k}"

    def choose_k(self, est, unacked_older, newest, confirmed_holes=()) -> int:
        return min(self.k, self.max_tokens - 1)

    def select_tokens(self, est, unacked_older, newest, confirmed_holes=()):
        room = min(self.k, self.max_tokens - 1)
        picked = [i for i in unacked_older if i >= newest - self.k]
        if len(picked) > room:
            picked = picked[:room]
        return sorted(set(picked + [newest])), room


class DupController(BaseController):
    """Packet duplication baseline: send each new token packet twice (PDF section 10.1)."""

    is_dup = True

    def __init__(self):
        self.name = "dup"

    def choose_k(self, est, unacked_older, newest, confirmed_holes=()) -> int:
        return 0

    def select_tokens(self, est, unacked_older, newest, confirmed_holes=()):
        return [newest], 0


class RetxOnlyController(BaseController):
    """A2 baseline: UDP with 1-RTT fast hole retransmission + RTO only, zero proactive copies (k=0).

    Each confirmed hole is fast-retransmitted once (matching TCP SACK fast retransmit);
    if the retransmission is also lost, Sender.on_timeout() recovers it via RTO.
    """

    def __init__(self, max_tokens: int = 10):
        self.max_tokens = max_tokens
        self.name = "retx_only"
        self._fast_retxed: set[int] = set()

    def choose_k(self, est, unacked_older, newest, confirmed_holes=()) -> int:
        return 0

    def select_tokens(self, est, unacked_older, newest, confirmed_holes=()):
        cap = self.max_tokens - 1
        unacked_set = set(unacked_older)
        # Drop acked entries to bound memory
        self._fast_retxed &= unacked_set
        picked: List[int] = []
        for h in sorted(confirmed_holes):
            if len(picked) >= cap:
                break
            if h in unacked_set and h != newest and h not in self._fast_retxed:
                picked.append(h)
                self._fast_retxed.add(h)
        return sorted(set(picked + [newest])), 0


class AdaptiveController(BaseController):
    """Rule-based buffer-aware adaptive redundancy controller (PDF section 4.4).

    Rules:
        1. Estimate p, b, RTT, buffer_ms from feedback.
        2. Loss-driven window:
             if p < loss_floor: k_loss = 0
             else:              k_loss = 1 + ceil(burst_mult * b)
        3. Buffer scaling (when buffer_aware=True):
             if buffer_ms > buf_high_ms: k = k_loss // 2
             elif buffer_ms < buf_low_ms: k = k_loss * 2
             else:                        k = k_loss
        4. Never repeat acknowledged tokens (select only from unacked_older).
        5. Cap: k <= min(k_max, max_tokens_per_pkt - 1).
    """

    def __init__(self, cfg: Optional[ControllerConfig] = None, buffer_aware: bool = True):
        self.cfg = cfg or ControllerConfig()
        self.buffer_aware = buffer_aware
        self.name = "full" if buffer_aware else "adaptive_only"

    def choose_k(self, est, unacked_older, newest, confirmed_holes=()) -> int:
        p = est.p_est
        b = est.effective_burst
        if p < self.cfg.loss_floor:
            k_loss = 0
        else:
            k_loss = 1 + math.ceil(self.cfg.burst_mult * b)

        if self.buffer_aware:
            buf = est.buffer_ms
            if buf > self.cfg.buf_high_ms:
                k = k_loss // 2
            elif buf < self.cfg.buf_low_ms:
                k = k_loss * 2
            else:
                k = k_loss
        else:
            k = k_loss

        cap = min(self.cfg.k_max, self.cfg.max_tokens_per_pkt - 1)
        return max(0, min(k, cap))

    def select_tokens(self, est, unacked_older, newest, confirmed_holes=()):
        cap = min(self.cfg.k_max, self.cfg.max_tokens_per_pkt - 1)
        k_capped = self.choose_k(est, unacked_older, newest, confirmed_holes)
        unacked_set = set(unacked_older)

        picked: List[int] = []
        picked_set = set()

        # Priority 1: confirmed holes (unacked tokens strictly below highest_seen),
        # earliest first so head-of-line unblocks in 1 RTT without waiting for RTO.
        for h in sorted(confirmed_holes):
            if len(picked) >= cap:
                break
            if h in unacked_set and h not in picked_set and h != newest:
                picked.append(h)
                picked_set.add(h)

        # Priority 2: most recent unacked tokens for proactive burst protection,
        # up to k_capped total older tokens.
        for i in reversed(unacked_older):
            if len(picked) >= k_capped:
                break
            if i != newest and i not in picked_set:
                picked.append(i)
                picked_set.add(i)

        return sorted(picked + [newest]), k_capped


class RevisedAdaptiveController(BaseController):
    """B1 publication controller: RTT-normalized buffer-runway redundancy + rate-limited hole retx.

    Design principles (tuned on seeds 1000..1019, validated on 2000..2019, frozen prior to 0..29):
      1. Clean link (p_est < loss_floor): k = 0.
      2. Low RTT (< 100 ms): reactive 1-RTT hole recovery is faster than the 200 ms stall
         threshold, so use k = 1 for short bursts (b <= 2.2) and drop to k = 0 when playout
         buffer runway exceeds 3 * srtt + 120 ms (keeping k = 1 only for long bursts b >= 5).
      3. High RTT (>= 100 ms) or low buffer (< 1.5 * srtt + 60 ms): ramp k with burst length
         up to k_cap so long bursts do not trigger >1 RTT stalls.
      4. Confirmed holes are fast-retransmitted with a per-hole cooldown (~half unacked window,
         clamped to [2, 5] packets) to avoid spamming duplicate hole copies every packet.
    """

    def __init__(
        self,
        cfg: Optional[ControllerConfig] = None,
        buffer_aware: bool = True,
        rtt_safe_mult: Optional[float] = None,
        rtt_high_ms: Optional[float] = None,
        use_burst_term: bool = True,
        holes_first: bool = True,
    ):
        self.cfg = cfg or ControllerConfig()
        self.buffer_aware = buffer_aware
        self.rtt_safe_mult = self.cfg.rtt_safe_mult if rtt_safe_mult is None else float(rtt_safe_mult)
        self.rtt_high_ms = self.cfg.rtt_high_ms if rtt_high_ms is None else float(rtt_high_ms)
        self.use_burst_term = use_burst_term
        self.holes_first = holes_first
        self.k_cap = min(self.cfg.k_max, self.cfg.max_tokens_per_pkt - 1)
        self.name = "b1" if buffer_aware else "b1_raw"
        self._last_hole_seq: dict[int, int] = {}

    def choose_k(self, est, unacked_older, newest, confirmed_holes=()) -> int:
        p = est.p_est
        if p < self.cfg.loss_floor:
            return 0

        b = est.effective_burst if self.use_burst_term else 1.0
        srtt_ms = (est.srtt_s * 1000.0) if est.srtt_s is not None else 50.0
        buf_ms = est.buffer_ms if self.buffer_aware else 0.0

        if srtt_ms < self.rtt_high_ms:
            if b <= 2.2:
                k_base = 1
            else:
                k_base = min(self.k_cap, 1 + math.ceil(1.0 * b))
        else:
            k_base = min(self.k_cap, 1 + math.ceil(1.25 * b))

        if not self.buffer_aware:
            return max(0, min(k_base, self.k_cap))

        rich_buf = self.rtt_safe_mult * srtt_ms + 120.0
        low_buf = 1.5 * srtt_ms + 60.0

        if buf_ms >= rich_buf:
            if srtt_ms < self.rtt_high_ms:
                k = 0 if b < 5.0 else 1
            else:
                k = max(0, k_base // 3)
        elif buf_ms >= low_buf:
            if srtt_ms < self.rtt_high_ms:
                k = 1 if b < 5.0 else min(2, k_base)
            else:
                k = max(1, (k_base + 1) // 2)
        else:
            k = k_base

        return max(0, min(k, self.k_cap))

    def select_tokens(self, est, unacked_older, newest, confirmed_holes=()):
        k_capped = self.choose_k(est, unacked_older, newest, confirmed_holes)
        unacked_set = set(unacked_older)
        for h in list(self._last_hole_seq):
            if h not in unacked_set:
                del self._last_hole_seq[h]

        cooldown_pkts = max(2, min(5, max(2, len(unacked_older) // 2)))

        picked: List[int] = []
        picked_set = set()

        if self.holes_first:
            for h in sorted(confirmed_holes):
                if len(picked) >= self.k_cap:
                    break
                if h in unacked_set and h != newest:
                    if newest - self._last_hole_seq.get(h, -10**9) >= cooldown_pkts:
                        picked.append(h)
                        picked_set.add(h)
                        self._last_hole_seq[h] = newest

        for i in reversed(unacked_older):
            if len(picked) >= k_capped:
                break
            if i != newest and i not in picked_set:
                picked.append(i)
                picked_set.add(i)

        return sorted(picked + [newest]), k_capped
