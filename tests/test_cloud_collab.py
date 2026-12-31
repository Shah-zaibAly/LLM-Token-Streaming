"""Unit tests for cloud-collaboration additions (A3 QUIC endpoint, B1 frozen config, D2 online pacer)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import quic_endpoint as QE
import pacer


class TestQuicEndpointHelpers(unittest.TestCase):
    def test_ephemeral_cert_generation(self):
        with tempfile.TemporaryDirectory() as td:
            cert_p, key_p = QE.generate_ephemeral_cert(td)
            self.assertTrue(Path(cert_p).exists())
            self.assertTrue(Path(key_p).exists())
            self.assertIn(b"BEGIN CERTIFICATE", Path(cert_p).read_bytes())
            self.assertIn(b"PRIVATE KEY", Path(key_p).read_bytes())

    def test_sse_frame_roundtrip_and_partial_chunks(self):
        raw = (
            QE.encode_token_frame(0, "Hello")
            + QE.encode_token_frame(1, " world")
            + QE.encode_done_frame(2)
        )
        # Feed in arbitrary small slices to verify streaming reassembly
        buf = b""
        collected = []
        for i in range(0, len(raw), 7):
            buf += raw[i : i + 7]
            evts, buf = QE.parse_sse_buffer(buf)
            collected.extend(evts)
        self.assertEqual(buf, b"")
        self.assertEqual(len(collected), 3)
        self.assertEqual(collected[0], ("token", {"i": 0, "t": "Hello"}))
        self.assertEqual(collected[1], ("token", {"i": 1, "t": " world"}))
        self.assertEqual(collected[2][0], "done")

    def test_bbr_proxy_does_not_halve_cwnd_on_isolated_loss(self):
        class _DummyCC:
            def __init__(self):
                self.congestion_window = 24_000
                self.bytes_in_flight = 4800

            def on_packet_sent(self, pkt):
                self.bytes_in_flight += pkt.sent_bytes

            def on_packets_acked(self, pkts):
                for p in pkts:
                    self.bytes_in_flight = max(0, self.bytes_in_flight - p.sent_bytes)

            def on_packets_lost(self, pkts, now):
                self.congestion_window //= 2

        class _DummyLoss:
            def __init__(self):
                self._cc = _DummyCC()
                self._rtt_latest = 0.05

        class _DummyConn:
            def __init__(self):
                self._loss = _DummyLoss()

        class _DummyPkt:
            sent_bytes = 1200
            in_flight = True

        conn = _DummyConn()
        applied = QE._try_configure_quic_cc(conn, "bbr")
        self.assertEqual(applied, "bbr_aioquic")
        before = conn._loss._cc.congestion_window
        conn._loss._cc.on_packets_lost([_DummyPkt()], now=1.0)
        self.assertEqual(conn._loss._cc.congestion_window, before)


class TestOnlinePacerAndFrozenB1(unittest.TestCase):
    def test_online_pacer_causal_monotonic(self):
        arr = [0.05 + i * 0.025 for i in range(120)]  # 40 tok/s
        pr = pacer.pace_timeline_online(arr, display_rate_ratio=0.8, prebuf_ms=50.0)
        self.assertEqual(len(pr.display_t), len(arr))
        for a, d in zip(arr, pr.display_t):
            self.assertGreaterEqual(d + 1e-9, a)
        for d0, d1 in zip(pr.display_t, pr.display_t[1:]):
            self.assertGreaterEqual(d1 + 1e-9, d0)

    def test_frozen_b1_config_valid(self):
        cfg_path = ROOT / "configs" / "b1_tuned.json"
        if cfg_path.exists():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertIn("k_max", data)
            self.assertIn("_b1_tuning_meta", data)
            self.assertEqual(data["_b1_tuning_meta"]["heldout_seeds"], "0..29")


if __name__ == "__main__":
    unittest.main()
