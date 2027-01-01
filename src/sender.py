"""Sender state machine with token-bucket rate limiter and k-logging (PDF sections 4.1, 7).

Pure, clock-injected state machine shared by the virtual-time simulator and
future real-socket driver.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Dict, List, Optional, Set, Tuple

from controller import BaseController, ControllerConfig, NetworkEstimator
from netmodel import UDP_IP_OVERHEAD
from packet import DataPacket, FeedbackPacket, NO_ECHO, NO_TOKEN, encode_packet


@dataclass
class KLogEntry:
    t: float
    token_idx: int
    chosen_k: int
    actual_redundant: int
    p_est: float
    b_est: float
    srtt_ms: float
    buffer_ms: float


class TokenBucket:
    """Lazy byte-level token bucket for sender rate limiting (PDF step 3.4)."""

    def __init__(self, rate_bps: Optional[float], burst_bytes: int = 4096):
        self.rate_bps = rate_bps
        self.capacity = float(burst_bytes)
        self._tokens = float(burst_bytes)
        self._last_t: Optional[float] = None

    @property
    def enabled(self) -> bool:
        return self.rate_bps is not None and self.rate_bps > 0

    def _refill(self, now: float) -> None:
        if not self.enabled:
            return
        if self._last_t is None:
            self._last_t = now
            return
        dt = max(0.0, now - self._last_t)
        self._tokens = min(self.capacity, self._tokens + dt * self.rate_bps / 8.0)
        self._last_t = now

    def available_bytes(self, now: float) -> float:
        if not self.enabled:
            return float("inf")
        self._refill(now)
        return self._tokens

    def wait_time_for(self, now: float, nbytes: int) -> float:
        if not self.enabled:
            return 0.0
        avail = self.available_bytes(now)
        if nbytes <= avail:
            return 0.0
        deficit = nbytes - avail
        return deficit * 8.0 / self.rate_bps

    def consume(self, now: float, nbytes: int) -> None:
        if not self.enabled:
            return
        self._refill(now)
        self._tokens -= nbytes


class Sender:
    def __init__(
        self,
        session_id: int,
        controller: BaseController,
        cfg: Optional[ControllerConfig] = None,
        rto_floor: float = 0.05,
    ):
        self.session_id = session_id
        self.controller = controller
        self.cfg = cfg or ControllerConfig()
        self.rto_floor = rto_floor

        self.estimator = NetworkEstimator(self.cfg)
        self.bucket = TokenBucket(self.cfg.rate_limit_bps, self.cfg.bucket_burst_bytes)
        self.proactive_bucket: Optional[TokenBucket] = (
            TokenBucket(self.cfg.rate_limit_bps, self.cfg.bucket_burst_bytes)
            if (self.cfg.use_tfrc and self.cfg.tfrc_proactive_only)
            else None
        )
        self._first_token_t: Optional[float] = None
        self._base_bytes_total: int = 0

        self.cum_ack: int = 0
        self.sacked: Set[int] = set()
        self.highest_seen: int = -1
        self.newest: int = -1
        self.seq: int = 0
        self.payloads: Dict[int, bytes] = {}
        self.last_tx: Dict[int, float] = {}
        self.send_ts_map: Dict[int, float] = {}
        self._sampled_ts: Set[int] = set()
        self.backoff: int = 1
        self._rto_deadline: Optional[float] = None

        self.stats: Dict[str, int] = {
            "packets": 0,
            "token_entries": 0,
            "wire_bytes": 0,
            "retx_packets": 0,
            "redundancy_dropped_by_bucket": 0,
        }
        self.k_log: List[KLogEntry] = []

    # ------------------------------------------------------------ helpers
    def _unacked_upto(self, hi: int) -> List[int]:
        return [j for j in range(self.cum_ack, hi + 1) if j not in self.sacked]

    def _confirmed_holes(self, unacked_older: List[int]) -> List[int]:
        if self.highest_seen < 0:
            return []
        thresh = max(1, int(self.cfg.hole_reorder_thresh))
        return [j for j in unacked_older if j <= self.highest_seen - thresh]

    def _packet_wire_size(self, send_ts_ms: int, idxs: List[int]) -> int:
        pkt = DataPacket(
            session_id=self.session_id,
            seq=self.seq,
            send_ts_ms=send_ts_ms,
            tokens=[(i, self.payloads[i]) for i in idxs],
        )
        return UDP_IP_OVERHEAD + len(encode_packet(pkt))

    def _emit_packet(
        self, now: float, idxs: List[int], is_retx: bool, respect_bucket: bool = True
    ) -> Tuple[float, DataPacket, int]:
        send_ts_ms = int(round(now * 1000.0)) & 0xFFFFFFFF
        wire_size = self._packet_wire_size(send_ts_ms, idxs)
        send_time = now
        if respect_bucket and self.bucket.enabled:
            wait = self.bucket.wait_time_for(now, wire_size)
            if wait > 0:
                send_time = now + wait
                send_ts_ms = int(round(send_time * 1000.0)) & 0xFFFFFFFF
            self.bucket.consume(send_time, wire_size)

        pkt = DataPacket(
            session_id=self.session_id,
            seq=self.seq,
            send_ts_ms=send_ts_ms,
            tokens=[(i, self.payloads[i]) for i in idxs],
        )
        self.seq += 1
        self.send_ts_map[send_ts_ms] = send_time
        for i in idxs:
            self.last_tx[i] = send_time
        self.stats["packets"] += 1
        self.stats["token_entries"] += len(idxs)
        self.stats["wire_bytes"] += wire_size
        if is_retx:
            self.stats["retx_packets"] += 1
        return (send_time, pkt, wire_size)

    def _update_rto_deadline(self, now: float) -> None:
        if self.newest < 0:
            self._rto_deadline = None
            return
        ul = self._unacked_upto(self.newest)
        if not ul:
            self._rto_deadline = None
            return
        rto = self.estimator.rto(self.rto_floor) * self.backoff
        self._rto_deadline = max(now, min(self.last_tx[i] for i in ul) + rto)

    def _shed_for_bucket(
        self, now: float, idxs: List[int], newest: int, confirmed_holes: Set[int], send_ts_ms: int
    ) -> List[int]:
        """Drop redundant tokens first if packet exceeds currently available bucket bytes."""
        cur = list(idxs)
        # Split-budget TFRC: cap ONLY proactive redundancy bytes via proactive_bucket
        if self.proactive_bucket is not None and len(cur) > 1:
            proactive = [i for i in cur if i != newest and i not in confirmed_holes]
            base_tokens = [i for i in cur if i == newest or i in confirmed_holes]
            base_sz = self._packet_wire_size(send_ts_ms, base_tokens)
            avail_pro = (
                self.proactive_bucket.available_bytes(now)
                if self.proactive_bucket.enabled
                else 0.0
            )
            for tok in proactive:
                extra = self._packet_wire_size(send_ts_ms, cur) - base_sz
                if extra <= avail_pro:
                    break
                cur.remove(tok)
                self.stats["redundancy_dropped_by_bucket"] += 1
            extra_final = max(0, self._packet_wire_size(send_ts_ms, cur) - base_sz)
            if extra_final > 0 and self.proactive_bucket.enabled:
                self.proactive_bucket.consume(now, extra_final)

        if not self.bucket.enabled or len(cur) <= 1:
            return cur
        avail = self.bucket.available_bytes(now)
        # Drop order: proactive repeats (oldest first), then confirmed holes (newest first)
        proactive = [i for i in cur if i != newest and i not in confirmed_holes]
        holes = [i for i in reversed(cur) if i != newest and i in confirmed_holes]
        drop_order = proactive + holes
        for tok in drop_order:
            if self._packet_wire_size(send_ts_ms, cur) <= avail:
                break
            cur.remove(tok)
            self.stats["redundancy_dropped_by_bucket"] += 1
        return cur

    # ------------------------------------------------------------ events
    def on_token(self, now: float, idx: int, payload: bytes) -> List[Tuple[float, DataPacket, int]]:
        """Handle generation of a new token. Returns list of (send_time, DataPacket, wire_size)."""
        if self._first_token_t is None:
            self._first_token_t = now
        self._base_bytes_total += UDP_IP_OVERHEAD + 16 + 3 + len(payload)
        self.payloads[idx] = payload
        self.newest = idx
        unacked_older = [i for i in self._unacked_upto(idx) if i != idx]
        holes = self._confirmed_holes(unacked_older)
        idxs, chosen_k = self.controller.select_tokens(self.estimator, unacked_older, idx, holes)
        if idx not in idxs:
            idxs = sorted(idxs + [idx])

        send_ts_ms = int(round(now * 1000.0)) & 0xFFFFFFFF
        idxs = self._shed_for_bucket(now, idxs, idx, set(holes), send_ts_ms)

        emitted: List[Tuple[float, DataPacket, int]] = []
        if self.controller.is_dup:
            emitted.append(self._emit_packet(now, [idx], is_retx=False))
            emitted.append(self._emit_packet(now, [idx], is_retx=False))
        else:
            emitted.append(self._emit_packet(now, idxs, is_retx=False))

        actual_red = sum(len(p.tokens) for _, p, _ in emitted) - 1
        srtt_ms = self.estimator.srtt_s * 1000.0 if self.estimator.srtt_s is not None else 0.0
        self.k_log.append(
            KLogEntry(
                t=now,
                token_idx=idx,
                chosen_k=chosen_k,
                actual_redundant=actual_red,
                p_est=self.estimator.p_est,
                b_est=self.estimator.effective_burst,
                srtt_ms=srtt_ms,
                buffer_ms=self.estimator.buffer_ms,
            )
        )
        self._update_rto_deadline(now)
        return emitted

    def on_feedback(self, now: float, fb: FeedbackPacket) -> None:
        """Process a FeedbackPacket from the receiver."""
        tx_time = None
        if fb.echo_ts_ms != NO_ECHO and fb.echo_ts_ms not in self._sampled_ts:
            tx_time = self.send_ts_map.get(fb.echo_ts_ms)
            if tx_time is not None:
                self._sampled_ts.add(fb.echo_ts_ms)
        self.estimator.on_feedback(now, fb, tx_time)

        new_sacked = {
            fb.cum_ack + d for d in range(64) if (fb.token_sack_mask >> d) & 1
        }
        progress = fb.cum_ack > self.cum_ack or bool(new_sacked - self.sacked)
        if fb.highest_seen != NO_TOKEN:
            self.highest_seen = max(self.highest_seen, fb.highest_seen)
        self.cum_ack = max(self.cum_ack, fb.cum_ack)
        self.sacked = {x for x in (self.sacked | new_sacked) if x >= self.cum_ack}
        # Free memory for cumulatively acknowledged payloads
        for old_i in list(self.payloads):
            if old_i < self.cum_ack:
                del self.payloads[old_i]
        if progress:
            self.backoff = 1
        if self.cfg.use_tfrc:
            self._update_tfrc_rate(now)
        self._update_rto_deadline(now)

    def _update_tfrc_rate(self, now: float = 0.0) -> None:
        """RFC 5348 TCP-Friendly Rate Control (TFRC) equation-based byte-rate limit."""
        rtt = self.estimator.srtt_s if (self.estimator.srtt_s and self.estimator.srtt_s > 0.001) else 0.05
        p = max(1e-4, min(0.5, float(self.estimator.p_est)))
        pkt_sz = max(64.0, self.stats["wire_bytes"] / max(1, self.stats["packets"]))
        t_rto = max(0.2, 4.0 * rtt)
        denom = (
            rtt * math.sqrt(2.0 * p / 3.0)
            + t_rto * min(1.0, 3.0 * math.sqrt(3.0 * p / 8.0)) * p * (1.0 + 32.0 * p * p)
        )
        x_bps = (8.0 * pkt_sz / denom) if denom > 1e-9 else 1e6
        hi_cap = float(self.cfg.rate_limit_bps) if (self.cfg.rate_limit_bps and self.cfg.rate_limit_bps > 0) else 500_000.0
        if self.proactive_bucket is not None:
            # Split-budget TFRC: reserve base token stream rate, cap ONLY proactive copies
            elapsed = (now - self._first_token_t) if (self._first_token_t is not None and now > self._first_token_t + 0.05) else 0.0
            base_bps = (8.0 * self._base_bytes_total / elapsed) if elapsed > 0 else 36_000.0
            base_bps = max(12_000.0, min(60_000.0, base_bps))
            pro_bps = max(0.0, min(hi_cap, x_bps - base_bps))
            if pro_bps > 100.0:
                self.proactive_bucket.rate_bps = pro_bps
            else:
                self.proactive_bucket.rate_bps = None
                self.proactive_bucket._tokens = 0.0
        else:
            lo_floor = float(self.cfg.tfrc_min_bps)
            self.bucket.rate_bps = max(lo_floor, min(hi_cap, x_bps))

    def on_timeout(self, now: float) -> List[Tuple[float, DataPacket, int]]:
        """Handle RTO expiration (tail-loss recovery)."""
        if self._rto_deadline is None or now + 1e-12 < self._rto_deadline:
            return []
        if self.newest < 0:
            self._rto_deadline = None
            return []
        rto = self.estimator.rto(self.rto_floor) * self.backoff
        overdue = [i for i in self._unacked_upto(self.newest) if self.last_tx[i] + rto <= now + 1e-12]
        emitted: List[Tuple[float, DataPacket, int]] = []
        if overdue:
            idxs = overdue[: self.cfg.max_tokens_per_pkt]
            emitted.append(self._emit_packet(now, idxs, is_retx=True))
            self.backoff = min(self.backoff * 2, 8)
        self._update_rto_deadline(now)
        return emitted

    def next_timeout(self) -> Optional[float]:
        return self._rto_deadline
