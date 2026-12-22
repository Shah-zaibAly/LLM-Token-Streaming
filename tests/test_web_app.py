import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import server as app_server


class TestWebApp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = app_server.create_server("127.0.0.1", 0)
        cls.port = cls.srv.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.thread.join(timeout=3)

    def _get(self, path: str):
        with self.opener.open(self.base + path, timeout=10) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()

    def _post_json(self, path: str, body: dict):
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.base + path,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.opener.open(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_static_and_figure_routes(self):
        st, ct, body = self._get("/")
        self.assertEqual(st, 200)
        self.assertIn("text/html", ct)
        self.assertIn(b"LLM Token Streaming", body)
        self.assertNotIn("🚀".encode("utf-8"), body)

        st, ct, body = self._get("/static/app.js")
        self.assertEqual(st, 200)
        self.assertIn(b"/api/simulate", body)

        st, ct, body = self._get("/static/style.css")
        self.assertEqual(st, 200)
        self.assertIn(b"--ours", body)

        st, ct, body = self._get("/results/fig_k_over_time.png")
        self.assertEqual(st, 200)
        self.assertIn("image/png", ct)
        self.assertTrue(body.startswith(b"\x89PNG"))

    def test_path_traversal_blocked(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/static/../server.py")
        self.assertIn(ctx.exception.code, (403, 404))

        with self.assertRaises(urllib.error.HTTPError) as ctx2:
            self._get("/results/../configs/tuned_controller.json")
        self.assertIn(ctx2.exception.code, (403, 404))

    def test_api_meta(self):
        st, _, raw = self._get("/api/meta")
        self.assertEqual(st, 200)
        meta = json.loads(raw.decode("utf-8"))
        self.assertEqual(len(meta["conditions"]), 11)
        self.assertGreaterEqual(len(meta["traces"]), 17)
        self.assertEqual(len(meta["presets"]), 4)
        self.assertIn("k_max", meta["tuned_config"])
        self.assertIn("spec_config", meta)
        self.assertIn("stall_definition", meta)
        self.assertIn("git_commit", meta)
        self.assertIn("seed_sets", meta)

    def test_api_results(self):
        st, _, raw = self._get("/api/results")
        self.assertEqual(st, 200)
        res = json.loads(raw.decode("utf-8"))
        self.assertGreater(len(res["phase3_summary"]), 0)
        self.assertEqual(len(res["phase3_ablation"]), 5)
        self.assertGreater(len(res["secondary_lengths"]), 0)
        self.assertGreater(len(res["fairness"]), 0)

    def test_api_simulate_default_preset(self):
        st, data = self._post_json("/api/simulate", {"cond_id": 7, "seed": 27, "driver": "sim", "display_mode": "paced"})
        self.assertEqual(st, 200)
        self.assertEqual(data["condition"]["id"], 7)
        self.assertEqual(data["display_mode"], "paced")
        self.assertIn("reproduce_cmd", data)
        self.assertEqual(len(data["tokens"]), 300)
        for p in ("tcp", "eloquent", "full"):
            self.assertEqual(data["runs"][p]["metrics"]["delivered_fraction"], 1.0, p)
            self.assertIsInstance(data["runs"][p]["stall_events"], list)
            self.assertIn("ttlt_s", data["runs"][p]["metrics"])
        self.assertEqual(len(data["runs"]["full"]["k_log"]), 300)
        self.assertGreater(len(data["runs"]["full"]["buffer_trace"]), 0)
        self.assertGreater(data["runs"]["full"]["metrics"]["peak_buffer_ms"], 0.0)

        # Confirm raw mode also works identically across all 3 protocols
        st_r, raw_d = self._post_json("/api/simulate", {"cond_id": 7, "seed": 27, "driver": "sim", "display_mode": "raw"})
        self.assertEqual(st_r, 200)
        self.assertEqual(raw_d["display_mode"], "raw")
        self.assertGreater(raw_d["runs"]["tcp"]["metrics"]["stall_ratio"], 0.0)

        # On non-Linux, real_linux driver must fail cleanly rather than faking results
        if not sys.platform.startswith("linux"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._post_json("/api/simulate", {"cond_id": 7, "seed": 1, "driver": "real_linux"})
            self.assertEqual(ctx.exception.code, 400)

    def test_api_simulate_custom_config_and_rate_limit(self):
        st, data = self._post_json(
            "/api/simulate",
            {
                "custom_cond": {"loss_model": "ge", "loss": 0.06, "burst": 4, "rtt_ms": 80, "bw_mbps": 2},
                "config": {"loss_floor": 0.005, "burst_mult": 1.5, "buf_low_ms": 150, "buf_high_ms": 400, "k_max": 8, "rate_limit_bps": 40000},
                "seed": 3,
                "driver": "sim",
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(data["config"]["k_max"], 8)
        self.assertEqual(data["config"]["rate_limit_bps"], 40000.0)
        self.assertEqual(data["runs"]["full"]["metrics"]["delivered_fraction"], 1.0)

    def test_vercel_and_render_deployment_entrypoints(self):
        from http.server import ThreadingHTTPServer
        from unittest import mock

        from api.index import handler as vercel_handler

        self.assertTrue(issubclass(vercel_handler, app_server.AppHandler))

        # Verify Vercel handler serves /api/index, /static/app.js, and /api/meta
        srv = ThreadingHTTPServer(("127.0.0.1", 0), vercel_handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with self.opener.open(f"http://127.0.0.1:{port}/api/index", timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(b"LLM Token Streaming", resp.read())
            with self.opener.open(f"http://127.0.0.1:{port}/api/meta", timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                meta = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(meta["conditions"]), 11)
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3)

        # Verify commit SHA env fallbacks for Vercel & Render
        with mock.patch.dict(os.environ, {"VERCEL_GIT_COMMIT_SHA": "abcdef1234567890"}, clear=False):
            self.assertEqual(app_server._git_commit(), "abcdef1")
        with mock.patch.dict(os.environ, {"VERCEL_GIT_COMMIT_SHA": "", "RENDER_GIT_COMMIT": "1234567890abcdef"}, clear=False):
            self.assertEqual(app_server._git_commit(), "1234567")

        # Verify deployment manifests are well-formed
        with open(os.path.join(ROOT, "vercel.json"), "r", encoding="utf-8") as f:
            vcfg = json.load(f)
        self.assertEqual(vcfg["rewrites"][0]["destination"], "/api/index")
        self.assertIn("api/index.py", vcfg["functions"])

        with open(os.path.join(ROOT, "render.yaml"), "r", encoding="utf-8") as f:
            rcfg = f.read()
        self.assertIn("app/server.py", rcfg)
        self.assertIn("$PORT", rcfg)


if __name__ == "__main__":
    unittest.main()
