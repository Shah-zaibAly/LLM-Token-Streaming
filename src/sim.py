"""Virtual-time simulator for token streaming protocols.

One run replays a trace through a protocol over a simulated Path (netmodel.py)
and returns a SessionLog (metrics.py) plus counters. No real clock is used, so
runs are fast and exactly repeatable for a given seed.

Protocols
---------
run_udp(..., policy)   UDP token protocol (our packet format). The policy decides
                       which unacknowledged tokens ride along with the newest token:
    EloquentPolicy(10)   newest token + as many unacked tokens as fit, earliest
                         first, at most 10 tokens per packet (Li et al. 2024)
    FixedPolicy(k)       newest token + unacked tokens among the last k only
    (Phase 3 will add the adaptive policy here.)
run_tcp(...)           TCP-with-SACK model, one SSE event per token.

Receiver (both): records the first arrival time of every token; the time a
token can be shown is the running maximum (tokens are shown in order), see
metrics.in_order_times.

Honest simplifications (state these in the report)
--------------------------------------------------
* TCP is a MODEL, not the Linux kernel: SACK-based loss detection (a hole is
  lost once 3 segments above it are SACKed), RFC 6298 RTO with a 200 ms floor
  and exponential backoff, no delayed ACKs, no congestion-window limit (token
  streams are a few kbit/s so the window never binds), no TLP/RACK. Final
  numbers for TCP CUBIC/BBR come from real Linux runs.
* UDP protocols have a retransmission timer (needed for tail losses, since
  redundancy only piggybacks on NEW tokens): an unacked token not yet re-sent
  after rto is sent again.
* ACKs travel over the reverse path and can be lost.
"""
from __future__ import annotations

import bisect
import heapq
import math
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence

import metrics as M
from netmodel import Condition, Path, UDP_IP_OVERHEAD
from tokentrace import Trace

# ---- wire sizes (bytes) ------------------------------------------------------
UDP_HDR = 14             # type, session, seq, send time, token count
UDP_TOKEN_OVERHEAD = 3   # per token entry: 2-byte index + 1-byte length
UDP_ACK_PAYLOAD = 20     # cumulative ack, SACK bitmap, echoed timestamp, extras
TCP_HDR = 52             # IPv4 20 + TCP 20 + timestamp option 12
SSE_FRAMING = 8          # "data: " + "\n\n" around each token
TCP_ACK = 52 + 8         # pure ACK with a SACK block

HORIZON_AFTER_LAST_GEN = 60.0   # give up on undelivered tokens after this long


@dataclass
class RunResult:
    log: M.SessionLog
    ideal_t: List[float]
    extra: Dict[str, float] = field(default_factory=dict)

    def metrics(self) -> Dict[str, float]:
        m = M.compute_metrics(self.log, self.ideal_t)
        n = max(1, len(self.log.gen_t))
        m["redundancy"] = self.extra.get("token_entries", n) / n - 1.0
        m["wire_bytes_per_token"] = self.log.bytes_sent / n
        m["packets_per_token"] = self.extra.get("packets", n) / n
        return m


class _Sim:
    def __init__(self):
        self.q, self.n, self.now = [], 0, 0.0

    def at(self, t: float, fn, *args):
        heapq.heappush(self.q, (t, self.n, fn, args))
        self.n += 1

    def run(self, t_max: float):
        while self.q:
            t, _, fn, args = heapq.heappop(self.q)
            if t > t_max:
                break
            self.now = t
            fn(t, *args)


class _Rtt:
    """RFC 6298 smoothed RTT / variance."""
    def __init__(self, first: Optional[float] = None):
        self.srtt = first
        self.var = first / 2 if first else None

    def sample(self, r: float):
        if self.srtt is None:
            self.srtt, self.var = r, r / 2
        else:
            self.var = 0.75 * self.var + 0.25 * abs(self.srtt - r)
            self.srtt = 0.875 * self.srtt + 0.125 * r

    def rto(self, floor: float, default: float = 0.2) -> float:
        if self.srtt is None:
            return default
        return max(floor, self.srtt + max(0.001, 4 * self.var))


# =============================================================== UDP policies
class Policy:
    name = "policy"

    def select(self, unacked: List[int], newest: int, ctx: dict) -> List[int]:
        """Return the token indices to put in the next packet (must include
        `newest`). `unacked` is sorted and includes `newest`."""
        raise NotImplementedError


class EloquentPolicy(Policy):
    """Newest token + as many unacked tokens as fit, earliest first (cap = max_tokens)."""
    def __init__(self, max_tokens: int = 10):
        self.max_tokens = max_tokens
        self.name = "eloquent"

    def select(self, unacked, newest, ctx):
        others = [i for i in unacked if i != newest]
        room = self.max_tokens - 1
        return others[:room] + [newest]


class FixedPolicy(Policy):
    """Newest token + unacked tokens among the previous k indices only."""
    def __init__(self, k: int):
        self.k = k
        self.name = f"fixed{k}"

    def select(self, unacked, newest, ctx):
        return [i for i in unacked if i != newest and i >= newest - self.k] + [newest]


# ================================================================== UDP run
def run_udp(trace: Trace, cond: Condition, seed: int, policy: Policy,
            speed: float = 1.0, rto_floor: float = 0.05) -> RunResult:
    sim, path = _Sim(), Path(cond, seed)
    gen = trace.gen_times(speed)
    n = len(gen)
    tlen = [t.nbytes for t in trace.tokens]

    # sender state
    cum = 0                       # every index < cum is acknowledged
    sacked = set()                # acknowledged indices >= cum
    last_tx: Dict[int, float] = {}
    rtt, backoff, newest = _Rtt(), 1, -1
    seqno, check_gen = 0, 0
    stats = dict(packets=0, token_entries=0, wire_bytes=0, retx_packets=0,
                 lost_fwd=0)
    # receiver state
    first_arrival: List[Optional[float]] = [None] * n
    rcum = 0

    def unacked_upto(i: int) -> List[int]:
        return [j for j in range(cum, i + 1) if j not in sacked]

    def send_packet(t: float, idxs: List[int], is_retx: bool):
        nonlocal seqno
        size = UDP_IP_OVERHEAD + UDP_HDR + sum(UDP_TOKEN_OVERHEAD + tlen[i] for i in idxs)
        stats["packets"] += 1
        stats["token_entries"] += len(idxs)
        stats["wire_bytes"] += size
        stats["retx_packets"] += 1 if is_retx else 0
        for i in idxs:
            last_tx[i] = t
        arr = path.fwd.send(t, size)
        if arr is None:
            stats["lost_fwd"] += 1
        else:
            sim.at(arr, recv_data, tuple(idxs), t)
        seqno += 1

    def schedule_check(t: float):
        nonlocal check_gen
        if newest < 0:
            return
        ul = unacked_upto(newest)
        if not ul:
            return
        deadline = min(last_tx[i] for i in ul) + rtt.rto(rto_floor) * backoff
        check_gen += 1
        sim.at(max(deadline, t), on_check, check_gen)

    def on_gen(t: float, i: int):
        nonlocal newest
        newest = i
        idxs = policy.select(unacked_upto(i), i, {"rtt": rtt, "now": t})
        if i not in idxs:
            idxs = idxs + [i]
        send_packet(t, sorted(set(idxs)), False)
        schedule_check(t)

    def on_check(t: float, g: int):
        nonlocal backoff
        if g != check_gen:
            return
        rto = rtt.rto(rto_floor) * backoff
        overdue = [i for i in unacked_upto(newest) if last_tx[i] + rto <= t + 1e-12]
        if overdue:
            send_packet(t, overdue[:10], True)
            backoff = min(backoff * 2, 8)
        schedule_check(t)

    def recv_data(t: float, idxs: Sequence[int], tx_time: float):
        nonlocal rcum
        for i in idxs:
            if first_arrival[i] is None:
                first_arrival[i] = t
        while rcum < n and first_arrival[rcum] is not None:
            rcum += 1
        sack = frozenset(j for j in range(rcum, min(n, rcum + 64)) if first_arrival[j] is not None)
        arr = path.rev.send(t, UDP_IP_OVERHEAD + UDP_ACK_PAYLOAD)
        if arr is not None:
            sim.at(arr, on_ack, rcum, sack, tx_time)

    def on_ack(t: float, rc: int, sack: frozenset, tx_time: float):
        nonlocal cum, sacked, backoff
        rtt.sample(t - tx_time)
        progress = rc > cum or bool(sack - sacked)
        cum = max(cum, rc)
        sacked = {x for x in (sacked | sack) if x >= cum}
        if progress:
            backoff = 1
            schedule_check(t)

    for i, g in enumerate(gen):
        sim.at(g, on_gen, i)
    sim.run(gen[-1] + HORIZON_AFTER_LAST_GEN)

    return _finish(trace, cond, gen, first_arrival, stats, path)


# ================================================================== TCP run
def run_tcp(trace: Trace, cond: Condition, seed: int, speed: float = 1.0,
            rto_floor: float = 0.2, dupthresh: int = 3) -> RunResult:
    sim, path = _Sim(), Path(cond, seed)
    gen = trace.gen_times(speed)
    n = len(gen)
    tlen = [t.nbytes for t in trace.tokens]

    # the connection is already established: its handshake gave one RTT sample
    rtt = _Rtt(cond.rtt_ms / 1000.0)
    snd_una, highest, backoff, rto_gen = 0, -1, 1, 0
    sacked: set = set()
    last_tx: Dict[int, float] = {}
    retx_time: Dict[int, float] = {}
    stats = dict(packets=0, token_entries=0, wire_bytes=0, retx_packets=0, lost_fwd=0)
    first_arrival: List[Optional[float]] = [None] * n
    rcum, max_recv = 0, -1

    def tx(t: float, i: int, is_retx: bool):
        size = TCP_HDR + SSE_FRAMING + tlen[i]
        stats["packets"] += 1
        stats["token_entries"] += 1
        stats["wire_bytes"] += size
        stats["retx_packets"] += 1 if is_retx else 0
        last_tx[i] = t
        if is_retx:
            retx_time[i] = t
        arr = path.fwd.send(t, size)
        if arr is None:
            stats["lost_fwd"] += 1
        else:
            sim.at(arr, recv_seg, i, t, is_retx)

    def arm(t: float):
        nonlocal rto_gen
        if snd_una > highest:
            return
        rto_gen += 1
        deadline = last_tx[snd_una] + rtt.rto(rto_floor) * backoff
        sim.at(max(deadline, t), on_rto, rto_gen)

    def on_gen(t: float, i: int):
        nonlocal highest
        highest = i
        was_idle = snd_una == i      # nothing else outstanding
        tx(t, i, False)
        if was_idle:
            arm(t)

    def on_rto(t: float, g: int):
        nonlocal backoff
        if g != rto_gen or snd_una > highest:
            return
        deadline = last_tx[snd_una] + rtt.rto(rto_floor) * backoff
        if deadline > t + 1e-12:
            arm(t)
            return
        # timeout: everything outstanding and not SACKed is presumed lost
        for h in range(snd_una, highest + 1):
            if h not in sacked:
                tx(t, h, True)
        backoff = min(backoff * 2, 64)
        arm(t)

    def recv_seg(t: float, i: int, tx_time: float, is_retx: bool):
        nonlocal rcum, max_recv
        if first_arrival[i] is None:
            first_arrival[i] = t
        max_recv = max(max_recv, i)
        while rcum < n and first_arrival[rcum] is not None:
            rcum += 1
        sack = frozenset(j for j in range(rcum, max_recv + 1) if first_arrival[j] is not None)
        arr = path.rev.send(t, TCP_ACK)
        if arr is not None:
            sim.at(arr, on_ack, rcum, sack, tx_time, is_retx)

    def on_ack(t: float, rc: int, sack: frozenset, tx_time: float, was_retx: bool):
        nonlocal snd_una, sacked, backoff
        if not was_retx:                       # Karn's algorithm
            rtt.sample(t - tx_time)
        advanced = rc > snd_una
        snd_una = max(snd_una, rc)
        sacked = {x for x in sack if x >= snd_una}
        if advanced:
            backoff = 1
        # SACK-based loss detection: hole h is lost once >= dupthresh segments above it are SACKed
        if sacked:
            above = sorted(sacked)
            for h in range(snd_una, above[-1]):
                if h in sacked:
                    continue
                n_above = len(above) - bisect.bisect_right(above, h)
                if n_above >= dupthresh and (h not in retx_time or t - retx_time[h] >= rtt.rto(rto_floor)):
                    tx(t, h, True)
        arm(t)

    for i, g in enumerate(gen):
        sim.at(g, on_gen, i)
    sim.run(gen[-1] + HORIZON_AFTER_LAST_GEN)
    return _finish(trace, cond, gen, first_arrival, stats, path)


# ================================================================== common
def _finish(trace, cond, gen, first_arrival, stats, path) -> RunResult:
    display = M.in_order_times(first_arrival)
    log = M.SessionLog(request_t=0.0, gen_t=list(gen), display_t=display,
                       bytes_sent=int(stats["wire_bytes"]), unique_bytes=trace.payload_bytes())
    ideal = M.ideal_from_trace(gen, cond.rtt_ms / 2000.0)
    extra = dict(stats)
    extra["loss_fwd_measured"] = path.fwd.loss_rate_measured
    return RunResult(log, ideal, extra)


# ------------------------------------------------------------------ registry
def make_protocol(name: str) -> Callable[..., RunResult]:
    """Return f(trace, cond, seed, speed=1.0) -> RunResult for a protocol name."""
    if name == "tcp":
        return lambda tr, c, s, speed=1.0: run_tcp(tr, c, s, speed)
    if name == "eloquent":
        pol = EloquentPolicy(10)
    elif name.startswith("fixed"):
        pol = FixedPolicy(int(name[5:]))
    else:
        raise KeyError(name)
    return lambda tr, c, s, speed=1.0: run_udp(tr, c, s, pol, speed)
