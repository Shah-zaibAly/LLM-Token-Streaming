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
    AdaptivePolicy    loss/burst-adaptive copies (our proposal)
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
from controller import (
    AdaptiveController,
    ControllerConfig,
    DupController,
    EVAL_SEEDS,
    EloquentController,
    FixedController,
    TUNING_SEEDS,
)
from netmodel import Condition, Path, UDP_IP_OVERHEAD
from pacer import pace_timeline
from packet import DonePacket, decode_packet, encode_packet
from receiver import Receiver
from sender import Sender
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
    traces: Dict[str, list] = field(default_factory=dict)

    def metrics(self) -> Dict[str, float]:
        m = M.compute_metrics(self.log, self.ideal_t)
        n = max(1, len(self.log.gen_t))
        m["redundancy"] = self.extra.get("token_entries", n) / n - 1.0
        m["wire_bytes_per_token"] = self.log.bytes_sent / n
        m["packets_per_token"] = self.extra.get("packets", n) / n
        for key in (
            "underrun_count",
            "underrun_time_s",
            "underrun_ratio",
            "qoe_paced",
            "redundancy_dropped_by_bucket",
            "prebuf_chosen_ms",
            "peak_buffer_ms",
            "mean_k",
        ):
            if key in self.extra:
                m[key] = self.extra[key]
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

    # feedback hooks (no-ops for stateless policies)
    def on_sent(self, t: float, idxs: List[int]) -> None:
        pass

    def on_ack(self, t: float, tx_time: float, rtt_sample: float) -> None:
        pass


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


class AdaptivePolicy(Policy):
    """Loss-adaptive redundancy (our proposal, stage 1: no playout buffer yet).

    Idea: Eloquent puts EVERY unacked token into EVERY packet, so on a clean or
    high-RTT link it re-sends tokens that are simply still in flight. Here a
    token is repeated only while
        (a) it has been sent fewer than c times, where c is the number of copies
            needed to push the chance that all copies are lost below `eps`, or
        (b) its ACK is overdue (older than ~1.25 x smoothed RTT + margin): it is
            probably lost, so it rides along again, as in Eloquent.
    c comes from a running estimate of loss rate p and mean burst length L:
        P(all c copies lost) ~ p * (1 - 1/L)^(c-1)   (copies in back-to-back
        packets fail together inside a burst).
    p and L are estimated from which recent packets were never acknowledged
    within ~2 RTT (round-trip loss; forward loss = 1 - sqrt(1 - p_rt)).
    """

    def __init__(self, max_tokens: int = 10, eps: float = 0.005, window: int = 64,
                 c_max: int = 10, prior_p: float = 0.02, prior_burst: float = 2.0,
                 min_samples: int = 20):
        self.max_tokens, self.eps, self.window, self.c_max = max_tokens, eps, window, c_max
        self.prior_p, self.prior_burst, self.min_samples = prior_p, prior_burst, min_samples
        self.name = "adaptive"
        self.copies: Dict[int, int] = {}
        self.pkts: List[List] = []       # [tx_time, acked] for recent packets, oldest first
        self.srtt: Optional[float] = None
        self.last_c = 1

    # ---- feedback
    def on_sent(self, t, idxs):
        for i in idxs:
            self.copies[i] = self.copies.get(i, 0) + 1
        self.pkts.append([t, False])
        if len(self.pkts) > self.window:
            self.pkts.pop(0)

    def on_ack(self, t, tx_time, rtt_sample):
        self.srtt = rtt_sample if self.srtt is None else 0.875 * self.srtt + 0.125 * rtt_sample
        for rec in self.pkts:
            if rec[0] == tx_time:
                rec[1] = True
                break

    # ---- estimates
    def estimate(self, now: float):
        """Return (p_forward, mean_burst) from packets old enough to be judged."""
        wait = 2.0 * (self.srtt or 0.2) + 0.05
        resolved = [r for r in self.pkts if now - r[0] > wait or r[1]]
        if len(resolved) < self.min_samples:
            return self.prior_p, self.prior_burst
        lost_flags = [not r[1] for r in resolved]
        p_rt = sum(lost_flags) / len(lost_flags)
        p = 1.0 - math.sqrt(max(0.0, 1.0 - p_rt))
        runs, cur = [], 0
        for f in lost_flags:
            if f:
                cur += 1
            elif cur:
                runs.append(cur); cur = 0
        if cur:
            runs.append(cur)
        burst = sum(runs) / len(runs) if runs else 1.0
        return p, max(1.0, burst)

    def copies_needed(self, p: float, burst: float) -> int:
        if p <= 1e-4:
            return 1
        pc = min(0.95, max(p, 1.0 - 1.0 / burst))     # P(next copy also lost | this one lost)
        if p <= self.eps:
            return 1
        c = 1 + math.ceil(math.log(self.eps / p) / math.log(pc))
        return max(1, min(self.c_max, c))

    # ---- decision
    def select(self, unacked, newest, ctx):
        now = ctx["now"]
        last_tx = ctx["last_tx"]
        p, burst = self.estimate(now)
        c = self.copies_needed(p, burst)
        self.last_c = c
        overdue_age = 1.25 * (self.srtt or 0.2) + 0.03
        pick = []
        for i in unacked:
            if i == newest:
                continue
            if self.copies.get(i, 0) < c or now - last_tx.get(i, now) > overdue_age:
                pick.append(i)
        return pick[: self.max_tokens - 1] + [newest]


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
        policy.on_sent(t, list(idxs))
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
        idxs = policy.select(unacked_upto(i), i, {"rtt": rtt, "now": t, "last_tx": last_tx})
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
        policy.on_ack(t, tx_time, t - tx_time)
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
def run_tcp(
    trace: Trace,
    cond: Condition,
    seed: int,
    speed: float = 1.0,
    rto_floor: float = 0.2,
    dupthresh: int = 3,
    paced: bool = False,
    cfg: Optional[ControllerConfig] = None,
) -> RunResult:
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
    return _finish(trace, cond, gen, first_arrival, stats, path, paced=paced, cfg=cfg, speed=speed)


# ================================================================== common
def _finish(
    trace,
    cond,
    gen,
    first_arrival,
    stats,
    path,
    paced: bool = False,
    cfg: Optional[ControllerConfig] = None,
    speed: float = 1.0,
) -> RunResult:
    cfg = cfg or ControllerConfig()
    in_order = M.in_order_times(first_arrival)
    lag = cond.rtt_ms / 2000.0
    ideal = M.ideal_from_trace(gen, lag)
    extra = dict(stats)
    extra["loss_fwd_measured"] = path.fwd.loss_rate_measured
    extra["mean_k"] = 0.0
    traces: Dict[str, list] = {}

    if paced:
        trace_rate = trace.mean_rate_tps() * speed
        display_rate = max(1.0, cfg.display_rate_ratio * trace_rate) if trace_rate > 0 else 20.0
        pr = pace_timeline(in_order, display_rate, cfg.prebuf_ms)
        display = pr.display_t
        log = M.SessionLog(
            request_t=0.0,
            gen_t=list(gen),
            display_t=display,
            bytes_sent=int(stats["wire_bytes"]),
            unique_bytes=trace.payload_bytes(),
        )
        pm = M.compute_paced_metrics(
            log,
            display_rate,
            lag,
            underrun_count=pr.underrun_count,
            underrun_time_s=pr.underrun_time_s,
        )
        extra.update(pm)
        extra["prebuf_chosen_ms"] = float(cfg.prebuf_ms)
        extra["peak_buffer_ms"] = float(pr.peak_buffer_ms)
        traces["buffer_trace"] = pr.buffer_trace
    else:
        display = in_order
        log = M.SessionLog(
            request_t=0.0,
            gen_t=list(gen),
            display_t=display,
            bytes_sent=int(stats["wire_bytes"]),
            unique_bytes=trace.payload_bytes(),
        )
        extra["underrun_count"] = 0.0
        extra["underrun_time_s"] = 0.0
        extra["underrun_ratio"] = 0.0
        extra["prebuf_chosen_ms"] = 0.0
        extra["peak_buffer_ms"] = 0.0
        trace_rate = trace.mean_rate_tps() * speed
        display_rate = max(1.0, cfg.display_rate_ratio * trace_rate) if trace_rate > 0 else 20.0
        extra["qoe_paced"] = M.qoe(display, M.ideal_from_speed(0.0, gen[0] + lag, display_rate, len(gen)))
    return RunResult(log, ideal, extra, traces)


# =============================================================== UDP v2 run
V2_MODES = {
    "eloquent",
    "fixed2",
    "fixed4",
    "fixed8",
    "dup",
    "adaptive_only",
    "pacing_only",
    "full",
}


def _make_v2_controller_and_pacing(mode: str, cfg: ControllerConfig, paced_override: Optional[bool] = None):
    if mode == "eloquent":
        ctrl, default_paced = EloquentController(cfg.max_tokens_per_pkt), False
    elif mode == "dup":
        ctrl, default_paced = DupController(), False
    elif mode.startswith("fixed"):
        ctrl, default_paced = FixedController(int(mode[5:]), cfg.max_tokens_per_pkt), False
    elif mode == "adaptive_only":
        ctrl, default_paced = AdaptiveController(cfg, buffer_aware=False), False
    elif mode == "pacing_only":
        ctrl, default_paced = FixedController(cfg.fixed_k, cfg.max_tokens_per_pkt), True
    elif mode == "full":
        paced_eff = True if paced_override is None else bool(paced_override)
        # In raw mode there is no playout buffer, so buffer scaling is off
        ctrl, default_paced = AdaptiveController(cfg, buffer_aware=paced_eff), paced_eff
    else:
        raise KeyError(f"unknown v2 mode: {mode}")
    return ctrl, (default_paced if paced_override is None else bool(paced_override))


def run_udp_v2(
    trace: Trace,
    cond: Condition,
    seed: int,
    mode: str,
    cfg: Optional[ControllerConfig] = None,
    speed: float = 1.0,
    rto_floor: float = 0.05,
    paced: Optional[bool] = None,
) -> RunResult:
    """Run the shared Sender + Receiver + binary packet codec over netmodel.Path.

    When `paced` is explicitly True or False, overrides the mode's default
    display mode so EVERY protocol can be evaluated fairly in both raw and paced modes.
    """
    cfg = cfg or ControllerConfig()
    controller, is_paced = _make_v2_controller_and_pacing(mode, cfg, paced_override=paced)
    sim, path = _Sim(), Path(cond, seed)
    gen = trace.gen_times(speed)
    n = len(gen)
    payloads = [tok.text.encode("utf-8") for tok in trace.tokens]

    trace_rate = trace.mean_rate_tps() * speed
    display_rate = max(1.0, cfg.display_rate_ratio * trace_rate) if trace_rate > 0 else 20.0
    session_id = seed & 0xFFFF

    sender = Sender(session_id, controller, cfg, rto_floor=rto_floor)
    receiver = Receiver(
        session_id,
        cfg,
        paced=is_paced,
        display_rate_tps=display_rate if is_paced else None,
        rtt_hint_ms=cond.rtt_ms,
    )

    lost_fwd = 0
    lost_events: List[tuple] = []  # (send_time, seq, was_lost)
    rto_gen = 0
    rx_tick_gen = 0
    done_scheduled = False

    def send_data_pkt(send_t: float, pkt, wire_size: int) -> None:
        nonlocal lost_fwd
        raw = encode_packet(pkt)
        arr = path.fwd.send(send_t, wire_size)
        if arr is None:
            lost_fwd += 1
            lost_events.append((send_t, pkt.seq, True))
        else:
            lost_events.append((send_t, pkt.seq, False))
            sim.at(arr, on_recv_raw_fwd, raw)

    def send_feedback_pkts(t: float, fbs) -> None:
        for fb in fbs:
            raw = encode_packet(fb)
            size = UDP_IP_OVERHEAD + len(raw)
            arr = path.rev.send(t, size)
            if arr is not None:
                sim.at(arr, on_recv_raw_rev, raw)

    def schedule_sender_rto() -> None:
        nonlocal rto_gen
        dl = sender.next_timeout()
        if dl is None:
            return
        rto_gen += 1
        sim.at(dl, on_sender_timeout, rto_gen)

    def schedule_rx_tick() -> None:
        nonlocal rx_tick_gen
        nt = receiver.next_event_time()
        if nt is None:
            return
        rx_tick_gen += 1
        sim.at(nt, on_rx_tick, rx_tick_gen)

    def dispatch_emitted(now: float, emitted) -> None:
        for send_t, pkt, wire_size in emitted:
            if send_t > now + 1e-12:
                sim.at(send_t, lambda _t, st=send_t, p=pkt, ws=wire_size: send_data_pkt(st, p, ws))
            else:
                send_data_pkt(now, pkt, wire_size)

    def on_gen(t: float, i: int) -> None:
        nonlocal done_scheduled
        emitted = sender.on_token(t, i, payloads[i])
        dispatch_emitted(t, emitted)
        schedule_sender_rto()
        if i == n - 1 and not done_scheduled:
            done_scheduled = True
            # Send DONE on the next beat after the last DATA packet departs
            last_send_t = max(st for st, _, _ in emitted) if emitted else t
            raw_done = encode_packet(DonePacket(session_id=session_id, total_tokens=n))
            arr = path.fwd.send(last_send_t + 1e-6, UDP_IP_OVERHEAD + len(raw_done))
            if arr is not None:
                sim.at(arr, on_recv_raw_fwd, raw_done)

    def on_recv_raw_fwd(t: float, raw: bytes) -> None:
        pkt = decode_packet(raw)
        if isinstance(pkt, DonePacket):
            fbs = receiver.on_done(t, pkt)
        else:
            fbs = receiver.on_data(t, pkt)
        send_feedback_pkts(t, fbs)
        schedule_rx_tick()

    def on_recv_raw_rev(t: float, raw: bytes) -> None:
        fb = decode_packet(raw)
        sender.on_feedback(t, fb)
        schedule_sender_rto()

    def on_sender_timeout(t: float, g: int) -> None:
        if g != rto_gen:
            return
        emitted = sender.on_timeout(t)
        dispatch_emitted(t, emitted)
        schedule_sender_rto()

    def on_rx_tick(t: float, g: int) -> None:
        if g != rx_tick_gen:
            return
        _shown, fbs = receiver.on_tick(t)
        send_feedback_pkts(t, fbs)
        schedule_rx_tick()

    for i, g in enumerate(gen):
        sim.at(g, on_gen, i)
    sim.run(gen[-1] + HORIZON_AFTER_LAST_GEN)

    display = receiver.get_display_times(n)
    log = M.SessionLog(
        request_t=0.0,
        gen_t=list(gen),
        display_t=display,
        bytes_sent=int(sender.stats["wire_bytes"]),
        unique_bytes=trace.payload_bytes(),
    )
    lag = cond.rtt_ms / 2000.0
    ideal = M.ideal_from_trace(gen, lag)
    mean_k = sum(e.chosen_k for e in sender.k_log) / len(sender.k_log) if sender.k_log else 0.0
    extra: Dict[str, float] = {
        "packets": sender.stats["packets"],
        "token_entries": sender.stats["token_entries"],
        "wire_bytes": sender.stats["wire_bytes"],
        "retx_packets": sender.stats["retx_packets"],
        "lost_fwd": lost_fwd,
        "loss_fwd_measured": path.fwd.loss_rate_measured,
        "redundancy_dropped_by_bucket": sender.stats["redundancy_dropped_by_bucket"],
        "feedbacks_sent": receiver.feedbacks_sent,
        "prebuf_chosen_ms": receiver.prebuf_chosen_ms if is_paced else 0.0,
        "peak_buffer_ms": receiver.peak_buffer_ms if is_paced else 0.0,
        "mean_k": mean_k,
    }
    if is_paced:
        pm = M.compute_paced_metrics(
            log,
            display_rate,
            lag,
            underrun_count=receiver.underrun_count,
            underrun_time_s=receiver.underrun_time_s,
        )
        extra.update(pm)
    else:
        extra["underrun_count"] = 0.0
        extra["underrun_time_s"] = 0.0
        extra["underrun_ratio"] = 0.0
        extra["qoe_paced"] = M.qoe(display, M.ideal_from_speed(0.0, gen[0] + lag, display_rate, n))

    traces = {
        "k_log": sender.k_log,
        "buffer_trace": receiver.buffer_trace,
        "lost_events": lost_events,
    }
    return RunResult(log, ideal, extra, traces)


# ------------------------------------------------------------------ registry
def make_protocol(name: str, cfg: Optional[ControllerConfig] = None) -> Callable[..., RunResult]:
    """Return f(trace, cond, seed, speed=1.0) -> RunResult for a protocol name."""
    if name == "tcp":
        return lambda tr, c, s, speed=1.0: run_tcp(tr, c, s, speed)
    if name in ("adaptive_only", "pacing_only", "full", "dup"):
        return lambda tr, c, s, speed=1.0: run_udp_v2(tr, c, s, name, cfg=cfg, speed=speed)
    if name.startswith("v2_"):
        sub = name[3:]
        return lambda tr, c, s, speed=1.0: run_udp_v2(tr, c, s, sub, cfg=cfg, speed=speed)
    if name == "eloquent":
        mk = lambda: EloquentPolicy(10)
    elif name == "adaptive":
        mk = lambda: AdaptivePolicy()
    elif name.startswith("fixed"):
        mk = lambda: FixedPolicy(int(name[5:]))
    else:
        raise KeyError(name)
    return lambda tr, c, s, speed=1.0: run_udp(tr, c, s, mk(), speed)
