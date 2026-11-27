"""Network model: one-way links with delay, jitter, loss and a rate limit.

Used by the virtual-time simulator. The Linux script
experiments/netem_setup.sh applies the SAME parameters with `tc netem`, so
simulator and real-network runs use identical conditions.

Time is in SECONDS (floats). Sizes are in BYTES. A packet is sent with
Link.send(now, size) which returns its arrival time, or None if it was dropped.

Loss models
-----------
* Bernoulli(p):        every packet is lost independently with probability p.
* GilbertElliott(p,L): two states. GOOD loses nothing, BAD loses everything.
    P(BAD->GOOD) = 1/L          (so mean burst length = L packets)
    P(GOOD->BAD) = p/(1-p)/L    (so long-run loss rate = p exactly)
  Derivation: stationary P(BAD) = pgb/(pgb+pbg) = p  =>  pgb = p*pbg/(1-p).
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from typing import List, Optional

UDP_IP_OVERHEAD = 28  # bytes of IPv4 + UDP headers added to every datagram


# ---------------------------------------------------------------- loss models
class LossModel:
    def lost(self) -> bool:  # pragma: no cover - interface
        raise NotImplementedError


class NoLoss(LossModel):
    def lost(self) -> bool:
        return False


class Bernoulli(LossModel):
    def __init__(self, p: float, rng: random.Random):
        if not 0.0 <= p < 1.0:
            raise ValueError("p must be in [0, 1)")
        self.p = p
        self.rng = rng

    def lost(self) -> bool:
        return self.rng.random() < self.p


class GilbertElliott(LossModel):
    GOOD, BAD = 0, 1

    def __init__(self, p: float, burst: float, rng: random.Random):
        if not 0.0 < p < 1.0:
            raise ValueError("p must be in (0, 1)")
        if burst < 1.0:
            raise ValueError("mean burst length must be >= 1")
        self.p, self.burst, self.rng = p, burst, rng
        self.p_bg = 1.0 / burst
        self.p_gb = p * self.p_bg / (1.0 - p)
        if self.p_gb > 1.0:
            raise ValueError("loss rate too high for this burst length")
        # start from the stationary distribution so there is no warm-up bias
        self.state = self.BAD if rng.random() < p else self.GOOD

    def lost(self) -> bool:
        drop = self.state == self.BAD
        r = self.rng.random()
        if self.state == self.BAD:
            if r < self.p_bg:
                self.state = self.GOOD
        else:
            if r < self.p_gb:
                self.state = self.BAD
        return drop


# ----------------------------------------------------------------------- link
class Link:
    """One direction of a path: loss, then a rate-limited drop-tail queue,
    then propagation delay with optional jitter. Order of packets is kept
    (no reordering) unless allow_reorder=True."""

    def __init__(
        self,
        delay_s: float,
        loss: LossModel,
        rng: random.Random,
        jitter_s: float = 0.0,
        rate_bps: Optional[float] = None,
        queue_bytes: int = 64 * 1024,
        allow_reorder: bool = False,
    ):
        self.delay_s = delay_s
        self.jitter_s = jitter_s
        self.loss = loss
        self.rng = rng
        self.rate_bps = rate_bps
        self.queue_bytes = queue_bytes
        self.allow_reorder = allow_reorder
        self._busy_until = 0.0     # when the transmitter becomes free
        self._last_arrival = 0.0
        # statistics
        self.sent = 0
        self.dropped_loss = 0
        self.dropped_queue = 0
        self.bytes_sent = 0        # bytes offered to the link
        self.bytes_delivered = 0

    def send(self, now: float, size: int) -> Optional[float]:
        self.sent += 1
        self.bytes_sent += size
        if self.loss.lost():
            self.dropped_loss += 1
            return None
        depart = now
        if self.rate_bps:
            backlog_s = max(0.0, self._busy_until - now)
            backlog_bytes = backlog_s * self.rate_bps / 8.0
            if backlog_bytes + size > self.queue_bytes:
                self.dropped_queue += 1
                return None
            start = max(now, self._busy_until)
            self._busy_until = start + size * 8.0 / self.rate_bps
            depart = self._busy_until
        jitter = self.rng.uniform(-self.jitter_s, self.jitter_s) if self.jitter_s else 0.0
        arrival = depart + max(0.0, self.delay_s + jitter)
        if not self.allow_reorder:
            arrival = max(arrival, self._last_arrival)
        self._last_arrival = arrival
        self.bytes_delivered += size
        return arrival

    @property
    def loss_rate_measured(self) -> float:
        return (self.dropped_loss + self.dropped_queue) / self.sent if self.sent else 0.0


# ------------------------------------------------------------------ condition
@dataclass(frozen=True)
class Condition:
    """One network setting. Same fields feed the simulator and tc netem."""
    id: int
    name: str
    loss_model: str          # "none" | "bernoulli" | "ge"
    loss: float              # average loss rate, e.g. 0.05
    burst: float             # mean burst length in packets (ge only)
    rtt_ms: float            # round-trip time
    bw_mbps: Optional[float] # bottleneck rate; None = unlimited
    jitter_ms: float = 2.0
    queue_bytes: int = 64 * 1024

    def label(self) -> str:
        if self.loss_model == "none":
            lm = "no loss"
        elif self.loss_model == "bernoulli":
            lm = f"Bernoulli {self.loss*100:g}%"
        else:
            lm = f"GE {self.loss*100:g}% burst {self.burst:g}"
        bw = f", {self.bw_mbps:g} Mbps" if self.bw_mbps else ""
        return f"#{self.id} {lm}, RTT {self.rtt_ms:g} ms{bw}"


# The 11 conditions of the experiment matrix (doc section 9.1).
CONDITIONS: List[Condition] = [
    Condition(1, "clean", "none", 0.0, 0, 50, 10),
    Condition(2, "bern1", "bernoulli", 0.01, 0, 50, 10),
    Condition(3, "bern3", "bernoulli", 0.03, 0, 50, 10),
    Condition(4, "bern5", "bernoulli", 0.05, 0, 50, 10),
    Condition(5, "ge-b2", "ge", 0.05, 2, 50, 10),
    Condition(6, "ge-b4", "ge", 0.05, 4, 50, 10),
    Condition(7, "ge-b8", "ge", 0.05, 8, 50, 10),
    Condition(8, "ge-b4-rtt20", "ge", 0.05, 4, 20, 10),
    Condition(9, "ge-b4-rtt100", "ge", 0.05, 4, 100, 10),
    Condition(10, "ge-b4-rtt200", "ge", 0.05, 4, 200, 10),
    Condition(11, "ge-b4-1mbps", "ge", 0.05, 4, 50, 1),
]


def condition_by_id(cid: int) -> Condition:
    for c in CONDITIONS:
        if c.id == cid:
            return c
    raise KeyError(cid)


def _loss_for(cond: Condition, rng: random.Random) -> LossModel:
    if cond.loss_model == "none" or cond.loss <= 0:
        return NoLoss()
    if cond.loss_model == "bernoulli":
        return Bernoulli(cond.loss, rng)
    if cond.loss_model == "ge":
        return GilbertElliott(cond.loss, cond.burst, rng)
    raise ValueError(cond.loss_model)


class Path:
    """Bidirectional path: .fwd carries sender->receiver data, .rev carries
    receiver->sender feedback. Loss applies in BOTH directions (as netem on
    both interfaces would), so lost ACKs are modelled too."""

    def __init__(self, cond: Condition, seed: int = 0, loss_on_reverse: bool = True,
                 allow_reorder: bool = False):
        self.cond = cond
        one_way = cond.rtt_ms / 2000.0
        rate = cond.bw_mbps * 1e6 if cond.bw_mbps else None
        # string seeds are hashed deterministically by random.Random
        f_loss, r_loss = random.Random(f"{seed}-fwd-loss"), random.Random(f"{seed}-rev-loss")
        self.fwd = Link(one_way, _loss_for(cond, f_loss), random.Random(f"{seed}-fwd-j"),
                        cond.jitter_ms / 1000.0, rate, cond.queue_bytes, allow_reorder)
        rev_loss = _loss_for(cond, r_loss) if loss_on_reverse else NoLoss()
        self.rev = Link(one_way, rev_loss, random.Random(f"{seed}-rev-j"),
                        cond.jitter_ms / 1000.0, rate, cond.queue_bytes, allow_reorder)
