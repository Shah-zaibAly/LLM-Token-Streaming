import os, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import tokentrace as T


class TestTrace(unittest.TestCase):
    def test_synth_rate_close_to_target(self):
        for rate in (15.0, 35.0):
            tr = T.synth_trace(800, rate, seed=1, pause_prob=0.0)
            self.assertAlmostEqual(tr.mean_rate_tps(), rate, delta=0.12 * rate)

    def test_roundtrip(self):
        tr = T.synth_trace(50, 20.0, seed=3, model="m", length_class="short")
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.json")
            T.save_trace(tr, p)
            back = T.load_trace(p)
        self.assertEqual(len(back), 50)
        self.assertEqual([t.text for t in back.tokens], [t.text for t in tr.tokens])
        for a, b in zip(tr.tokens, back.tokens):
            self.assertAlmostEqual(a.t_ms, b.t_ms, places=2)
        self.assertEqual(back.length_class, "short")

    def test_speed_factor(self):
        tr = T.synth_trace(100, 20.0, seed=1)
        self.assertAlmostEqual(tr.gen_times(2.0)[-1], tr.gen_times(1.0)[-1] / 2)

    def test_times_nondecreasing_and_indices(self):
        tr = T.synth_trace(300, 25.0, seed=9)
        ts = tr.gen_times()
        self.assertEqual(ts, sorted(ts))
        self.assertEqual([t.i for t in tr.tokens], list(range(300)))

    def test_synthetic_files_load(self):
        d = os.path.join(os.path.dirname(__file__), "..", "traces_synthetic")
        if os.path.isdir(d):
            trs = T.load_dir(d)
            self.assertEqual(len(trs), 18)
            self.assertEqual({len(t) for t in trs}, {60, 300, 800})


if __name__ == "__main__":
    unittest.main()
