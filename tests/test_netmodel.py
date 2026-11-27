import math, os, random, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import netmodel as N

N_PKTS = 100_000


def loss_stats(model, n=N_PKTS):
    """Return (loss rate, mean burst length) from n packets."""
    flags = [model.lost() for _ in range(n)]
    rate = sum(flags) / n
    bursts, run = [], 0
    for f in flags:
        if f:
            run += 1
        elif run:
            bursts.append(run); run = 0
    if run:
        bursts.append(run)
    return rate, (sum(bursts) / len(bursts) if bursts else 0.0)


class TestLoss(unittest.TestCase):
    def test_bernoulli_rate(self):
        for p in (0.01, 0.03, 0.05):
            rate, _ = loss_stats(N.Bernoulli(p, random.Random(1)))
            tol = 4 * math.sqrt(p * (1 - p) / N_PKTS)
            self.assertAlmostEqual(rate, p, delta=tol, msg=f"p={p}")

    def test_bernoulli_burst_is_geometric(self):
        p = 0.05
        _, burst = loss_stats(N.Bernoulli(p, random.Random(2)))
        self.assertAlmostEqual(burst, 1 / (1 - p), delta=0.05)   # mean run of independent losses

    def test_ge_rate_and_burst(self):
        for L in (2, 4, 8):
            rates, bursts = [], []
            for seed in range(5):                    # average 5 seeds to tame correlation noise
                r, b = loss_stats(N.GilbertElliott(0.05, L, random.Random(seed)))
                rates.append(r); bursts.append(b)
            self.assertAlmostEqual(sum(rates) / 5, 0.05, delta=0.004, msg=f"L={L}")
            self.assertAlmostEqual(sum(bursts) / 5, L, delta=0.08 * L, msg=f"L={L}")

    def test_ge_transition_formulas(self):
        g = N.GilbertElliott(0.05, 4, random.Random(0))
        self.assertAlmostEqual(g.p_bg, 0.25)
        self.assertAlmostEqual(g.p_gb, 0.05 * 0.25 / 0.95)
        # stationary P(BAD) = p_gb / (p_gb + p_bg) must equal the loss rate
        self.assertAlmostEqual(g.p_gb / (g.p_gb + g.p_bg), 0.05)

    def test_ge_burstier_than_bernoulli(self):
        _, b_ge = loss_stats(N.GilbertElliott(0.05, 8, random.Random(3)))
        _, b_be = loss_stats(N.Bernoulli(0.05, random.Random(3)))
        self.assertGreater(b_ge, 4 * b_be)

    def test_bad_arguments(self):
        with self.assertRaises(ValueError): N.GilbertElliott(0.0, 4, random.Random())
        with self.assertRaises(ValueError): N.GilbertElliott(0.05, 0.5, random.Random())
        with self.assertRaises(ValueError): N.Bernoulli(1.0, random.Random())


class TestLink(unittest.TestCase):
    def test_pure_delay(self):
        c = N.Condition(0, "t", "none", 0, 0, rtt_ms=100, bw_mbps=None, jitter_ms=0)
        p = N.Path(c, seed=1)
        self.assertAlmostEqual(p.fwd.send(1.0, 100), 1.05)     # one-way = RTT/2
        self.assertAlmostEqual(p.rev.send(1.05, 100), 1.10)    # RTT = 100 ms

    def test_zero_everything_reproduces_send_times(self):
        c = N.Condition(0, "t", "none", 0, 0, rtt_ms=0, bw_mbps=None, jitter_ms=0)
        p = N.Path(c, seed=1)
        times = [0.3 + i * 0.04 for i in range(200)]
        self.assertEqual([p.fwd.send(t, 60) for t in times], times)

    def test_jitter_bounded_and_ordered(self):
        c = N.Condition(0, "t", "none", 0, 0, rtt_ms=100, bw_mbps=None, jitter_ms=10)
        p = N.Path(c, seed=5)
        arr = [p.fwd.send(i * 0.001, 60) for i in range(2000)]
        for i, a in enumerate(arr):
            self.assertGreaterEqual(a, i * 0.001 + 0.040 - 1e-9)
        self.assertEqual(arr, sorted(arr))                      # no reordering by default

    def test_rate_limit_and_queue_drop(self):
        # 1 Mbps link, 1000-byte packets offered at 2 Mbps for 2 s, 16 KB queue
        c = N.Condition(0, "t", "none", 0, 0, rtt_ms=0, bw_mbps=1, jitter_ms=0, queue_bytes=16 * 1024)
        p = N.Path(c, seed=1)
        n, gap = 500, 0.004                                     # 1000 B per 4 ms = 2 Mbps
        arr = [p.fwd.send(i * gap, 1000) for i in range(n)]
        got = [a for a in arr if a is not None]
        self.assertGreater(p.fwd.dropped_queue, 0)
        thr = len(got) * 1000 * 8 / (got[-1] - 0.0)             # delivered bits / time
        self.assertAlmostEqual(thr, 1e6, delta=0.08e6)          # about 1 Mbps
        self.assertEqual(p.fwd.dropped_loss, 0)

    def test_small_packets_do_not_hit_queue(self):
        c = N.Condition(0, "t", "none", 0, 0, rtt_ms=50, bw_mbps=1, jitter_ms=0)
        p = N.Path(c, seed=1)
        for i in range(1000):                                   # 100-byte packets, 25 per second
            self.assertIsNotNone(p.fwd.send(i * 0.04, 100 + N.UDP_IP_OVERHEAD))
        self.assertEqual(p.fwd.dropped_queue, 0)

    def test_determinism(self):
        c = N.condition_by_id(6)
        a = [N.Path(c, 7).fwd.send(i * 0.04, 100) for i in range(500)]
        b = [N.Path(c, 7).fwd.send(i * 0.04, 100) for i in range(500)]
        d = [N.Path(c, 8).fwd.send(i * 0.04, 100) for i in range(500)]
        self.assertEqual(a, b)
        self.assertNotEqual(a, d)

    def test_forward_and_reverse_independent(self):
        p = N.Path(N.condition_by_id(6), 1)
        f = [p.fwd.send(i * 0.04, 100) is None for i in range(2000)]
        r = [p.rev.send(i * 0.04, 100) is None for i in range(2000)]
        self.assertNotEqual(f, r)

    def test_all_conditions_build_and_run(self):
        self.assertEqual(len(N.CONDITIONS), 11)
        for c in N.CONDITIONS:
            p = N.Path(c, 1)
            for i in range(100):
                p.fwd.send(i * 0.04, 128)
            self.assertTrue(c.label())


if __name__ == "__main__":
    unittest.main()
