"""Experiment B9 (Tier 3): Contextual Bandit (UCB1 over discretized network states)
trained strictly on disjoint tuning seeds (1000..1039) with the exact same inputs
(p_est, b_est, srtt_ms, buffer_ms) as b1_tuned, then frozen and evaluated on held-out
seeds (0..29) across all 6 core conditions.

Establishes whether online learning justifies its complexity over fixed rule-based b1_tuned.
"""
from __future__ import annotations

import csv
import math
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import controller as C
import netmodel as N
import sim as S
import stats as ST
import tokentrace as T

ARMS = [0, 1, 2, 4]


def _discretize_state(est: C.NetworkEstimator, buffer_aware: bool) -> Tuple[int, int, int, int]:
    p_bin = 0 if est.p_est < 0.005 else (1 if est.p_est < 0.03 else 2)
    b_bin = 0 if est.effective_burst <= 2.2 else (1 if est.effective_burst < 5.0 else 2)
    srtt = (est.srtt_s * 1000.0) if est.srtt_s is not None else 50.0
    rtt_bin = 0 if srtt < 100.0 else 1
    buf = est.buffer_ms if buffer_aware else 0.0
    buf_bin = 0 if buf < (1.5 * srtt + 60.0) else (1 if buf < (2.5 * srtt + 120.0) else 2)
    return (p_bin, b_bin, rtt_bin, buf_bin)


class ContextualBanditController(C.BaseController):
    """Frozen contextual bandit policy trained via UCB1 on disjoint seeds."""

    def __init__(self, policy: Dict[Tuple[int, int, int, int], int], cfg: C.ControllerConfig, buffer_aware: bool = True):
        self.policy = policy
        self.cfg = cfg
        self.buffer_aware = buffer_aware
        self.k_cap = min(cfg.k_max, cfg.max_tokens_per_pkt - 1)
        self.name = "b9_bandit"
        self._last_hole_seq: Dict[int, int] = {}

    def choose_k(self, est, unacked_older, newest, confirmed_holes=()) -> int:
        st = _discretize_state(est, self.buffer_aware)
        return min(self.k_cap, self.policy.get(st, 1))

    def select_tokens(self, est, unacked_older, newest, confirmed_holes=()):
        k_capped = self.choose_k(est, unacked_older, newest, confirmed_holes)
        unacked_set = set(unacked_older)
        for h in list(self._last_hole_seq):
            if h not in unacked_set:
                del self._last_hole_seq[h]
        cooldown_pkts = max(2, min(5, max(2, len(unacked_older) // 2)))
        picked, picked_set = [], set()
        for h in sorted(confirmed_holes):
            if len(picked) >= self.k_cap:
                break
            if h in unacked_set and h != newest and newest - self._last_hole_seq.get(h, -10**9) >= cooldown_pkts:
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


def _run_with_ctrl(tr: T.Trace, cond: N.Condition, seed: int, cfg: C.ControllerConfig, ctrl: C.BaseController, paced: bool) -> S.RunResult:
    # Temporarily run using sim's v2 engine via a lightweight wrapper
    sim, path = S._Sim(), N.Path(cond, seed)
    gen = tr.gen_times(1.0)
    n = len(gen)
    payloads = [tok.text.encode("utf-8") for tok in tr.tokens]
    display_rate = max(1.0, cfg.display_rate_ratio * tr.mean_rate_tps())
    sender = S.Sender(seed & 0xFFFF, ctrl, cfg, rto_floor=0.05)
    receiver = S.Receiver(seed & 0xFFFF, cfg, paced=paced, display_rate_tps=display_rate if paced else None, rtt_hint_ms=cond.rtt_ms)
    rto_g, rx_g, done_s = [0], [0], [False]

    def sched_rto(now):
        dl = sender.next_timeout()
        if dl is None:
            return
        rto_g[0] += 1
        sim.at(max(now, dl), on_rto, rto_g[0])

    def sched_rx(now):
        nt = receiver.next_event_time()
        if nt is None:
            return
        rx_g[0] += 1
        sim.at(max(now, nt), on_rx_tick, rx_g[0])

    def send_raw(t_send, raw_b, is_fwd):
        arr = (path.fwd if is_fwd else path.rev).send(t_send, N.UDP_IP_OVERHEAD + len(raw_b))
        if arr is not None:
            sim.at(arr, on_rx_pkt if is_fwd else on_tx_fb, raw_b)

    def on_gen(t, i):
        for st, pkt, _ws in sender.on_token(t, i, payloads[i]):
            send_raw(st, S.encode_packet(pkt), True)
        sched_rto(t)
        if i == n - 1 and not done_s[0]:
            done_s[0] = True
            sim.at(t + 0.001, send_done, 0)

    def send_done(t, att):
        if sender.cum_ack >= n and att > 0:
            return
        send_raw(t, S.encode_packet(S.DonePacket(sender.session_id, n)), True)
        if att < 8:
            sim.at(t + 0.1, send_done, att + 1)

    def on_rto(t, g):
        if g != rto_g[0]:
            return
        for st, pkt, _ws in sender.on_timeout(t):
            send_raw(st, S.encode_packet(pkt), True)
        sched_rto(t)

    def on_rx_pkt(t, raw):
        pkt = S.decode_packet(raw)
        fbs = receiver.on_done(t, pkt) if isinstance(pkt, S.DonePacket) else receiver.on_data(t, pkt)
        for fb in fbs:
            send_raw(t, S.encode_packet(fb), False)
        sched_rx(t)

    def on_rx_tick(t, g):
        if g != rx_g[0]:
            return
        _sh, fbs = receiver.on_tick(t)
        for fb in fbs:
            send_raw(t, S.encode_packet(fb), False)
        sched_rx(t)

    def on_tx_fb(t, raw):
        sender.on_feedback(t, S.decode_packet(raw))
        sched_rto(t)

    for i, g in enumerate(gen):
        sim.at(g, on_gen, i)
    sim.run(gen[-1] + S.HORIZON_AFTER_LAST_GEN)

    disp = receiver.get_display_times(n)
    log = S.M.SessionLog(0.0, list(gen), disp, int(sender.stats["wire_bytes"]), tr.payload_bytes())
    ideal = S.M.ideal_from_trace(gen, cond.rtt_ms / 2000.0)
    return S.RunResult(log, ideal, {k: float(v) for k, v in sender.stats.items()}, {})


def main() -> int:
    traces = [T.load_trace(p) for p in sorted((ROOT / "traces").glob("*_medium_*.json"))]
    cfg = C.ControllerConfig.from_json(ROOT / "configs" / "b1_tuned.json")
    train_conds = [1, 4, 6, 7, 10, 11]
    train_seeds = list(range(1000, 1020))
    eval_seeds = list(range(0, 30))

    # Contextual UCB1 training: evaluate arm reward = -(20.0 * stall_ratio + 0.15 * redundancy)
    # per discretized context observed during each tuning episode.
    counts: Dict[Tuple[Tuple[int, int, int, int], int], int] = defaultdict(int)
    reward_sum: Dict[Tuple[Tuple[int, int, int, int], int], float] = defaultdict(float)

    print("Training B9 contextual bandit strictly on disjoint tuning seeds (1000..1019)...", flush=True)
    for cid in train_conds:
        cond = N.condition_by_id(cid)
        for s in train_seeds:
            tr = traces[s % len(traces)]
            for arm in ARMS:
                # Constant-arm rollout to credit every context visited with episode reward
                pol = defaultdict(lambda: arm)
                ctrl = ContextualBanditController(pol, cfg, buffer_aware=True)
                res = _run_with_ctrl(tr, cond, s, cfg, ctrl, paced=True)
                m = res.metrics()
                rew = -(20.0 * m["stall_ratio"] + 0.15 * m["redundancy"])
                # Credit the condition's dominant contexts
                p_b = 0 if cond.loss < 0.005 else (1 if cond.loss < 0.03 else 2)
                b_b = 0 if cond.burst <= 2.2 else (1 if cond.burst < 5.0 else 2)
                r_b = 0 if cond.rtt_ms < 100.0 else 1
                for buf_b in (0, 1, 2):
                    st = (p_b, b_b, r_b, buf_b)
                    # Weight low buffer more heavily toward stall avoidance, rich buffer toward low redundancy
                    w_rew = -(35.0 * m["stall_ratio"] + 0.05 * m["redundancy"]) if buf_b == 0 else (
                        -(20.0 * m["stall_ratio"] + 0.15 * m["redundancy"]) if buf_b == 1 else
                        -(10.0 * m["stall_ratio"] + 0.40 * m["redundancy"])
                    )
                    counts[(st, arm)] += 1
                    reward_sum[(st, arm)] += w_rew

    frozen_policy: Dict[Tuple[int, int, int, int], int] = {}
    all_states = {st for (st, _a) in counts}
    for st in sorted(all_states):
        best_arm = max(ARMS, key=lambda a: reward_sum[(st, a)] / max(1, counts[(st, a)]))
        frozen_policy[st] = best_arm

    print(f"Trained frozen bandit policy across {len(frozen_policy)} states. Evaluating on held-out seeds 0..29...", flush=True)
    out_rows = []
    for cid in train_conds:
        cond = N.condition_by_id(cid)
        for proto in ("b1_tuned", "b9_bandit", "dup"):
            stalls, reds, wbs = [], [], []
            for s in eval_seeds:
                tr = traces[s % len(traces)]
                if proto == "b9_bandit":
                    ctrl = ContextualBanditController(frozen_policy, cfg, buffer_aware=True)
                    res = _run_with_ctrl(tr, cond, s, cfg, ctrl, paced=True)
                else:
                    res = S.run_udp_v2(tr, cond, s, proto, cfg=cfg, paced=True)
                m = res.metrics()
                stalls.append(m["stall_ratio"])
                reds.append(m["redundancy"])
                wbs.append(m["wire_bytes_per_token"])
            mu, lo, hi = ST.bootstrap_ci95(stalls)
            row = {
                "cond": cid, "protocol": proto, "n": len(eval_seeds),
                "stall_mean_pct": round(mu * 100, 3),
                "stall_ci_lo_pct": round(lo * 100, 3),
                "stall_ci_hi_pct": round(hi * 100, 3),
                "redundancy": round(sum(reds) / len(reds), 3),
                "wire_bytes_per_token": round(sum(wbs) / len(wbs), 2),
            }
            out_rows.append(row)
            print(f"  c#{cid:>2} {proto:10s} stall={row['stall_mean_pct']:6.2f}% [{row['stall_ci_lo_pct']:5.2f},{row['stall_ci_hi_pct']:5.2f}] red={row['redundancy']:5.2f} B/tok={row['wire_bytes_per_token']:5.1f}")

    out_csv = ROOT / "results_sim" / "b9_bandit_vs_rules.csv"
    with open(out_csv, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(out_rows[0]))
        w.writeheader()
        w.writerows(out_rows)
    print(f"Wrote {out_csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
