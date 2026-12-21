import json
import math
import os
import random
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import controller as C
import metrics as M
import netmodel as N
import packet as P
import receiver as R
import sender as SND
import sim as S
import tokentrace as T


def make_trace(n=300, rate=30.0, seed=1):
    return T.synth_trace(n, rate, seed=seed)


class TestPacketCodec(unittest.TestCase):
    def test_data_packet_roundtrip_contiguous_and_noncontiguous(self):
        toks = [(10, b"hello"), (12, " café".encode("utf-8")), (17, b"!")]
        pkt = P.DataPacket(session_id=42, seq=123456, send_ts_ms=987654, tokens=toks)
        raw = P.encode_packet(pkt)
        dec = P.decode_packet(raw)
        self.assertEqual(dec, pkt)
        # 16-byte header + 3 * (3-byte entry header) + payload bytes
        expected_len = P.DATA_HDR_SIZE + sum(P.TOKEN_ENTRY_OVERHEAD + len(b) for _, b in toks)
        self.assertEqual(len(raw), expected_len)

    def test_feedback_packet_roundtrip(self):
        fb = P.FeedbackPacket(
            session_id=7,
            cum_ack=100,
            highest_seen=112,
            pkts_received=60,
            pkts_expected=64,
            buffer_ms=250,
            echo_ts_ms=55555,
            highest_seq=200,
            token_sack_mask=0b101011,
            seq_recv_mask=(1 << 64) - 5,
        )
        raw = P.encode_packet(fb)
        self.assertEqual(len(raw), P.FEEDBACK_SIZE)
        self.assertEqual(P.decode_packet(raw), fb)

    def test_done_packet_roundtrip(self):
        done = P.DonePacket(session_id=3, total_tokens=300)
        raw = P.encode_packet(done)
        self.assertEqual(len(raw), P.DONE_SIZE)
        self.assertEqual(P.decode_packet(raw), done)

    def test_invalid_inputs_raise(self):
        with self.assertRaises(ValueError):
            P.decode_packet(b"")
        with self.assertRaises(ValueError):
            P.decode_packet(b"\x99\x00\x01")
        with self.assertRaises(ValueError):
            P.encode_packet(P.DataPacket(1, 0, 0, [(0, b"x" * 256)]))
        with self.assertRaises(ValueError):
            P.encode_packet(P.DataPacket(1, 0, 0, [(0, b"a"), (70000, b"b")]))
        with self.assertRaises(ValueError):
            P.decode_packet(P.encode_packet(P.DonePacket(1, 10)) + b"\x00")


class TestNetworkEstimator(unittest.TestCase):
    def test_convergence_gilbert_elliott(self):
        rng = random.Random(123)
        ge = N.GilbertElliott(p=0.05, burst=4.0, rng=rng)
        est = C.NetworkEstimator()
        p_samples = []
        b_samples = []
        for i in range(10000):
            est.observe_packet(ge.lost())
            if i >= 1000:
                p_samples.append(est.p_est)
                b_samples.append(est.b_est)
        self.assertAlmostEqual(est.p_total, 0.05, delta=0.015)
        self.assertAlmostEqual(est.b_mean, 4.0, delta=0.8)
        self.assertAlmostEqual(sum(p_samples) / len(p_samples), 0.05, delta=0.015)
        self.assertAlmostEqual(sum(b_samples) / len(b_samples), 4.0, delta=1.0)

    def test_convergence_bernoulli(self):
        rng = random.Random(456)
        bern = N.Bernoulli(p=0.03, rng=rng)
        est = C.NetworkEstimator()
        for _ in range(10000):
            est.observe_packet(bern.lost())
        self.assertAlmostEqual(est.p_total, 0.03, delta=0.01)
        self.assertAlmostEqual(est.b_mean, 1.03, delta=0.15)

    def test_noloss_stays_zero(self):
        est = C.NetworkEstimator()
        est.observe_seq_outcomes([False] * 500)
        self.assertEqual(est.p_est, 0.0)
        self.assertEqual(est.p_total, 0.0)

    def test_dropped_feedback_does_not_bias_forward_estimate(self):
        est = C.NetworkEstimator()
        # Simulate seq 0..9 where seq 3,4,5 were lost, and feedback for seq 1..8 was dropped!
        # Only feedback for seq 0 and seq 9 arrive.
        fb0 = P.FeedbackPacket(1, 1, 0, 1, 1, 0, 0, 0, 0, 0b1)
        est.on_feedback(0.05, fb0, tx_time=0.0)
        # seq 9 mask: bits for 9(0)=1, 8(1)=1, 7(2)=1, 6(3)=1, 5(4)=0, 4(5)=0, 3(6)=0, 2(7)=1, 1(8)=1
        mask9 = (1 << 0) | (1 << 1) | (1 << 2) | (1 << 3) | (1 << 7) | (1 << 8)
        fb9 = P.FeedbackPacket(1, 3, 9, 7, 10, 100, 90, 9, 0, mask9)
        est.on_feedback(0.14, fb9, tx_time=0.09)
        self.assertEqual(est._total_obs, 10)
        self.assertEqual(est._total_lost, 3)
        self.assertAlmostEqual(est.b_mean, 3.0)
        self.assertAlmostEqual(est.buffer_ms, 100.0)

    def test_periodic_feedback_does_not_poison_rtt(self):
        cfg = C.ControllerConfig(feedback_interval_ms=30.0)
        snd = SND.Sender(1, C.AdaptiveController(cfg), cfg)
        rx = R.Receiver(1, cfg=cfg, paced=False)
        emitted = snd.on_token(0.0, 0, b"hi")
        _, pkt, _ = emitted[0]
        fbs = rx.on_data(0.025, pkt)
        snd.on_feedback(0.050, fbs[0])
        self.assertAlmostEqual(snd.estimator.srtt_s, 0.050, delta=1e-6)
        # Periodic heartbeat 1.0 s later must NOT inflate SRTT
        _, tick_fbs = rx.on_tick(1.0)
        self.assertTrue(tick_fbs)
        self.assertEqual(tick_fbs[0].echo_ts_ms, P.NO_ECHO)
        snd.on_feedback(1.025, tick_fbs[0])
        self.assertAlmostEqual(snd.estimator.srtt_s, 0.050, delta=1e-6)


class TestAdaptiveControllerRules(unittest.TestCase):
    def setUp(self):
        self.cfg = C.ControllerConfig(
            loss_floor=0.005,
            burst_mult=1.5,
            buf_low_ms=150.0,
            buf_high_ms=400.0,
            k_max=9,
            max_tokens_per_pkt=10,
        )

    def test_config_json_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "cfg.json")
            self.cfg.to_json(path)
            loaded = C.ControllerConfig.from_json(path)
            self.assertEqual(loaded, self.cfg)

    def test_rule2_loss_floor_and_burst_formula(self):
        ctrl = C.AdaptiveController(self.cfg, buffer_aware=True)
        est = C.NetworkEstimator(self.cfg)
        est.buffer_ms = 250.0  # neutral band: no scaling

        est.p_est = 0.004  # below 0.5% floor
        est.b_est = 4.0
        self.assertEqual(ctrl.choose_k(est, list(range(10)), 10), 0)

        est.p_est = 0.05
        est.b_est = 2.0  # k_loss = 1 + ceil(1.5 * 2) = 4
        self.assertEqual(ctrl.choose_k(est, list(range(10)), 10), 4)

    def test_rule3_buffer_scaling_and_ablation_flag(self):
        full = C.AdaptiveController(self.cfg, buffer_aware=True)
        no_buf = C.AdaptiveController(self.cfg, buffer_aware=False)
        est = C.NetworkEstimator(self.cfg)
        est.p_est = 0.05
        est.b_est = 2.0  # k_loss = 4

        est.buffer_ms = 500.0  # > 400 ms -> halve
        self.assertEqual(full.choose_k(est, list(range(10)), 10), 2)
        self.assertEqual(no_buf.choose_k(est, list(range(10)), 10), 4)

        est.buffer_ms = 100.0  # < 150 ms -> double
        self.assertEqual(full.choose_k(est, list(range(10)), 10), 8)
        self.assertEqual(no_buf.choose_k(est, list(range(10)), 10), 4)

    def test_rule4_never_repeats_acked_and_rule5_cap(self):
        ctrl = C.AdaptiveController(self.cfg, buffer_aware=True)
        est = C.NetworkEstimator(self.cfg)
        est.p_est = 0.2
        est.b_est = 8.0
        est.buffer_ms = 0.0
        # Cap at 9 older tokens (10 total incl newest)
        unacked = [5, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16]
        picked, k = ctrl.select_tokens(est, unacked, 17)
        self.assertEqual(k, 9)
        self.assertEqual(len(picked), 10)
        self.assertIn(17, picked)
        # Acked indices 0..4 and 6 must not appear
        for i in picked:
            if i != 17:
                self.assertIn(i, unacked)


class TestPacerAndTokenBucket(unittest.TestCase):
    def test_raw_mode_matches_in_order_times(self):
        rx = R.Receiver(1, paced=False)
        rx.on_data(0.10, P.DataPacket(1, 0, 100, [(0, b"a")]))
        rx.on_data(0.20, P.DataPacket(1, 2, 200, [(2, b"c")]))  # hole at 1
        self.assertEqual(rx.get_display_times(3), [0.10, math.inf, math.inf])
        rx.on_data(0.30, P.DataPacket(1, 1, 300, [(1, b"b")]))  # fills hole
        self.assertEqual(rx.get_display_times(3), [0.10, 0.30, 0.30])

    def test_paced_mode_steady_release_and_underrun(self):
        cfg = C.ControllerConfig(prebuf_min_ms=50.0, prebuf_max_ms=200.0)
        rx = R.Receiver(1, cfg=cfg, paced=True, display_rate_tps=10.0)  # 100 ms/tok
        # Tokens 0 and 1 arrive at t=0.0
        rx.on_data(0.0, P.DataPacket(1, 0, 0, [(0, b"a"), (1, b"b")]))
        rx.on_tick(0.05)   # token 0 released
        rx.on_tick(0.15)   # token 1 released
        rx.on_tick(0.25)   # token 2 due, missing -> underrun starts at 0.25
        rx.on_data(0.45, P.DataPacket(1, 1, 450, [(2, b"c")]))  # recovers at 0.45 (200 ms underrun)
        dt = rx.get_display_times(3)
        self.assertAlmostEqual(dt[0], 0.05, delta=1e-6)
        self.assertAlmostEqual(dt[1], 0.15, delta=1e-6)
        self.assertAlmostEqual(dt[2], 0.45, delta=1e-6)
        self.assertEqual(rx.underrun_count, 1)
        self.assertAlmostEqual(rx.underrun_time_s, 0.20, delta=1e-6)

    def test_clean_network_full_ttft_close_to_eloquent(self):
        tr = make_trace(200, rate=30.0, seed=0)
        cond = N.condition_by_id(1)  # clean, RTT 50 ms
        cfg = C.ControllerConfig(prebuf_min_ms=30.0)
        e = S.run_udp_v2(tr, cond, 0, "eloquent", cfg=cfg).metrics()
        f = S.run_udp_v2(tr, cond, 0, "full", cfg=cfg).metrics()
        self.assertLessEqual(f["ttft_s"] - e["ttft_s"], 0.060)

    def test_token_bucket_drops_redundancy_first_and_delivers_all(self):
        tr = make_trace(150, rate=50.0, seed=2)
        cond = N.condition_by_id(6)
        # Tight rate limit (~25 kbps) with eloquent forces bucket to shed redundancy
        cfg = C.ControllerConfig(rate_limit_bps=25_000, bucket_burst_bytes=200)
        res = S.run_udp_v2(tr, cond, 2, "eloquent", cfg=cfg)
        m = res.metrics()
        self.assertEqual(m["delivered_fraction"], 1.0)
        self.assertGreater(m["redundancy_dropped_by_bucket"], 0)
        # Average sending rate stays near/below configured limit (plus initial burst + tail)
        dur = max(1e-3, tr.duration_s())
        avg_bps = res.log.bytes_sent * 8.0 / (dur + 5.0)
        self.assertLess(avg_bps, 40_000)

        # Also verify direct shedding on Sender with AdaptiveController
        est_cfg = C.ControllerConfig(rate_limit_bps=12_000, bucket_burst_bytes=80)
        snd = SND.Sender(1, C.AdaptiveController(est_cfg, buffer_aware=True), est_cfg)
        snd.estimator.p_est = 0.1
        snd.estimator.b_est = 4.0
        snd.estimator.buffer_ms = 50.0
        for i in range(6):
            snd.on_token(i * 0.01, i, b"token")
        self.assertGreater(snd.stats["redundancy_dropped_by_bucket"], 0)


class TestPhase3EndToEnd(unittest.TestCase):
    def test_all_ablation_modes_and_dup_deliver_everything_cond7(self):
        tr = make_trace(250, rate=30.0, seed=3)
        cond = N.condition_by_id(7)  # GE 5% burst 8
        for mode in ("eloquent", "adaptive_only", "pacing_only", "full", "dup"):
            res = S.run_udp_v2(tr, cond, 3, mode)
            m = res.metrics()
            self.assertEqual(m["delivered_fraction"], 1.0, mode)
            self.assertEqual(len(res.traces["k_log"]), len(tr), mode)

    def test_deterministic_v2(self):
        tr = make_trace(200, rate=30.0, seed=4)
        cond = N.condition_by_id(6)
        a = S.run_udp_v2(tr, cond, 4, "full")
        b = S.run_udp_v2(tr, cond, 4, "full")
        self.assertEqual(a.log.display_t, b.log.display_t)
        self.assertEqual(a.log.bytes_sent, b.log.bytes_sent)

    def test_clean_network_adaptive_much_cheaper_than_eloquent(self):
        tr = make_trace(300, rate=30.0, seed=1)
        cond = N.condition_by_id(1)
        elo = S.run_udp_v2(tr, cond, 1, "eloquent").metrics()
        ao = S.run_udp_v2(tr, cond, 1, "adaptive_only").metrics()
        full = S.run_udp_v2(tr, cond, 1, "full").metrics()
        self.assertLess(ao["redundancy"], 0.2 * elo["redundancy"])
        self.assertLess(full["redundancy"], 0.2 * elo["redundancy"])
        self.assertEqual(full["stall_ratio"], 0.0)


class TestFairnessAndSpec(unittest.TestCase):
    def test_shared_pacer_applied_to_all_protocols(self):
        from pacer import pace_timeline
        tr = make_trace(120, rate=40.0, seed=5)
        cond = N.condition_by_id(1)  # clean, RTT 50 ms
        cfg = C.ControllerConfig(prebuf_ms=50.0, display_rate_ratio=0.8)
        raw_tcp = S.run_tcp(tr, cond, 5, paced=False, cfg=cfg).metrics()
        paced_tcp = S.run_tcp(tr, cond, 5, paced=True, cfg=cfg).metrics()
        paced_elo = S.run_udp_v2(tr, cond, 5, "eloquent", cfg=cfg, paced=True).metrics()
        paced_full = S.run_udp_v2(tr, cond, 5, "full", cfg=cfg, paced=True).metrics()
        # All three paced protocols get the identical +50 ms startup pre-buffer shift
        self.assertAlmostEqual(paced_tcp["ttft_s"] - raw_tcp["ttft_s"], 0.050, delta=0.005)
        self.assertAlmostEqual(paced_tcp["ttft_s"], paced_elo["ttft_s"], delta=0.005)
        self.assertAlmostEqual(paced_tcp["ttft_s"], paced_full["ttft_s"], delta=0.005)
        self.assertGreater(paced_full["peak_buffer_ms"], 0.0)

        # Direct batch pacer check: jitter absorbed, underrun recorded accurately
        pr = pace_timeline([0.0, 0.01, 0.02, 0.35], display_rate_tps=10.0, prebuf_ms=50.0)
        self.assertAlmostEqual(pr.display_t[0], 0.05, delta=1e-6)
        self.assertAlmostEqual(pr.display_t[1], 0.15, delta=1e-6)
        self.assertAlmostEqual(pr.display_t[2], 0.25, delta=1e-6)
        self.assertAlmostEqual(pr.display_t[3], 0.35, delta=1e-6)
        self.assertEqual(pr.underrun_count, 0)

    def test_stall_definition_ttlt_and_ci_overlap(self):
        self.assertIn("200 ms", M.STALL_DEFINITION)
        self.assertIn("10 ms", M.STALL_DEFINITION)
        log = M.SessionLog(request_t=0.0, gen_t=[0.1, 0.2, 0.3], display_t=[0.15, 0.25, 0.85])
        m = M.compute_metrics(log, M.ideal_from_trace(log.gen_t, 0.05))
        self.assertAlmostEqual(m["ttft_s"], 0.15, delta=1e-6)
        self.assertAlmostEqual(m["ttlt_s"], 0.85, delta=1e-6)
        self.assertEqual(m["stall_count"], 1)
        self.assertTrue(M.ci95_overlap(1.0, 0.5, 1.4, 0.2))
        self.assertFalse(M.ci95_overlap(0.0, 0.2, 1.0, 0.2))

    def test_k_max_handling_10_vs_6(self):
        est = C.NetworkEstimator()
        est.p_est = 0.2
        est.b_est = 8.0
        est.buffer_ms = 50.0
        unacked = list(range(15))
        c10 = C.AdaptiveController(C.ControllerConfig(k_max=10, max_tokens_per_pkt=10))
        picked10, k10 = c10.select_tokens(est, unacked, 15)
        self.assertEqual(k10, 9)           # 9 older + 1 newest = 10 total (matches Eloquent)
        self.assertEqual(len(picked10), 10)
        c6 = C.AdaptiveController(C.ControllerConfig(k_max=6, max_tokens_per_pkt=10))
        picked6, k6 = c6.select_tokens(est, unacked, 15)
        self.assertEqual(k6, 6)            # 6 older + 1 newest = 7 total
        self.assertEqual(len(picked6), 7)

    def test_default_config_matches_spec_and_bucket_on(self):
        cfg = C.ControllerConfig()
        self.assertAlmostEqual(cfg.loss_floor, 0.005)
        self.assertAlmostEqual(cfg.burst_mult, 1.5)
        self.assertAlmostEqual(cfg.buf_low_ms, 150.0)
        self.assertAlmostEqual(cfg.buf_high_ms, 400.0)
        self.assertEqual(cfg.k_max, 10)
        self.assertIsNotNone(cfg.rate_limit_bps)
        self.assertGreater(cfg.rate_limit_bps, 0)

    def test_seed_sets_are_strictly_disjoint(self):
        self.assertTrue(set(C.TUNING_SEEDS).isdisjoint(set(C.EVAL_SEEDS)))
        self.assertEqual(set(C.TUNING_SEEDS), set(S.TUNING_SEEDS))
        self.assertEqual(set(C.EVAL_SEEDS), set(S.EVAL_SEEDS))


if __name__ == "__main__":
    unittest.main()
