import math, os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import metrics as M


def steady(n=100, rate=25.0, t0=0.3):
    return [t0 + i / rate for i in range(n)]


class TestMetrics(unittest.TestCase):
    def test_perfect_run_has_zero_stall_and_qoe_one(self):
        gen = steady()
        disp = [g + 0.025 for g in gen]                 # constant 25 ms network delay
        log = M.SessionLog(0.0, gen, disp, bytes_sent=1000, unique_bytes=1000)
        m = M.compute_metrics(log, M.ideal_from_trace(gen, 0.025))
        self.assertEqual(m["stall_ratio"], 0.0)
        self.assertEqual(m["stall_count"], 0)
        self.assertAlmostEqual(m["qoe"], 1.0, places=9)
        self.assertAlmostEqual(m["overhead"], 0.0)
        self.assertAlmostEqual(m["ttft_s"], 0.3 + 0.025)
        self.assertEqual(m["late_share"], 0.0)

    def test_one_500ms_freeze(self):
        gen = steady()
        disp = [g + 0.025 + (0.5 if i >= 50 else 0.0) for i, g in enumerate(gen)]
        log = M.SessionLog(0.0, gen, disp, 1000, 1000)
        m = M.compute_metrics(log, M.ideal_from_trace(gen, 0.025))
        # gap at token 50 is 0.04 + 0.5 = 0.54 s; stalled = 0.54 - 0.2 = 0.34 s
        self.assertEqual(m["stall_count"], 1)
        self.assertAlmostEqual(m["max_stall_s"], 0.34, places=9)
        span = disp[-1] - disp[0]
        self.assertAlmostEqual(m["stall_ratio"], 0.34 / span, places=9)
        self.assertLess(m["qoe"], 1.0)
        self.assertGreater(m["late_share"], 0.4)       # the 50 delayed tokens are late

    def test_llm_own_pause_not_blamed_on_network(self):
        gen = steady()
        for i in range(50, 100):                        # LLM itself pauses 400 ms before token 50
            gen[i] += 0.4
        disp = [g + 0.025 for g in gen]
        log = M.SessionLog(0.0, gen, disp, 1000, 1000)
        m = M.compute_metrics(log, M.ideal_from_trace(gen, 0.025))
        self.assertEqual(m["stall_ratio"], 0.0)         # not the network's fault
        self.assertGreater(m["stall_ratio_raw"], 0.0)   # but a raw viewer would still see it

    def test_overhead(self):
        gen = steady(10)
        log = M.SessionLog(0.0, gen, gen[:], bytes_sent=3000, unique_bytes=1000)
        self.assertAlmostEqual(M.compute_metrics(log, gen)["overhead"], 2.0)

    def test_in_order_times(self):
        # token 1 arrives early but must wait for token 0
        self.assertEqual(M.in_order_times([1.0, 0.5, 2.0]), [1.0, 1.0, 2.0])
        out = M.in_order_times([1.0, None, 3.0])
        self.assertEqual(out[0], 1.0)
        self.assertTrue(math.isinf(out[1]) and math.isinf(out[2]))

    def test_qoe_hand_computed(self):
        # ideal 0,1,2 ; actual 0,1,5 -> S_delay=3 ; S_whole=(5-0)+(5-1)+(5-2)=12 ; QoE=0.75
        self.assertAlmostEqual(M.qoe([0.0, 1.0, 5.0], [0.0, 1.0, 2.0]), 0.75)

    def test_undelivered_tokens(self):
        gen = steady(10)
        disp = gen[:5] + [math.inf] * 5
        m = M.compute_metrics(M.SessionLog(0.0, gen, disp, 1, 1), gen)
        self.assertAlmostEqual(m["delivered_fraction"], 0.5)
        self.assertLessEqual(m["qoe"], 0.5)

    def test_ci_and_jain(self):
        mu, hw = M.mean_ci95([10.0] * 10)
        self.assertEqual((mu, hw), (10.0, 0.0))
        vals = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
        mu, hw = M.mean_ci95(vals)
        self.assertAlmostEqual(mu, 5.5)
        self.assertAlmostEqual(hw, 2.262 * 3.0276503540974917 / math.sqrt(10), places=3)
        self.assertAlmostEqual(M.jain_index(5, 5), 1.0)
        self.assertAlmostEqual(M.jain_index(10, 0), 0.5)


if __name__ == "__main__":
    unittest.main()
