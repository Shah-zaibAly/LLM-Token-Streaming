import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import controller as C
import realrun
import tcp_sse
import tokentrace as T


class TestRealSockets(unittest.TestCase):
    def setUp(self):
        self.tr = T.synth_trace(n_tokens=35, rate_tps=40.0, seed=7, ttft_ms=50.0, pause_prob=0.0)

    def test_tcp_real_loopback(self):
        res = tcp_sse.run_tcp_real(self.tr, port=0, cc="cubic", speed=2.0, rtt_ms=0.0, timeout_s=10.0)
        m = res.metrics()
        self.assertEqual(m["delivered_fraction"], 1.0)
        self.assertEqual(m["stall_ratio"], 0.0)
        self.assertLess(m["ttft_s"], 1.0)

    def test_udp_real_loopback_all_modes(self):
        cfg = C.ControllerConfig(loss_floor=0.01, burst_mult=1.0, buf_low_ms=100.0, buf_high_ms=300.0, k_max=6)
        for mode in ("eloquent", "fixed4", "dup", "adaptive_only", "pacing_only", "full"):
            res = realrun.run_udp_real(self.tr, mode, cfg=cfg, port=0, speed=2.0, rtt_ms=0.0, timeout_s=10.0)
            m = res.metrics()
            self.assertEqual(m["delivered_fraction"], 1.0, mode)
            self.assertEqual(m["stall_ratio"], 0.0, mode)
            self.assertEqual(len(res.traces["k_log"]), 35, mode)
            if mode == "full":
                self.assertLess(m["redundancy"], 0.25)


if __name__ == "__main__":
    unittest.main()
