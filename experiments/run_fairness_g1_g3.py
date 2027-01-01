"""Crash-safe, resumable, parallel Linux veth runner for Tier 2 Fairness & Congestion:
- Experiment G1: Multiple concurrent token streams (1, 5, 10, 20) vs iperf3 TCP CUBIC & BBR
  for 60 s at 1 Mbps and 5 Mbps bottlenecks (plus solo TCP baselines).
- Experiment G3: Pure congestive loss (0% random loss, queue overflow only on tight 0.5 & 1 Mbps
  FIFO / fq_codel bottlenecks shared with an iperf3 background flow), verifying whether
  redundancy amplifies congestion or backs off cleanly.

Every completed trial is flushed + fsync'd to:
  - results_pub/g1_multistream_fairness.csv
  - results_pub/g3_congestive_loss.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT_DIR = ROOT / "results_pub"
NETNS_SCRIPT = HERE / "netns_setup.sh"
ENDPOINT_CLI = ROOT / "src" / "endpoint_cli.py"

sys.path.insert(0, str(ROOT / "src"))

import controller as C
import metrics as M
import netmodel as N
import pacer
import sim as S
import tokentrace as T

STOP_EVENT = threading.Event()
WRITE_LOCK = threading.Lock()

G1_FIELDS = [
    "exp", "bw_mbps", "tcp_cc", "udp_proto", "n_streams", "duration_s", "trial",
    "tcp_mbps", "tcp_retrans", "udp_total_mbps", "udp_mean_redundancy",
    "udp_mean_stall_pct", "udp_delivered_frac", "tcp_share_vs_solo_pct",
]

G3_FIELDS = [
    "exp", "bw_mbps", "qdisc", "queue_pkts", "protocol", "display_mode", "trial",
    "stall_ratio", "any_stall", "gap_p99_ms", "ttft_s", "ttlt_s",
    "redundancy", "wire_bytes_per_token", "delivered_fraction", "bg_tcp_mbps",
]


def _sudo_prefix() -> List[str]:
    return [] if os.geteuid() == 0 else ["sudo", "-n"]


def _sudo(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(_sudo_prefix() + cmd, check=check, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _apply_clean_bottleneck(worker_id: int, bw_mbps: float, rtt_ms: float = 50.0, qdisc: str = "fifo", queue_pkts: int = 50) -> None:
    """Apply clean rate-limited bottleneck (0% random loss) on both ends of veth pair."""
    delay_ms = rtt_ms / 2.0
    limit_bytes = max(16000, int(queue_pkts * 1500))
    for ns, dev in ((f"pub_s{worker_id}", f"veth_s{worker_id}"), (f"pub_c{worker_id}", f"veth_c{worker_id}")):
        _sudo(["ip", "netns", "exec", ns, "tc", "qdisc", "del", "dev", dev, "root"], check=False)
        # Root tbf (rate shaping + queue drop) -> child netem (pure propagation delay, 0% random loss)
        if qdisc == "fq_codel":
            _sudo([
                "ip", "netns", "exec", ns, "tc", "qdisc", "add", "dev", dev,
                "root", "handle", "1:", "tbf", "rate", f"{bw_mbps}mbit", "burst", "15400", "limit", str(limit_bytes),
            ])
            _sudo([
                "ip", "netns", "exec", ns, "tc", "qdisc", "add", "dev", dev,
                "parent", "1:1", "handle", "10:", "netem", "delay", f"{delay_ms:g}ms", "2ms", "limit", "1000",
            ])
            _sudo([
                "ip", "netns", "exec", ns, "tc", "qdisc", "add", "dev", dev,
                "parent", "10:1", "handle", "20:", "fq_codel", "limit", str(max(20, queue_pkts)),
            ])
        else:
            _sudo([
                "ip", "netns", "exec", ns, "tc", "qdisc", "add", "dev", dev,
                "root", "handle", "1:", "tbf", "rate", f"{bw_mbps}mbit", "burst", "15400", "limit", str(limit_bytes),
            ])
            _sudo([
                "ip", "netns", "exec", ns, "tc", "qdisc", "add", "dev", dev,
                "parent", "1:1", "handle", "10:", "netem", "delay", f"{delay_ms:g}ms", "2ms", "limit", str(max(20, queue_pkts)),
            ])


def _append_fsync(csv_path: Path, fieldnames: List[str], rows: List[Dict[str, Any]]) -> None:
    if not rows:
        return
    with WRITE_LOCK:
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        need_hdr = (not csv_path.exists()) or csv_path.stat().st_size == 0
        with open(csv_path, "a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=fieldnames)
            if need_hdr:
                w.writeheader()
            w.writerows(rows)
            fh.flush()
            os.fsync(fh.fileno())


def _run_udp_stream_loop(
    worker_id: int,
    stream_idx: int,
    proto: str,
    cfg_path: Path,
    trace_path: Path,
    stop_at: float,
    stats_out: List[Dict[str, float]],
) -> None:
    """Continuously run back-to-back UDP token streams inside pub_s{w} -> pub_c{w} until stop_at."""
    ns_s = f"pub_s{worker_id}"
    ns_c = f"pub_c{worker_id}"
    ip_s = f"10.201.{worker_id}.1"
    ip_c = f"10.201.{worker_id}.2"
    tr = T.load_trace(trace_path)
    gen = tr.gen_times(1.0)
    n = len(gen)
    ideal = M.ideal_from_trace(gen, 0.025)
    pref_s = _sudo_prefix() + ["ip", "netns", "exec", ns_s, sys.executable, str(ENDPOINT_CLI)]
    pref_c = _sudo_prefix() + ["ip", "netns", "exec", ns_c, sys.executable, str(ENDPOINT_CLI)]

    iter_i = 0
    while time.perf_counter() < stop_at and not STOP_EVENT.is_set():
        rem = max(6.0, stop_at - time.perf_counter() + 4.0)
        with tempfile.TemporaryDirectory(prefix=f"g1_w{worker_id}_s{stream_idx}_") as td:
            tdp = Path(td)
            ready = tdp / "ready"
            s_out = tdp / "s.json"
            c_out = tdp / "c.json"
            t0 = time.perf_counter() + 0.08
            sid = (worker_id * 1000 + stream_idx * 31 + iter_i) & 0xFFFF
            c_cmd = pref_c + [
                "--role", "udp-client", "--trace", str(trace_path), "--mode", proto,
                "--config", str(cfg_path), "--bind", ip_c, "--port", "0",
                "--rtt-ms", "50", "--timeout-s", f"{min(20.0, rem):.1f}",
                "--session-id", str(sid), "--start-mono", f"{t0:.6f}",
                "--ready-file", str(ready), "--out", str(c_out), "--paced",
            ]
            cp = subprocess.Popen(c_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                dl = time.perf_counter() + 4.0
                while not ready.exists() and time.perf_counter() < dl and cp.poll() is None:
                    time.sleep(0.01)
                if not ready.exists():
                    cp.kill()
                    break
                port = int(ready.read_text(encoding="utf-8").strip())
                s_cmd = pref_s + [
                    "--role", "udp-server", "--trace", str(trace_path), "--mode", proto,
                    "--config", str(cfg_path), "--bind", ip_s, "--peer-host", ip_c, "--peer-port", str(port),
                    "--rtt-ms", "50", "--timeout-s", f"{min(20.0, rem):.1f}",
                    "--session-id", str(sid), "--start-mono", f"{t0:.6f}",
                    "--out", str(s_out), "--paced",
                ]
                sp = subprocess.Popen(s_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    sp.wait(timeout=min(25.0, rem + 5.0))
                except subprocess.TimeoutExpired:
                    sp.kill()
                try:
                    cp.wait(timeout=min(25.0, rem + 5.0))
                except subprocess.TimeoutExpired:
                    cp.kill()
            finally:
                if cp.poll() is None:
                    cp.kill()

            if s_out.exists() and c_out.exists():
                sd = json.loads(s_out.read_text(encoding="utf-8"))
                cd = json.loads(c_out.read_text(encoding="utf-8"))
                disp = [float("inf") if d is None else float(d) for d in cd.get("display_t", [None] * n)]
                log = M.SessionLog(0.0, gen, disp, int(sd.get("wire_bytes", 0)), tr.payload_bytes())
                m = M.compute_metrics(log, ideal)
                red = float(sd.get("token_entries", n)) / max(1, n) - 1.0
                stats_out.append({
                    "wire_bytes": float(sd.get("wire_bytes", 0)),
                    "redundancy": red,
                    "stall_pct": m["stall_ratio"] * 100.0,
                    "deliv": m["delivered_fraction"],
                })
        iter_i += 1


def _run_one_g1(
    worker_id: int,
    bw_mbps: float,
    tcp_cc: str,
    udp_proto: str,
    n_streams: int,
    duration_s: int,
    trial: int,
    cfg_path: Path,
    trace_path: Path,
) -> Dict[str, Any]:
    _apply_clean_bottleneck(worker_id, bw_mbps, rtt_ms=50.0, qdisc="fifo", queue_pkts=64)
    ns_s = f"pub_s{worker_id}"
    ns_c = f"pub_c{worker_id}"
    ip_s = f"10.201.{worker_id}.1"
    ip_c = f"10.201.{worker_id}.2"
    iperf_port = 5201 + worker_id * 10

    # Start iperf3 server in client namespace (so TCP flows server -> client, same direction as tokens!)
    srv_p = subprocess.Popen(
        _sudo_prefix() + ["ip", "netns", "exec", ns_c, "iperf3", "-s", "-1", "-B", ip_c, "-p", str(iperf_port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(0.25)

    udp_stats: List[Dict[str, float]] = []
    threads: List[threading.Thread] = []
    stop_at = time.perf_counter() + duration_s
    t_start = time.perf_counter()
    if n_streams > 0 and udp_proto != "solo":
        for si in range(n_streams):
            th = threading.Thread(
                target=_run_udp_stream_loop,
                args=(worker_id, si, udp_proto, cfg_path, trace_path, stop_at, udp_stats),
                daemon=True,
            )
            th.start()
            threads.append(th)
        time.sleep(0.3)

    tcp_mbps = 0.0
    tcp_retrans = 0
    try:
        res = subprocess.run(
            _sudo_prefix() + [
                "ip", "netns", "exec", ns_s,
                "iperf3", "-c", ip_c, "-p", str(iperf_port),
                "-t", str(duration_s), "-C", tcp_cc, "-J",
            ],
            capture_output=True,
            text=True,
            timeout=duration_s + 25,
        )
        if res.stdout:
            data = json.loads(res.stdout)
            end = data.get("end", {})
            sr = end.get("sum_received", {})
            ss = end.get("sum_sent", {})
            tcp_mbps = float(sr.get("bits_per_second", 0.0)) / 1e6
            tcp_retrans = int(ss.get("retransmits", 0))
    except Exception:
        pass
    finally:
        if srv_p.poll() is None:
            srv_p.kill()
        for th in threads:
            th.join(timeout=15.0)

    elapsed = max(1.0, time.perf_counter() - t_start)
    total_udp_bytes = sum(s["wire_bytes"] for s in udp_stats)
    udp_mbps = (total_udp_bytes * 8.0) / elapsed / 1e6
    mean_red = (sum(s["redundancy"] for s in udp_stats) / len(udp_stats)) if udp_stats else 0.0
    mean_stall = (sum(s["stall_pct"] for s in udp_stats) / len(udp_stats)) if udp_stats else 0.0
    mean_deliv = (sum(s["deliv"] for s in udp_stats) / len(udp_stats)) if udp_stats else 1.0

    return {
        "exp": "G1",
        "bw_mbps": f"{bw_mbps:g}",
        "tcp_cc": tcp_cc,
        "udp_proto": udp_proto,
        "n_streams": n_streams,
        "duration_s": duration_s,
        "trial": trial,
        "tcp_mbps": f"{tcp_mbps:.4f}",
        "tcp_retrans": tcp_retrans,
        "udp_total_mbps": f"{udp_mbps:.4f}",
        "udp_mean_redundancy": f"{mean_red:.4f}",
        "udp_mean_stall_pct": f"{mean_stall:.3f}",
        "udp_delivered_frac": f"{mean_deliv:.4f}",
        "tcp_share_vs_solo_pct": "",
    }


def _run_g1(workers: int, duration_s: int, cfg_path: Path, trace_path: Path) -> None:
    csv_path = OUT_DIR / "g1_multistream_fairness.csv"
    done: Set[Tuple[str, str, str, int, int]] = set()
    if csv_path.exists():
        for r in csv.DictReader(open(csv_path, newline="", encoding="utf-8")):
            done.add((r["bw_mbps"], r["tcp_cc"], r["udp_proto"], int(r["n_streams"]), int(r["trial"])))

    jobs: List[Tuple[float, str, str, int, int]] = []
    for bw in (1.0, 5.0):
        for cc in ("cubic", "bbr"):
            # Solo TCP baseline (2 trials)
            for tr_i in range(2):
                if (f"{bw:g}", cc, "solo", 0, tr_i) not in done:
                    jobs.append((bw, cc, "solo", 0, tr_i))
            # 1, 5, 10, 20 concurrent streams for b1_tuned and eloquent
            for proto in ("b1_tuned", "eloquent"):
                for ns in (1, 5, 10, 20):
                    if (f"{bw:g}", cc, proto, ns, 0) not in done:
                        jobs.append((bw, cc, proto, ns, 0))

    print(f"\n=== Stage G1 (Multi-stream fairness, {duration_s}s): {len(jobs)} jobs pending ({len(done)} done) ===", flush=True)
    if not jobs:
        return

    _sudo(["bash", str(NETNS_SCRIPT), "create", str(workers)])
    try:
        q_idx = [0]
        q_lock = threading.Lock()
        comp = [0]

        def _worker(wid: int) -> None:
            while not STOP_EVENT.is_set():
                with q_lock:
                    if q_idx[0] >= len(jobs):
                        return
                    bw, cc, proto, ns, tr_i = jobs[q_idx[0]]
                    q_idx[0] += 1
                row = _run_one_g1(wid, bw, cc, proto, ns, duration_s, tr_i, cfg_path, trace_path)
                _append_fsync(csv_path, G1_FIELDS, [row])
                with q_lock:
                    comp[0] += 1
                    c = comp[0]
                print(
                    f"  [G1 {c}/{len(jobs)}] {bw:g}M {cc:5s} {proto:8s} x{ns:<2d} -> "
                    f"TCP={row['tcp_mbps']} Mbps (retx={row['tcp_retrans']}), "
                    f"UDP={row['udp_total_mbps']} Mbps (red={row['udp_mean_redundancy']}, stall={row['udp_mean_stall_pct']}%)",
                    flush=True,
                )

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_worker, w) for w in range(workers)]
            for f in as_completed(futs):
                f.result()
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)


def _run_g3(workers: int, trials: int, cfg_path: Path, trace_path: Path) -> None:
    """G3: Pure congestive loss (0% random loss, tight queue overflow alongside 1 iperf3 CUBIC flow)."""
    csv_path = OUT_DIR / "g3_congestive_loss.csv"
    done: Set[Tuple[str, str, int, str, str, int]] = set()
    if csv_path.exists():
        for r in csv.DictReader(open(csv_path, newline="", encoding="utf-8")):
            done.add((r["bw_mbps"], r["qdisc"], int(r["queue_pkts"]), r["protocol"], r["display_mode"], int(r["trial"])))

    configs = [
        (1.0, "fifo", 15),
        (1.0, "fq_codel", 30),
        (0.5, "fifo", 15),
    ]
    protos = ["tcp_cubic", "tcp_bbr", "retx_only", "dup", "eloquent", "b1_tuned"]
    jobs: List[Tuple[float, str, int, str, int]] = []
    for bw, qd, qp in configs:
        for proto in protos:
            for tr_i in range(trials):
                if (f"{bw:g}", qd, qp, proto, "paced", tr_i) not in done:
                    jobs.append((bw, qd, qp, proto, tr_i))

    print(f"\n=== Stage G3 (Pure congestive loss, 0% random loss): {len(jobs)} jobs pending ({len(done)} rows done) ===", flush=True)
    if not jobs:
        return

    tr = T.load_trace(trace_path)
    cfg = C.ControllerConfig.from_json(cfg_path)
    gen = tr.gen_times(1.0)
    n = len(gen)
    ideal = M.ideal_from_trace(gen, 0.025)

    _sudo(["bash", str(NETNS_SCRIPT), "create", str(workers)])
    try:
        q_idx = [0]
        q_lock = threading.Lock()
        comp = [0]

        def _worker(wid: int) -> None:
            ns_s, ns_c = f"pub_s{wid}", f"pub_c{wid}"
            ip_s, ip_c = f"10.201.{wid}.1", f"10.201.{wid}.2"
            pref_s = _sudo_prefix() + ["ip", "netns", "exec", ns_s, sys.executable, str(ENDPOINT_CLI)]
            pref_c = _sudo_prefix() + ["ip", "netns", "exec", ns_c, sys.executable, str(ENDPOINT_CLI)]
            iperf_port = 5301 + wid * 10

            while not STOP_EVENT.is_set():
                with q_lock:
                    if q_idx[0] >= len(jobs):
                        return
                    bw, qd, qp, proto, tr_i = jobs[q_idx[0]]
                    q_idx[0] += 1

                _apply_clean_bottleneck(wid, bw, rtt_ms=50.0, qdisc=qd, queue_pkts=qp)
                # Background TCP CUBIC saturating flow to induce pure congestive queue drops
                bg_srv = subprocess.Popen(
                    _sudo_prefix() + ["ip", "netns", "exec", ns_c, "iperf3", "-s", "-1", "-B", ip_c, "-p", str(iperf_port)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                time.sleep(0.15)
                bg_cli = subprocess.Popen(
                    _sudo_prefix() + ["ip", "netns", "exec", ns_s, "iperf3", "-c", ip_c, "-p", str(iperf_port), "-t", "12", "-C", "cubic", "-J"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                )
                time.sleep(0.5)  # let TCP fill the queue before streaming tokens

                rows_out: List[Dict[str, Any]] = []
                with tempfile.TemporaryDirectory(prefix=f"g3_w{wid}_") as td:
                    tdp = Path(td)
                    ready, s_out, c_out = tdp / "ready", tdp / "s.json", tdp / "c.json"
                    t0 = time.perf_counter() + 0.08
                    if proto in ("tcp_cubic", "tcp_bbr"):
                        cc = "bbr" if proto == "tcp_bbr" else "cubic"
                        sp = subprocess.Popen(pref_s + [
                            "--role", "tcp-server", "--trace", str(trace_path), "--cc", cc,
                            "--bind", ip_s, "--port", "0", "--timeout-s", "30",
                            "--ready-file", str(ready), "--out", str(s_out),
                        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        dl = time.perf_counter() + 4.0
                        while not ready.exists() and time.perf_counter() < dl:
                            time.sleep(0.01)
                        port = int(ready.read_text().strip()) if ready.exists() else 19200
                        cp = subprocess.Popen(pref_c + [
                            "--role", "tcp-client", "--trace", str(trace_path),
                            "--peer-host", ip_s, "--peer-port", str(port),
                            "--timeout-s", "30", "--start-mono", f"{t0:.6f}", "--out", str(c_out),
                        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        cp.wait(timeout=35)
                        sp.wait(timeout=10)
                        sd = json.loads(s_out.read_text()) if s_out.exists() else {}
                        cd = json.loads(c_out.read_text()) if c_out.exists() else {}
                        disp_raw = M.in_order_times(cd.get("first_arrival", [None] * n))
                        pkts = int(sd.get("packets_sent", n + 1))
                        retx = int(sd.get("retx_packets", 0))
                        wb = int(sd.get("app_bytes", 0)) + pkts * S.TCP_HDR
                        red = retx / max(1, n)
                    else:
                        is_p = proto == "b1_tuned"
                        c_cmd = pref_c + [
                            "--role", "udp-client", "--trace", str(trace_path), "--mode", proto,
                            "--config", str(cfg_path), "--bind", ip_c, "--port", "0",
                            "--rtt-ms", "50", "--timeout-s", "30", "--start-mono", f"{t0:.6f}",
                            "--ready-file", str(ready), "--out", str(c_out),
                        ] + (["--paced"] if is_p else [])
                        cp = subprocess.Popen(c_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        dl = time.perf_counter() + 4.0
                        while not ready.exists() and time.perf_counter() < dl:
                            time.sleep(0.01)
                        port = int(ready.read_text().strip()) if ready.exists() else 19200
                        s_cmd = pref_s + [
                            "--role", "udp-server", "--trace", str(trace_path), "--mode", proto,
                            "--config", str(cfg_path), "--bind", ip_s, "--peer-host", ip_c, "--peer-port", str(port),
                            "--rtt-ms", "50", "--timeout-s", "30", "--start-mono", f"{t0:.6f}", "--out", str(s_out),
                        ] + (["--paced"] if is_p else [])
                        sp = subprocess.Popen(s_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        sp.wait(timeout=35)
                        cp.wait(timeout=35)
                        sd = json.loads(s_out.read_text()) if s_out.exists() else {}
                        cd = json.loads(c_out.read_text()) if c_out.exists() else {}
                        disp_raw = [float("inf") if d is None else float(d) for d in cd.get("display_t", [None] * n)]
                        wb = int(sd.get("wire_bytes", 0))
                        red = float(sd.get("token_entries", n)) / max(1, n) - 1.0

                bg_mbps = 0.0
                try:
                    out_s, _ = bg_cli.communicate(timeout=15)
                    if out_s:
                        bg_mbps = float(json.loads(out_s).get("end", {}).get("sum_received", {}).get("bits_per_second", 0.0)) / 1e6
                except Exception:
                    bg_cli.kill()
                if bg_srv.poll() is None:
                    bg_srv.kill()

                if proto == "b1_tuned":
                    disp_paced = disp_raw
                else:
                    disp_paced = pacer.pace_timeline(disp_raw, max(1.0, cfg.display_rate_ratio * tr.mean_rate_tps()), cfg.prebuf_ms).display_t

                log_p = M.SessionLog(0.0, gen, disp_paced, wb, tr.payload_bytes())
                mp = M.compute_metrics(log_p, ideal)
                rows_out.append({
                    "exp": "G3",
                    "bw_mbps": f"{bw:g}",
                    "qdisc": qd,
                    "queue_pkts": qp,
                    "protocol": proto,
                    "display_mode": "paced",
                    "trial": tr_i,
                    "stall_ratio": f"{mp['stall_ratio']:.6f}",
                    "any_stall": f"{mp['any_stall']:.0f}",
                    "gap_p99_ms": f"{mp['gap_p99_ms']:.2f}",
                    "ttft_s": f"{mp['ttft_s']:.4f}",
                    "ttlt_s": f"{mp['ttlt_s']:.4f}",
                    "redundancy": f"{red:.4f}",
                    "wire_bytes_per_token": f"{wb / max(1, n):.2f}",
                    "delivered_fraction": f"{mp['delivered_fraction']:.4f}",
                    "bg_tcp_mbps": f"{bg_mbps:.4f}",
                })
                _append_fsync(csv_path, G3_FIELDS, rows_out)
                with q_lock:
                    comp[0] += 1
                    c = comp[0]
                if c % 12 == 0 or c == len(jobs):
                    r0 = rows_out[0]
                    print(
                        f"  [G3 {c}/{len(jobs)}] {bw:g}M/{qd}/q{qp} {proto:9s} -> "
                        f"stall={float(r0['stall_ratio'])*100:.2f}% red={r0['redundancy']} bgTCP={r0['bg_tcp_mbps']} Mbps",
                        flush=True,
                    )

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_worker, w) for w in range(workers)]
            for f in as_completed(futs):
                f.result()
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)


def main() -> int:
    def _sig(signum, _frame):
        if not STOP_EVENT.is_set():
            print(f"\n[G1/G3] Signal {signum} — cleaning up...", flush=True)
            STOP_EVENT.set()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["g1", "g3", "all"], default="all")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--g1-duration", type=int, default=60)
    ap.add_argument("--g3-trials", type=int, default=10)
    ap.add_argument("--config", default=str(ROOT / "configs" / "b1_tuned.json"))
    args = ap.parse_args()

    traces = sorted((ROOT / "traces").glob("*_medium_*.json"))
    trace_path = traces[0]
    cfg_path = Path(args.config)
    try:
        if args.stage in ("g1", "all") and not STOP_EVENT.is_set():
            _run_g1(args.workers, args.g1_duration, cfg_path, trace_path)
        if args.stage in ("g3", "all") and not STOP_EVENT.is_set():
            _run_g3(args.workers, args.g3_trials, cfg_path, trace_path)
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)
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
