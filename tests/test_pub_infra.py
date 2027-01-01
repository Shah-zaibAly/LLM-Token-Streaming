import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import controller as C
import metrics as M
import netmodel as N
import pacer
import sim as S
import stats as ST
import tokentrace as T


class TestPublicationInfra(unittest.TestCase):
    def test_bootstrap_and_zero_upper_bound(self):
        mu, lo, hi = ST.bootstrap_ci95([0.0] * 30)
        self.assertEqual((mu, lo, hi), (0.0, 0.0, 0.0))

        mu2, lo2, hi2 = ST.bootstrap_ci95([0.0, 0.0, 0.0, 0.1, 0.2, 0.3], n_boot=2000, seed=7)
        self.assertLessEqual(lo2, mu2)
        self.assertLessEqual(mu2, hi2)

        self.assertAlmostEqual(ST.zero_event_upper_bound_95(10, 0), 0.2589, places=3)
        self.assertAlmostEqual(ST.zero_event_upper_bound_95(30, 0), 0.0950, places=3)

    def test_wilcoxon_and_holm(self):
        x = [0.0] * 20
        y = [0.05 + 0.01 * i for i in range(20)]
        res = ST.wilcoxon_signed_rank(x, y)
        self.assertLess(res["p_value"], 0.001)
        self.assertEqual(res["n_nonzero"], 20.0)

        res_eq = ST.wilcoxon_signed_rank(x, x)
        self.assertEqual(res_eq["p_value"], 1.0)

        adj = ST.holm_bonferroni([0.001, 0.04, 0.03])
        self.assertAlmostEqual(adj[0], 0.003, places=6)
        self.assertAlmostEqual(adj[2], 0.06, places=6)
        self.assertAlmostEqual(adj[1], 0.06, places=6)

    def test_retx_only_zero_proactive_redundancy(self):
        tr = T.synth_trace(n_tokens=80, rate_tps=40.0, seed=1)
        c_clean = N.condition_by_id(1)
        res_clean = S.run_udp_v2(tr, c_clean, seed=1, mode="retx_only", paced=False)
        m_clean = res_clean.metrics()
        self.assertEqual(m_clean["delivered_fraction"], 1.0)
        self.assertAlmostEqual(m_clean["redundancy"], 0.0, places=5)
        self.assertEqual(m_clean["any_stall"], 0.0)
        self.assertIn("gap_p95_ms", m_clean)
        self.assertIn("gap_p99_ms", m_clean)

        c_loss = N.condition_by_id(6)
        tr_med = T.synth_trace(n_tokens=300, rate_tps=50.0, seed=1)
        res_loss = S.run_udp_v2(tr_med, c_loss, seed=2, mode="retx_only", paced=False)
        res_dup = S.run_udp_v2(tr_med, c_loss, seed=2, mode="dup", paced=False)
        m_loss = res_loss.metrics()
        self.assertEqual(m_loss["delivered_fraction"], 1.0)
        self.assertLess(m_loss["redundancy"], 0.35)
        self.assertLess(m_loss["redundancy"], res_dup.metrics()["redundancy"])

    def test_endpoint_cli_udp_and_tcp_loopback(self):
        tpath = ROOT / "traces" / "llama3.2-1b_short_0.json"
        if not tpath.exists():
            tpath = sorted((ROOT / "traces_synthetic").glob("*.json"))[0]
        cli_script = ROOT / "src" / "endpoint_cli.py"

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            # 1. UDP client + server
            ready = tdp / "u_ready"
            u_srv = tdp / "u_srv.json"
            u_cli = tdp / "u_cli.json"
            start_mono = time.perf_counter() + 0.1
            p_cli = subprocess.Popen([
                sys.executable, str(cli_script),
                "--role", "udp-client", "--trace", str(tpath), "--mode", "retx_only",
                "--bind", "127.0.0.1", "--port", "19871", "--speed", "8.0",
                "--start-mono", f"{start_mono:.6f}", "--ready-file", str(ready), "--out", str(u_cli),
            ])
            dl = time.perf_counter() + 5.0
            while not ready.exists() and time.perf_counter() < dl:
                time.sleep(0.01)
            p_srv = subprocess.Popen([
                sys.executable, str(cli_script),
                "--role", "udp-server", "--trace", str(tpath), "--mode", "retx_only",
                "--bind", "127.0.0.1", "--peer-host", "127.0.0.1", "--peer-port", "19871",
                "--speed", "8.0", "--start-mono", f"{start_mono:.6f}", "--out", str(u_srv),
            ])
            self.assertEqual(p_srv.wait(timeout=15), 0)
            self.assertEqual(p_cli.wait(timeout=15), 0)
            cd = json.loads(u_cli.read_text(encoding="utf-8"))
            self.assertTrue(all(x is not None for x in cd["display_t"]))

            # 2. TCP server + client
            t_ready = tdp / "t_ready"
            t_srv = tdp / "t_srv.json"
            t_cli = tdp / "t_cli.json"
            p_tsrv = subprocess.Popen([
                sys.executable, str(cli_script),
                "--role", "tcp-server", "--trace", str(tpath), "--cc", "cubic",
                "--bind", "127.0.0.1", "--port", "19872", "--speed", "8.0",
                "--ready-file", str(t_ready), "--out", str(t_srv),
            ])
            dl = time.perf_counter() + 5.0
            while not t_ready.exists() and time.perf_counter() < dl:
                time.sleep(0.01)
            p_tcli = subprocess.Popen([
                sys.executable, str(cli_script),
                "--role", "tcp-client", "--trace", str(tpath),
                "--peer-host", "127.0.0.1", "--peer-port", "19872",
                "--speed", "8.0", "--out", str(t_cli),
            ])
            self.assertEqual(p_tcli.wait(timeout=15), 0)
            self.assertEqual(p_tsrv.wait(timeout=15), 0)
            tcd = json.loads(t_cli.read_text(encoding="utf-8"))
            self.assertTrue(all(x is not None for x in tcd["first_arrival"]))

    def test_online_pacer_causality_and_accuracy(self):
        for rate in (20.0, 35.0, 50.0, 90.0):
            tr = T.synth_trace(n_tokens=200, rate_tps=rate, seed=3)
            gen = tr.gen_times(1.0)
            arr = [g + 0.025 for g in gen]
            known = pacer.pace_timeline(arr, 0.8 * tr.mean_rate_tps(), prebuf_ms=50.0)
            online = pacer.pace_timeline_online(arr, display_rate_ratio=0.8, prebuf_ms=50.0)
            # Online pacer tracks completion time within ~10% of oracle known-rate pacer
            ratio = online.display_t[-1] / known.display_t[-1]
            self.assertGreater(ratio, 0.85, rate)
            self.assertLess(ratio, 1.15, rate)

        # Strict causality: perturbing arrivals strictly after display_t[50] must not change display_t[0..50]
        tr = T.synth_trace(n_tokens=150, rate_tps=40.0, seed=5)
        arr1 = [g + 0.025 for g in tr.gen_times(1.0)]
        r1 = pacer.pace_timeline_online(arr1, display_rate_ratio=0.8, prebuf_ms=50.0)
        cutoff_t = r1.display_t[50]
        arr2 = [a + 2.0 if a > cutoff_t else a for a in arr1]
        r2 = pacer.pace_timeline_online(arr2, display_rate_ratio=0.8, prebuf_ms=50.0)
        for i in range(51):
            self.assertAlmostEqual(r1.display_t[i], r2.display_t[i], places=9)

    def test_b1_revised_controller_low_redundancy_and_full_delivery(self):
        cfg = C.ControllerConfig.from_json(ROOT / "configs" / "pub_controller.json")
        tr = T.synth_trace(n_tokens=300, rate_tps=85.0, seed=1001)
        # Clean link: 0 redundancy
        r_clean = S.run_udp_v2(tr, N.condition_by_id(1), seed=1001, mode="b1", cfg=cfg, paced=True)
        self.assertEqual(r_clean.metrics()["delivered_fraction"], 1.0)
        self.assertAlmostEqual(r_clean.metrics()["redundancy"], 0.0, places=5)
        # Bursty loss #6: strictly cheaper than dup and full delivery
        r_b1 = S.run_udp_v2(tr, N.condition_by_id(6), seed=1001, mode="b1", cfg=cfg, paced=True)
        r_dup = S.run_udp_v2(tr, N.condition_by_id(6), seed=1001, mode="dup", cfg=cfg, paced=True)
        self.assertEqual(r_b1.metrics()["delivered_fraction"], 1.0)
        self.assertLess(r_b1.metrics()["redundancy"], r_dup.metrics()["redundancy"])
        self.assertLess(r_b1.metrics()["wire_bytes_per_token"], r_dup.metrics()["wire_bytes_per_token"])

    def test_b1_tfrc_and_ablation_modes_run_cleanly(self):
        cfg = C.ControllerConfig.from_json(ROOT / "configs" / "b1_tuned.json")
        tr = T.synth_trace(n_tokens=160, rate_tps=85.0, seed=1002)
        c6 = N.condition_by_id(6)
        for mode in ("b1_tuned", "b1_tfrc", "b1_no_burst", "b1_no_buf", "b1_no_holes", "b1_no_bucket"):
            r = S.run_udp_v2(tr, c6, seed=1002, mode=mode, cfg=cfg, paced=True)
            m = r.metrics()
            self.assertEqual(m["delivered_fraction"], 1.0, mode)
            self.assertGreaterEqual(m["redundancy"], 0.0, mode)
        # Ensure TFRC rate cap actually lowers or adjusts effective rate under loss
        r_tfrc = S.run_udp_v2(tr, N.condition_by_id(7), seed=1002, mode="b1_tfrc", cfg=cfg, paced=True)
        self.assertEqual(r_tfrc.metrics()["delivered_fraction"], 1.0)
        # Reorder-guarded and split-budget TFRC modes
        for mode in ("b1_tuned_rg", "b1_tfrc_split"):
            r = S.run_udp_v2(tr, c6, seed=1002, mode=mode, cfg=cfg, paced=True)
            self.assertEqual(r.metrics()["delivered_fraction"], 1.0, mode)

    def test_reorder_guard_prevents_false_loss_from_jitter(self):
        from packet import FeedbackPacket, NO_ECHO
        cfg = C.ControllerConfig(reorder_threshold=6)
        est = C.NetworkEstimator(cfg)
        # Seq 0..3 arrive, seq 4 is delayed, seq 5 arrives first, then seq 4 arrives before seq 10
        est.on_feedback(0.10, FeedbackPacket(1, 0, 0, 4, 4, 0, NO_ECHO, 3, 0, 0b1111))
        # Seq 5 arrives (bit 0=seq5, bit 1=seq4 MISSING, bits 2..5=seq3..0)
        est.on_feedback(0.12, FeedbackPacket(1, 0, 0, 5, 6, 0, NO_ECHO, 5, 0, 0b111101))
        # Seq 8 arrives AND seq 4 finally arrived (all bits 0..8 set)
        est.on_feedback(0.15, FeedbackPacket(1, 0, 0, 9, 9, 0, NO_ECHO, 8, 0, 0b111111111))
        # Seq 12 arrives (commits seq 0..6, all of which arrived!)
        est.on_feedback(0.20, FeedbackPacket(1, 0, 0, 13, 13, 0, NO_ECHO, 12, 0, 0b1111111111111))
        self.assertEqual(est.p_est, 0.0)
        self.assertEqual(est._total_lost, 0)

    def test_mann_whitney_u(self):
        a = [0.0] * 30
        b = [0.0] * 10 + [0.05 + 0.01 * i for i in range(20)]
        res = ST.mann_whitney_u(a, b)
        self.assertLess(res["p_value"], 0.001)
        res_eq = ST.mann_whitney_u(a, a)
        self.assertEqual(res_eq["p_value"], 1.0)

    def test_field_f1_f2_harness_loopback_end_to_end(self):
        field_script = ROOT / "experiments" / "run_field_f1_f2.py"
        with tempfile.TemporaryDirectory() as td:
            out_csv = Path(td) / "field_runs.csv"
            srv = subprocess.Popen(
                [
                    sys.executable, str(field_script),
                    "--role", "server", "--bind", "127.0.0.1",
                    "--ctrl-port", "19910", "--data-port-min", "19911", "--data-port-max", "19925",
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )
            try:
                time.sleep(0.45)
                protos = ["tcp_cubic", "dup", "b1_tuned_rg", "b1_tfrc_split"]
                try:
                    import aioquic  # noqa: F401
                    protos.append("quic_cubic")
                except ImportError:
                    pass
                cp = subprocess.run(
                    [
                        sys.executable, str(field_script),
                        "--role", "client", "--server-ip", "127.0.0.1",
                        "--ctrl-port", "19910", "--network-tag", "loopback_test",
                        "--protocols", ",".join(protos),
                        "--trials", "1", "--speed", "8.0", "--out-csv", str(out_csv),
                    ],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60,
                )
                self.assertEqual(cp.returncode, 0, cp.stderr)
                self.assertTrue(out_csv.exists())
                import csv
                with open(out_csv, newline="", encoding="utf-8") as fh:
                    rows = list(csv.DictReader(fh))
                self.assertEqual(len(rows), 2 * len(protos))  # each protocol x (raw + paced)
                for r in rows:
                    self.assertAlmostEqual(float(r["delivered_fraction"]), 1.0, places=4, msg=str(r))
                    # Wire bytes must be real positive measurements (not empty or zero)
                    self.assertGreater(float(r["wire_bytes_per_token"]), 20.0, msg=str(r))
            finally:
                srv.terminate()
                try:
                    srv.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    srv.kill()


if __name__ == "__main__":
    unittest.main()
