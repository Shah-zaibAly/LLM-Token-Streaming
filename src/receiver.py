"""Receiver, playout buffer, pacer, and feedback generator (PDF sections 4.5, 7).

Written as a pure clock-injected state machine so both the virtual-time
simulator and the future real-socket driver share identical logic.
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Tuple

from controller import ControllerConfig
from packet import DataPacket, DonePacket, FeedbackPacket, NO_ECHO, NO_TOKEN


class Receiver:
    def __init__(
        self,
        session_id: int,
        cfg: Optional[ControllerConfig] = None,
        paced: bool = False,
        display_rate_tps: Optional[float] = None,
        rtt_hint_ms: float = 50.0,
    ):
        self.session_id = session_id
        self.cfg = cfg or ControllerConfig()
        self.paced = paced
        self.display_rate_tps = display_rate_tps
        self.rtt_hint_ms = rtt_hint_ms

        if self.paced and (self.display_rate_tps is None or self.display_rate_tps <= 0):
            raise ValueError("paced mode requires a positive display_rate_tps")

        # Token reassembly state
        self.first_arrival: Dict[int, float] = {}
        self.display_t: Dict[int, float] = {}
        self.cum_ack: int = 0
        self.highest_seen: int = -1
        self.done_total: Optional[int] = None

        # DATA sequence tracking for feedback & local burst estimate
        self.highest_seq: int = -1
        self._seq_received_set: set[int] = set()
        self._local_cur_run: int = 0
        self._local_burst_est: float = 1.0
        self._local_burst_count: int = 0
        self._any_gap_seen: bool = False
        self._last_echo_ts_ms: int = 0
        self._last_data_t: Optional[float] = None

        # Feedback scheduling
        self.fb_interval_s = self.cfg.feedback_interval_ms / 1000.0
        self._next_fb_t: Optional[float] = None
        self.feedbacks_sent: int = 0

        # Pacer / playout buffer state
        self.next_display_idx: int = 0
        self._first_ready_t: Optional[float] = None
        self._playout_started: bool = False
        self._next_release_t: Optional[float] = None
        self._in_underrun: bool = False
        self._underrun_start_t: Optional[float] = None
        self.underrun_count: int = 0
        self.underrun_time_s: float = 0.0
        self.prebuf_chosen_ms: float = 0.0

        # Diagnostics
        self.buffer_trace: List[Tuple[float, float]] = []

    # ------------------------------------------------------------ helpers
    def _is_complete(self) -> bool:
        return (
            self.done_total is not None
            and self.cum_ack >= self.done_total
            and self.next_display_idx >= self.done_total
        )

    def _window_stats(self) -> Tuple[int, int, int]:
        """Return (pkts_received, pkts_expected, seq_recv_mask) for last 64 DATA seqs."""
        if self.highest_seq < 0:
            return 0, 0, 0
        lo = max(0, self.highest_seq - 63)
        expected = self.highest_seq - lo + 1
        mask = 0
        received = 0
        for s in range(lo, self.highest_seq + 1):
            if s in self._seq_received_set:
                d = self.highest_seq - s
                mask |= 1 << d
                received += 1
        return received, expected, mask

    def _token_sack_mask(self) -> int:
        mask = 0
        for d in range(64):
            if (self.cum_ack + d) in self.first_arrival:
                mask |= 1 << d
        return mask

    def buffer_ms(self) -> int:
        """Current buffered text ahead of the display cursor, in milliseconds."""
        if not self.paced or not self.display_rate_tps:
            return 0
        buffered_tokens = max(0, self.cum_ack - self.next_display_idx)
        return int(round(buffered_tokens / self.display_rate_tps * 1000.0))

    def _record_buf(self, now: float) -> None:
        if self.paced:
            self.buffer_trace.append((now, float(self.buffer_ms())))

    def _make_feedback(self, echo_ts_ms: int) -> FeedbackPacket:
        self.feedbacks_sent += 1
        pkts_rx, pkts_exp, seq_mask = self._window_stats()
        return FeedbackPacket(
            session_id=self.session_id,
            cum_ack=self.cum_ack,
            highest_seen=self.highest_seen if self.highest_seen >= 0 else NO_TOKEN,
            pkts_received=pkts_rx,
            pkts_expected=pkts_exp,
            buffer_ms=self.buffer_ms(),
            echo_ts_ms=echo_ts_ms,
            highest_seq=self.highest_seq if self.highest_seq >= 0 else 0xFFFFFFFF,
            token_sack_mask=self._token_sack_mask(),
            seq_recv_mask=seq_mask,
        )

    def _compute_prebuf_ms(self) -> float:
        if not self._any_gap_seen:
            return self.cfg.prebuf_min_ms
        token_ms = 1000.0 / self.display_rate_tps
        raw = (
            self.cfg.prebuf_rtt_mult * self.rtt_hint_ms
            + self.cfg.prebuf_burst_mult * self._local_burst_est * token_ms
        )
        return min(self.cfg.prebuf_max_ms, max(self.cfg.prebuf_min_ms, raw))

    def _drain_ready(self, now: float, newly_contiguous_start: int) -> List[int]:
        """Release tokens according to raw or paced mode. Returns indices displayed now."""
        shown: List[int] = []
        if not self.paced:
            for idx in range(newly_contiguous_start, self.cum_ack):
                if idx not in self.display_t:
                    self.display_t[idx] = now
                    shown.append(idx)
                    self.next_display_idx = max(self.next_display_idx, idx + 1)
            return shown

        # Paced mode
        if self.cum_ack == 0:
            return shown

        interval = 1.0 / self.display_rate_tps
        if self._first_ready_t is None:
            self._first_ready_t = now
            self.prebuf_chosen_ms = self._compute_prebuf_ms()
            self._next_release_t = now + self.prebuf_chosen_ms / 1000.0
            # If sender is already done and everything is already here, start immediately
            if self.done_total is not None and self.cum_ack >= self.done_total:
                self._next_release_t = now
            self._record_buf(now)

        # Recover from an active underrun the moment the needed token arrives
        if self._in_underrun and self.next_display_idx < self.cum_ack:
            self.underrun_count += 1
            self.underrun_time_s += max(0.0, now - self._underrun_start_t)
            self._in_underrun = False
            self._underrun_start_t = None
            idx = self.next_display_idx
            self.display_t[idx] = now
            shown.append(idx)
            self.next_display_idx += 1
            self._next_release_t = now + interval
            self._record_buf(now)

        # Release any tokens whose scheduled display time has arrived
        while self._next_release_t is not None and now + 1e-12 >= self._next_release_t:
            if self.next_display_idx < self.cum_ack:
                idx = self.next_display_idx
                # Display at the scheduled release time (or now if starting late)
                rel_t = now if not self._playout_started else self._next_release_t
                self.display_t[idx] = rel_t
                shown.append(idx)
                self.next_display_idx += 1
                self._playout_started = True
                self._next_release_t = rel_t + interval
                self._record_buf(rel_t)
                if self.done_total is not None and self.next_display_idx >= self.done_total:
                    self._next_release_t = None
                    break
            else:
                # Buffer is empty when a token is due -> underrun
                if self.done_total is not None and self.next_display_idx >= self.done_total:
                    self._next_release_t = None
                elif self._playout_started and not self._in_underrun:
                    self._in_underrun = True
                    self._underrun_start_t = self._next_release_t
                    self._next_release_t = None
                elif not self._playout_started:
                    # Token 0 was ready, pre-buffer elapsed, waiting on next contiguous token
                    self._next_release_t = None
                break

        return shown

    # ------------------------------------------------------------ events
    def on_data(self, now: float, pkt: DataPacket) -> List[FeedbackPacket]:
        """Handle an arriving DATA packet. Returns any immediate FeedbackPackets."""
        self._last_data_t = now
        self._last_echo_ts_ms = pkt.send_ts_ms
        first_pkt = self.highest_seq < 0
        gap_detected = False

        # Sequence tracking & local burst estimation (for adaptive pre-buffer)
        if pkt.seq > self.highest_seq:
            if self.highest_seq >= 0 and pkt.seq > self.highest_seq + 1:
                gap_len = pkt.seq - self.highest_seq - 1
                gap_detected = True
                self._any_gap_seen = True
                self._local_cur_run = gap_len
                self._local_burst_count += 1
                if self._local_burst_count == 1:
                    self._local_burst_est = float(gap_len)
                else:
                    self._local_burst_est = 0.65 * self._local_burst_est + 0.35 * float(gap_len)
            self.highest_seq = pkt.seq
        self._seq_received_set.add(pkt.seq)
        # Bound set size to keep memory small
        if len(self._seq_received_set) > 256:
            cutoff = self.highest_seq - 128
            self._seq_received_set = {s for s in self._seq_received_set if s >= cutoff}

        # Deduplicate and record first arrival time for every token in pkt
        had_hole = self.cum_ack <= self.highest_seen
        old_cum = self.cum_ack
        for idx, _payload in pkt.tokens:
            if idx not in self.first_arrival:
                self.first_arrival[idx] = now
            if idx > self.highest_seen:
                self.highest_seen = idx

        while self.cum_ack in self.first_arrival:
            self.cum_ack += 1
        unblocked_hole = had_hole and (self.cum_ack > old_cum)

        self._drain_ready(now, old_cum)
        self._record_buf(now)

        # Schedule periodic feedback if active
        if not self._is_complete():
            if self._next_fb_t is None or first_pkt:
                self._next_fb_t = now + self.fb_interval_s

        fbs: List[FeedbackPacket] = []
        if first_pkt or gap_detected or unblocked_hole:
            fbs.append(self._make_feedback(pkt.send_ts_ms))
            if not self._is_complete():
                self._next_fb_t = now + self.fb_interval_s
        return fbs

    def on_done(self, now: float, pkt: DonePacket) -> List[FeedbackPacket]:
        """Handle a DONE packet announcing total token count."""
        self.done_total = pkt.total_tokens
        self._drain_ready(now, self.cum_ack)
        if self._is_complete():
            self._next_fb_t = None
        return [self._make_feedback(NO_ECHO)]

    def on_tick(self, now: float) -> Tuple[List[int], List[FeedbackPacket]]:
        """Advance timers to `now`. Returns (displayed_token_indices, feedbacks)."""
        shown = self._drain_ready(now, self.cum_ack)
        fbs: List[FeedbackPacket] = []

        if self._next_fb_t is not None and now + 1e-12 >= self._next_fb_t:
            still_incomplete = not self._is_complete()
            has_open_hole = self.cum_ack <= self.highest_seen
            recently_active = (
                self._last_data_t is not None and (now - self._last_data_t) <= 2.0
            )
            if still_incomplete and (has_open_hole or recently_active):
                # Do not echo a stale DATA timestamp on periodic heartbeats;
                # otherwise the sender would misread idle/gap time as RTT.
                fbs.append(self._make_feedback(NO_ECHO))
                self._next_fb_t = now + self.fb_interval_s
            else:
                self._next_fb_t = None

        return shown, fbs

    def next_event_time(self) -> Optional[float]:
        """Earliest future timer (display release or periodic feedback)."""
        cands = []
        if self._next_release_t is not None:
            cands.append(self._next_release_t)
        if self._next_fb_t is not None:
            cands.append(self._next_fb_t)
        return min(cands) if cands else None

    def get_display_times(self, n_tokens: int) -> List[float]:
        """Return display_t[0..n_tokens-1], with math.inf for undelivered tokens."""
        out: List[float] = []
        for i in range(n_tokens):
            out.append(self.display_t.get(i, math.inf))
        return out
