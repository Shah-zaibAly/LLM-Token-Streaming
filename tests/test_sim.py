import os, statistics, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import netmodel as N, sim as S, tokentrace as T

PROTOS = ["tcp", "eloquent", "fixed2", "fixed4", "fixed8"]


def trace(n=300, rate=30.0, seed=1):
    return T.synth_trace(n, rate, seed=seed)


class TestSim(unittest.TestCase):
    def test_clean_network_all_protocols_follow_the_trace(self):
        c = N.Condition(0, "clean", "none", 0, 0, rtt_ms=50, bw_mbps=10, jitter_ms=0)
        tr = trace()
        for name in PROTOS:
            r = S.make_protocol(name)(tr, c, 1)
            m = r.metrics()
            self.assertEqual(m["delivered_fraction"], 1.0, name)
            self.assertEqual(m["stall_ratio"], 0.0, name)
            self.assertGreater(m["qoe"], 0.999, name)
            # token i is shown one-way delay (25 ms) after it was generated
            for g, d in zip(r.log.gen_t, r.log.display_t):
                self.assertAlmostEqual(d - g, 0.025, delta=1e-3, msg=name)  # + tiny serialization time

    def test_everything_is_eventually_delivered_under_heavy_loss(self):
        c = N.condition_by_id(7)           # GE 5% burst 8
        tr = trace(300)
        for name in PROTOS:
            for seed in range(3):
                m = S.make_protocol(name)(tr, c, seed).metrics()
                self.assertEqual(m["delivered_fraction"], 1.0, f"{name} seed {seed}")

    def test_tcp_stalls_more_than_eloquent_under_bursty_loss(self):
        tr = trace(300)
        for cid, factor in ((4, 5.0), (6, 1.3)):     # random loss: huge gap; bursty loss: smaller gap
            c = N.condition_by_id(cid)
            tcp = [S.make_protocol("tcp")(tr, c, s).metrics()["stall_ratio"] for s in range(10)]
            elo = [S.make_protocol("eloquent")(tr, c, s).metrics()["stall_ratio"] for s in range(10)]
            self.assertGreater(statistics.mean(tcp), factor * statistics.mean(elo), f"cond {cid}")

    def test_deterministic(self):
        c = N.condition_by_id(6)
        tr = trace()
        a = S.make_protocol("eloquent")(tr, c, 4).log.display_t
        b = S.make_protocol("eloquent")(tr, c, 4).log.display_t
        d = S.make_protocol("eloquent")(tr, c, 5).log.display_t
        self.assertEqual(a, b)
        self.assertNotEqual(a, d)

    def test_eloquent_packet_cap(self):
        c = N.condition_by_id(7)
        r = S.make_protocol("eloquent")(trace(), c, 1)
        self.assertLessEqual(r.extra["token_entries"] / r.extra["packets"], 10.0)

    def test_fixed_k_redundancy_ordering_in_clean_network(self):
        c = N.Condition(0, "clean", "none", 0, 0, rtt_ms=100, bw_mbps=10, jitter_ms=0)
        tr = trace()
        red = {n: S.make_protocol(n)(tr, c, 1).metrics()["redundancy"] for n in ("fixed2", "fixed4", "fixed8")}
        self.assertLess(red["fixed2"], red["fixed4"] + 1e-9)
        self.assertLessEqual(red["fixed4"], red["fixed8"] + 1e-9)

    def test_tcp_overhead_is_only_retransmissions(self):
        c = N.Condition(0, "clean", "none", 0, 0, rtt_ms=50, bw_mbps=10, jitter_ms=0)
        r = S.make_protocol("tcp")(trace(), c, 1)
        self.assertEqual(r.extra["retx_packets"], 0)
        self.assertAlmostEqual(r.metrics()["redundancy"], 0.0)
        self.assertEqual(r.extra["tcp_rto_events"], 0)
        self.assertGreaterEqual(r.extra["tcp_cwnd_min"], 10.0)

    def test_tcp_cubic_cwnd_collapse_and_rto_under_bursty_loss(self):
        c = N.condition_by_id(7)  # GE 5% burst 8
        tr = trace(300, rate=80.0, seed=1)
        r = S.run_tcp(tr, c, seed=2)
        self.assertEqual(r.metrics()["delivered_fraction"], 1.0)
        self.assertGreater(r.extra["tcp_rto_events"], 0)
        self.assertEqual(r.extra["tcp_cwnd_min"], 1.0)
        self.assertGreater(r.metrics()["stall_ratio"], 0.0)


# ---- adaptive policy (stage 1)
class TestAdaptive(unittest.TestCase):
    def _run(self, name, cid, seed=0):
        tr = trace()
        return S.make_protocol(name)(tr, N.condition_by_id(cid), seed).metrics()

    def test_clean_network_uses_little_redundancy(self):
        a, e = self._run("adaptive", 1), self._run("eloquent", 1)
        self.assertLess(a["redundancy"], 0.3 * e["redundancy"])
        self.assertLess(a["stall_ratio"], 0.01)

    def test_bernoulli_still_protects(self):
        a = self._run("adaptive", 4)
        t = self._run("tcp", 4)
        self.assertLess(a["stall_ratio"], t["stall_ratio"])

    def test_cheaper_than_eloquent_at_high_rtt(self):
        a, e = self._run("adaptive", 10), self._run("eloquent", 10)
        self.assertLess(a["redundancy"], e["redundancy"])

    def test_copies_needed_grows_with_loss(self):
        p = S.AdaptivePolicy()
        self.assertEqual(p.copies_needed(0.0, 1.0), 1)
        self.assertGreater(p.copies_needed(0.05, 4.0), p.copies_needed(0.05, 1.0))
        self.assertGreaterEqual(p.copies_needed(0.05, 1.0), p.copies_needed(0.01, 1.0))


if __name__ == "__main__":
    unittest.main()
