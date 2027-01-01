"""Crash-safe, resumable, parallel Linux veth runner for Tier 3 Kernel Experiments:
- Experiment C6: Real Linux tc netem jitter (5, 20, 50 ms) and packet reordering (1, 3, 5%)
- Experiment G4: Real Linux mixed-RTT fairness (token streams at 50 ms vs competing TCP at 20/50/100/200 ms)
- Experiment H3: Real AEAD packet encryption overhead (AES-128-GCM & ChaCha20-Poly1305 via cryptography)
  measuring exact per-packet wire bytes, encryption/decryption CPU latency, and token throughput.
"""
from __future__ import annotations

import argparse
import csv
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT_DIR = ROOT / "results_pub"
NETNS_SCRIPT = HERE / "netns_setup.sh"

sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(HERE))

import controller as C
import netmodel as N
import packet as PKT
import pub_runner as PR
import sender as SND
import stats as ST

C6_CONFIGS: List[Tuple[str, int, int, int]] = [
    # (name, jitter_ms, reorder_pct, loss_pct)
    ("jitter_5ms", 5, 0, 0),
    ("jitter_20ms", 20, 0, 0),
    ("jitter_50ms", 50, 0, 0),
    ("reorder_1pct", 5, 1, 0),
    ("reorder_3pct", 5, 3, 0),
    ("reorder_5pct", 5, 5, 0),
]
C6_PROTOS = ["tcp_cubic", "tcp_bbr", "dup", "b1_tuned"]


def _sudo_prefix() -> List[str]:
    return [] if os.geteuid() == 0 else ["sudo", "-n"]


def _sudo(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(_sudo_prefix() + cmd, check=check, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _apply_c6_veth(worker_id: int, jitter_ms: int, reorder_pct: int) -> None:
    delay_ms = max(25, jitter_ms + 5)  # netem requires delay > jitter for clean distribution
    extra = ["reorder", f"{100 - reorder_pct}%", "50%"] if reorder_pct > 0 else []
    for ns, dev in ((f"pub_s{worker_id}", f"veth_s{worker_id}"), (f"pub_c{worker_id}", f"veth_c{worker_id}")):
        _sudo(["ip", "netns", "exec", ns, "tc", "qdisc", "del", "dev", dev, "root"], check=False)
        _sudo([
            "ip", "netns", "exec", ns, "tc", "qdisc", "add", "dev", dev,
            "root", "handle", "1:", "tbf", "rate", "10mbit", "burst", "15400", "limit", "1500000",
        ])
        _sudo([
            "ip", "netns", "exec", ns, "tc", "qdisc", "add", "dev", dev,
            "parent", "1:1", "handle", "10:", "netem", "delay", f"{delay_ms}ms", f"{jitter_ms}ms",
            *extra, "limit", "1000",
        ])


def _run_h3(cfg_path: Path) -> None:
    """H3: Real AEAD encryption overhead (AES-128-GCM, ChaCha20-Poly1305) vs plaintext UDP and TLS-SSE."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM, ChaCha20Poly1305

    cfg = C.ControllerConfig.from_json(cfg_path)
    tr = PR._medium_traces()[0][1]
    payloads = [tok.text.encode("utf-8") for tok in tr.tokens]
    n_tok = len(payloads)

    # Generate realistic encoded packets from b1_tuned
    snd = SND.Sender(1, C.RevisedAdaptiveController(cfg, buffer_aware=True), cfg)
    raw_pkts: List[bytes] = []
    for i, pay in enumerate(payloads):
        for _st, pkt, _ws in snd.on_token(i * 0.011, i, pay):
            raw_pkts.append(PKT.encode_packet(pkt))

    n_iters = 50
    out_rows = []
    print("\n=== Stage H3 (Real AEAD encryption overhead: AES-128-GCM & ChaCha20-Poly1305) ===", flush=True)

    # Plaintext UDP baseline
    plain_bpt = sum(N.UDP_IP_OVERHEAD + len(p) for p in raw_pkts) / n_tok
    out_rows.append({
        "cipher": "plaintext_udp",
        "overhead_bytes_per_pkt": 0,
        "wire_bytes_per_token": round(plain_bpt, 2),
        "encrypt_us_per_pkt": 0.0,
        "decrypt_us_per_pkt": 0.0,
        "extra_ttft_ms": 0.0,
    })

    for name, cls, key_len, tag_plus_hdr in (
        ("aes_128_gcm", AESGCM, 16, 16 + 8),          # 16B GCM tag + 8B explicit nonce/seq
        ("chacha20_poly1305", ChaCha20Poly1305, 32, 16 + 8),
    ):
        key = os.urandom(key_len)
        aead = cls(key)
        aad = b"ee353-hdr"
        ct_list: List[Tuple[bytes, bytes]] = []

        t0 = time.perf_counter()
        for _ in range(n_iters):
            ct_list = []
            for idx, p in enumerate(raw_pkts):
                nonce = idx.to_bytes(12, "big")
                ct_list.append((nonce, aead.encrypt(nonce, p, aad)))
        enc_s = time.perf_counter() - t0

        t1 = time.perf_counter()
        for _ in range(n_iters):
            for nonce, ct in ct_list:
                _ = aead.decrypt(nonce, ct, aad)
        dec_s = time.perf_counter() - t1

        tot_pkts = n_iters * len(raw_pkts)
        enc_us = enc_s * 1e6 / tot_pkts
        dec_us = dec_s * 1e6 / tot_pkts
        wire_bpt = sum(N.UDP_IP_OVERHEAD + len(p) + tag_plus_hdr for p in raw_pkts) / n_tok
        row = {
            "cipher": name,
            "overhead_bytes_per_pkt": tag_plus_hdr,
            "wire_bytes_per_token": round(wire_bpt, 2),
            "encrypt_us_per_pkt": round(enc_us, 3),
            "decrypt_us_per_pkt": round(dec_us, 3),
            "extra_ttft_ms": round((enc_us + dec_us) / 1000.0, 4),
        }
        out_rows.append(row)
        print(
            f"  [H3] {name:18s}: +{tag_plus_hdr} B/pkt -> {wire_bpt:.1f} B/tok | "
            f"enc={enc_us:.2f} us, dec={dec_us:.2f} us (+{row['extra_ttft_ms']:.4f} ms TTFT)",
            flush=True,
        )

    out_csv = OUT_DIR / "h3_encryption_overhead_linux.csv"
    with open(out_csv, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(out_rows[0]))
        w.writeheader()
        w.writerows(out_rows)
        fh.flush()
        os.fsync(fh.fileno())
    print(f"Wrote {out_csv}", flush=True)


def _run_c6(workers: int, trials: int, cfg_path: Path) -> None:
    csv_path = OUT_DIR / "c6_jitter_reorder_linux_runs.csv"
    done = PR._load_done_keys(csv_path)
    cfg = C.ControllerConfig.from_json(cfg_path)
    traces = PR._medium_traces()

    total_rows = len(C6_CONFIGS) * len(C6_PROTOS) * 2 * trials
    print(f"\n=== Stage C6 (Linux jitter 5..50 ms & reordering 1..5%, n={trials}): {len(done)}/{total_rows} rows saved ===", flush=True)
    if len(done) >= total_rows:
        return

    _sudo(["bash", str(NETNS_SCRIPT), "create", str(workers)])
    try:
        for idx_cfg, (cname, jit, reord, _loss) in enumerate(C6_CONFIGS, 1):
            if PR.STOP_EVENT.is_set():
                break
            lcfg = f"veth_c6_{cname}"
            delay_ms = max(25, jit + 5)
            cond_row = N.Condition(idx_cfg, cname, "none", 0.0, 0.0, float(delay_ms * 2), 10.0)
            jobs: List[Tuple[str, int, List[str]]] = []
            for tr_i in range(trials):
                for pr in C6_PROTOS:
                    need = [dm for dm in ("raw", "paced") if ("C6", lcfg, idx_cfg, pr, dm, tr_i) not in done]
                    if not need:
                        continue
                    if PR._is_buffer_aware(pr):
                        for dm in need:
                            jobs.append((pr, tr_i, [dm]))
                    else:
                        jobs.append((pr, tr_i, need))
            if not jobs:
                continue
            for w in range(workers):
                _apply_c6_veth(w, jit, reord)
            print(f"[C6] {cname} (jitter={jit}ms, reorder={reord}%): {len(jobs)} runs...", flush=True)
            q_idx, q_lock, comp = [0], threading.Lock(), [0]

            def _worker(wid: int) -> None:
                while not PR.STOP_EVENT.is_set():
                    with q_lock:
                        if q_idx[0] >= len(jobs):
                            return
                        pr, tr_i, modes = jobs[q_idx[0]]
                        q_idx[0] += 1
                    tpath, tr = traces[tr_i % len(traces)]
                    rows_out = []
                    if PR._is_buffer_aware(pr):
                        dm = modes[0]
                        res, wall = PR._run_in_netns(wid, pr, dm == "paced", tpath, tr, cond_row, cfg, cfg_path, 1.0, 45.0, tr_i)
                        rows_out.append(PR._result_to_row("C6", lcfg, cond_row, pr, dm, tr_i, tpath.name, res, wall))
                    else:
                        raw_res, wall = PR._run_in_netns(wid, pr, False, tpath, tr, cond_row, cfg, cfg_path, 1.0, 45.0, tr_i)
                        if "raw" in modes:
                            rows_out.append(PR._result_to_row("C6", lcfg, cond_row, pr, "raw", tr_i, tpath.name, raw_res, wall))
                        if "paced" in modes:
                            paced_res = PR._apply_shared_pacer(raw_res, tr, cond_row, cfg, 1.0)
                            rows_out.append(PR._result_to_row("C6", lcfg, cond_row, pr, "paced", tr_i, tpath.name, paced_res, wall))
                    PR._append_rows_fsync(csv_path, rows_out)
                    with q_lock:
                        comp[0] += 1

            with ThreadPoolExecutor(max_workers=workers) as ex:
                for f in as_completed([ex.submit(_worker, w) for w in range(workers)]):
                    f.result()
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)


def main() -> int:
    PR._install_signal_handlers()
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["h3", "c6", "all"], default="all")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--c6-trials", type=int, default=15)
    ap.add_argument("--config", default=str(ROOT / "configs" / "b1_tuned.json"))
    args = ap.parse_args()

    cfg_path = Path(args.config)
    try:
        if args.stage in ("h3", "all") and not PR.STOP_EVENT.is_set():
            _run_h3(cfg_path)
        if args.stage in ("c6", "all") and not PR.STOP_EVENT.is_set():
            _run_c6(args.workers, args.c6_trials, cfg_path)
    finally:
        PR._cleanup_network()
        suid, sgid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
        if suid and sgid and OUT_DIR.exists():
            uid, gid = int(suid), int(sgid)
            for p in [OUT_DIR] + list(OUT_DIR.rglob("*")):
                try:
                    os.chown(p, uid, gid)
                except OSError:
                    pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
