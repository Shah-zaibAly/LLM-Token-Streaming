"""Real-world WAN / Wi-Fi / 4G / 5G Field Experiment Harness (Experiments F1, F2, F3).

Works seamlessly between:
  - Oracle Cloud Always Free Ubuntu VM (`--role server`) and your laptop (`--role client`)
  - Two laptops on campus eduroam / mobile hotspot (zero cloud needed)
  - Local loopback (`127.0.0.1`) for automated end-to-end verification

Architecture:
  - Control channel: JSON-lines over TCP (`--ctrl-port`, default 9000).
  - Data ports: firewall-friendly fixed range (`--data-port-min`..`--data-port-max`, default 9001..9050)
    so Oracle Cloud VCN Security Lists and campus NATs work reliably.
  - Randomized interleaved protocol order per trial round to eliminate time-of-day wireless drift.
  - Crash-safe row-by-row flush + os.fsync() to `results_pub/f1_f2_field_runs.csv` with full resume.
  - Auto-generates `results_pub/f1_f2_field_summary.csv` with 95% percentile bootstrap CIs and UB_95.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import socket
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT_DIR = ROOT / "results_pub"
ENDPOINT_CLI = ROOT / "src" / "endpoint_cli.py"
QUIC_ENDPOINT = ROOT / "src" / "quic_endpoint.py"

sys.path.insert(0, str(ROOT / "src"))

import controller as C
import metrics as M
import pacer
import stats as ST
import tokentrace as T

DEFAULT_PROTOS = [
    "tcp_cubic",
    "tcp_bbr",
    "quic_cubic",
    "quic_bbr",
    "retx_only",
    "dup",
    "eloquent",
    "b1_tuned",
    "b1_tuned_rg",
    "b1_tfrc_split",
]

BUFFER_AWARE_PROTOS = {"full", "b1", "b1_tuned", "b1_tuned_rg", "b1_tfrc", "b1_tfrc_split"}

FIELD_COLUMNS = [
    "exp", "network_tag", "server_ip", "protocol", "display_mode", "trial", "trace",
    "stall_ratio", "any_stall", "underrun_ratio", "stall_count", "max_stall_s",
    "gap_p95_ms", "gap_p99_ms", "qoe", "ttft_s", "ttlt_s",
    "redundancy", "wire_bytes_per_token", "delivered_fraction", "wall_s", "timestamp_utc",
]


def _send_json_line(conn: socket.socket, obj: Dict[str, Any]) -> None:
    raw = (json.dumps(obj) + "\n").encode("utf-8")
    conn.sendall(raw)


def _recv_json_line(conn: socket.socket, timeout_s: float = 90.0) -> Optional[Dict[str, Any]]:
    conn.settimeout(timeout_s)
    buf = bytearray()
    while True:
        try:
            chunk = conn.recv(4096)
        except socket.timeout:
            return None
        if not chunk:
            return None
        buf.extend(chunk)
        nl = buf.find(b"\n")
        if nl >= 0:
            return json.loads(buf[:nl].decode("utf-8"))


def _resolve_trace(trace_name: str) -> Path:
    for d in (ROOT / "traces", ROOT / "traces_d3", ROOT / "traces_synthetic"):
        p = d / trace_name
        if p.exists():
            return p
    raise FileNotFoundError(f"Trace not found on host: {trace_name}")


def _list_medium_traces() -> List[Path]:
    files = sorted((ROOT / "traces").glob("*_medium_*.json"))
    if not files:
        files = sorted((ROOT / "traces_synthetic").glob("*_medium_*.json"))
    return files


# ===================================================================== SERVER
def _handle_server_trial(
    conn: socket.socket,
    req: Dict[str, Any],
    bind_ip: str,
    data_port: int,
    cfg_path: Path,
) -> None:
    proto = str(req["protocol"])
    paced = bool(req.get("paced", False))
    trace_path = _resolve_trace(str(req["trace"]))
    speed = float(req.get("speed", 1.0))
    timeout_s = float(req.get("timeout_s", 45.0))
    sid = int(req.get("session_id", 1)) & 0xFFFF
    client_ip = conn.getpeername()[0]

    with tempfile.TemporaryDirectory(prefix="f12_srv_") as td:
        tdp = Path(td)
        ready_file = tdp / "ready"
        srv_out = tdp / "srv.json"
        cli_done = tdp / "cli_done"

        if proto.startswith("tcp_"):
            cc = "bbr" if proto == "tcp_bbr" else "cubic"
            cmd = [
                sys.executable, str(ENDPOINT_CLI),
                "--role", "tcp-server", "--trace", str(trace_path), "--cc", cc,
                "--bind", bind_ip, "--port", str(data_port), "--speed", f"{speed:.4f}",
                "--timeout-s", f"{timeout_s:.1f}", "--ready-file", str(ready_file), "--out", str(srv_out),
            ]
            sp = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            dl = time.perf_counter() + 8.0
            while not ready_file.exists() and time.perf_counter() < dl and sp.poll() is None:
                time.sleep(0.01)
            if not ready_file.exists():
                sp.kill()
                _send_json_line(conn, {"ok": False, "error": "tcp-server failed to bind"})
                return
            _send_json_line(conn, {"ok": True, "data_port": data_port})
            # Wait for client done notification or server exit
            _recv_json_line(conn, timeout_s=timeout_s + 15.0)
            try:
                sp.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                sp.kill()
            sdata = json.loads(srv_out.read_text(encoding="utf-8")) if srv_out.exists() else {}
            _send_json_line(conn, {"ok": True, "server_stats": sdata})
            return

        if proto.startswith("quic_"):
            cc = "bbr" if proto == "quic_bbr" else "cubic"
            cmd = [
                sys.executable, str(QUIC_ENDPOINT),
                "--role", "quic-server", "--trace", str(trace_path), "--cc", cc,
                "--bind", bind_ip, "--port", str(data_port), "--speed", f"{speed:.4f}",
                "--timeout-s", f"{timeout_s:.1f}",
                "--ready-file", str(ready_file), "--cli-done-file", str(cli_done), "--out", str(srv_out),
            ]
            sp = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            dl = time.perf_counter() + 10.0
            while not ready_file.exists() and time.perf_counter() < dl and sp.poll() is None:
                time.sleep(0.01)
            if not ready_file.exists():
                sp.kill()
                _send_json_line(conn, {"ok": False, "error": "quic-server failed to bind"})
                return
            _send_json_line(conn, {"ok": True, "data_port": data_port})
            _recv_json_line(conn, timeout_s=timeout_s + 15.0)
            cli_done.write_text("1", encoding="utf-8")
            try:
                sp.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                sp.kill()
            sdata = json.loads(srv_out.read_text(encoding="utf-8")) if srv_out.exists() else {}
            _send_json_line(conn, {"ok": True, "server_stats": sdata})
            return

        # UDP modes: NAT-friendly punch! Server binds data_port and waits for a 4-byte HELLO
        # from the client so we learn the client's exact NAT-mapped (ip, port) before starting!
        punch_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        punch_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        punch_sock.bind((bind_ip, data_port))
        punch_sock.settimeout(12.0)
        _send_json_line(conn, {"ok": True, "data_port": data_port, "need_udp_punch": True})
        try:
            hello, peer_addr = punch_sock.recvfrom(64)
            punch_sock.sendto(b"PONG", peer_addr)
        except socket.timeout:
            punch_sock.close()
            _send_json_line(conn, {"ok": False, "error": "udp punch timeout"})
            return
        finally:
            punch_sock.close()

        # Wait until client's udp-client process has actually bound its local port
        # (critical on Windows where Python startup takes ~150-300ms and premature UDP triggers WSAECONNRESET).
        ready_msg = _recv_json_line(conn, timeout_s=15.0)
        if not ready_msg or ready_msg.get("cmd") != "udp_client_ready":
            _send_json_line(conn, {"ok": False, "error": "udp client did not signal ready"})
            return

        peer_host, peer_port = peer_addr[0], peer_addr[1]
        start_mono = time.perf_counter() + 0.03
        cmd = [
            sys.executable, str(ENDPOINT_CLI),
            "--role", "udp-server", "--trace", str(trace_path), "--mode", proto,
            "--config", str(cfg_path), "--bind", bind_ip, "--port", str(data_port),
            "--peer-host", peer_host, "--peer-port", str(peer_port),
            "--speed", f"{speed:.4f}", "--timeout-s", f"{timeout_s:.1f}",
            "--session-id", str(sid), "--start-mono", f"{start_mono:.6f}", "--out", str(srv_out),
        ]
        if paced:
            cmd.append("--paced")
        sp = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        _send_json_line(conn, {"ok": True, "udp_started": True})
        _recv_json_line(conn, timeout_s=timeout_s + 15.0)
        try:
            sp.wait(timeout=8.0)
        except subprocess.TimeoutExpired:
            sp.kill()
        sdata = json.loads(srv_out.read_text(encoding="utf-8")) if srv_out.exists() else {}
        _send_json_line(conn, {"ok": True, "server_stats": sdata})


def _ensure_quic_cert(cert_path: Path, key_path: Path) -> None:
    if cert_path.exists() and key_path.exists():
        return
    import datetime
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )


def run_server(bind_ip: str, ctrl_port: int, pmin: int, pmax: int, cfg_path: Path) -> int:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((bind_ip, ctrl_port))
    srv.listen(8)
    print(f"[F1/F2 SERVER] listening on {bind_ip}:{ctrl_port} (data ports {pmin}-{pmax})", flush=True)
    next_port = pmin
    while True:
        conn, addr = srv.accept()
        try:
            req = _recv_json_line(conn, timeout_s=15.0)
            if not req:
                continue
            if req.get("cmd") == "ping":
                _send_json_line(conn, {"ok": True, "ts": time.time()})
                continue
            if req.get("cmd") == "run_trial":
                port = next_port
                next_port = pmin if next_port >= pmax else next_port + 1
                _handle_server_trial(conn, req, bind_ip, port, cfg_path)
        except Exception as exc:
            try:
                _send_json_line(conn, {"ok": False, "error": str(exc)})
            except OSError:
                pass
        finally:
            conn.close()


# ===================================================================== CLIENT
def _run_client_one_socket(
    server_ip: str,
    ctrl_port: int,
    proto: str,
    paced: bool,
    trace_path: Path,
    tr: T.Trace,
    cfg: C.ControllerConfig,
    cfg_path: Path,
    speed: float,
    timeout_s: float,
    sid: int,
) -> Tuple[M.SessionLog, Dict[str, Any], float]:
    t_wall0 = time.perf_counter()
    gen = tr.gen_times(speed)
    n = len(gen)

    conn = socket.create_connection((server_ip, ctrl_port), timeout=15.0)
    try:
        _send_json_line(conn, {
            "cmd": "run_trial",
            "protocol": proto,
            "paced": paced,
            "trace": trace_path.name,
            "speed": speed,
            "timeout_s": timeout_s,
            "session_id": sid,
        })
        resp = _recv_json_line(conn, timeout_s=20.0)
        if not resp or not resp.get("ok"):
            raise RuntimeError(f"Server error: {resp}")
        data_port = int(resp["data_port"])

        with tempfile.TemporaryDirectory(prefix="f12_cli_") as td:
            tdp = Path(td)
            cli_out = tdp / "cli.json"
            ready = tdp / "ready"

            if proto.startswith("tcp_"):
                cmd = [
                    sys.executable, str(ENDPOINT_CLI),
                    "--role", "tcp-client", "--trace", str(trace_path),
                    "--peer-host", server_ip, "--peer-port", str(data_port),
                    "--speed", f"{speed:.4f}", "--timeout-s", f"{timeout_s:.1f}", "--out", str(cli_out),
                ]
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout_s + 15.0, check=False)
                _send_json_line(conn, {"cmd": "client_done"})
                fin = _recv_json_line(conn, timeout_s=20.0) or {}
                sstats = fin.get("server_stats") or {}
                cdata = json.loads(cli_out.read_text(encoding="utf-8")) if cli_out.exists() else {}
                arr = M.in_order_times(cdata.get("first_arrival", [None] * n))
                app_bytes = int(sstats.get("app_bytes", 0))
                retx = int(sstats.get("retx_packets", 0))
                pkts_sent = int(sstats.get("packets_sent", n + 1 + retx))
                wb = int(sstats.get("wire_bytes", app_bytes + pkts_sent * 52 if app_bytes > 0 else n * 84))
                sstats.setdefault("token_entries", n + retx)
                log = M.SessionLog(0.0, gen, arr, wb, tr.payload_bytes())
                return log, sstats, time.perf_counter() - t_wall0

            if proto.startswith("quic_"):
                cmd = [
                    sys.executable, str(QUIC_ENDPOINT),
                    "--role", "quic-client", "--trace", str(trace_path),
                    "--peer-host", server_ip, "--peer-port", str(data_port),
                    "--speed", f"{speed:.4f}", "--timeout-s", f"{timeout_s:.1f}", "--out", str(cli_out),
                ]
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout_s + 15.0, check=False)
                _send_json_line(conn, {"cmd": "client_done"})
                fin = _recv_json_line(conn, timeout_s=20.0) or {}
                sstats = fin.get("server_stats") or {}
                cdata = json.loads(cli_out.read_text(encoding="utf-8")) if cli_out.exists() else {}
                arr = M.in_order_times(cdata.get("first_arrival", [None] * n))
                retx = int(sstats.get("retx_packets", 0))
                wb = int(sstats.get("wire_bytes", n * 80))
                sstats.setdefault("token_entries", n + retx)
                log = M.SessionLog(0.0, gen, arr, wb, tr.payload_bytes())
                return log, sstats, time.perf_counter() - t_wall0

            # UDP NAT punch: bind ephemeral local port, send HELLO to server_ip:data_port,
            # receive PONG, then hand that exact local port to endpoint_cli udp-client!
            ps = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            ps.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            ps.bind(("0.0.0.0", 0))
            local_port = ps.getsockname()[1]
            ps.settimeout(3.0)
            for _ in range(4):
                ps.sendto(b"HELO", (server_ip, data_port))
                try:
                    data, _ = ps.recvfrom(64)
                    if data == b"PONG":
                        break
                except socket.timeout:
                    continue
            ps.close()

            start_mono = time.perf_counter() + 0.05
            cmd = [
                sys.executable, str(ENDPOINT_CLI),
                "--role", "udp-client", "--trace", str(trace_path), "--mode", proto,
                "--config", str(cfg_path), "--bind", "0.0.0.0", "--port", str(local_port),
                "--peer-host", server_ip, "--peer-port", str(data_port),
                "--speed", f"{speed:.4f}", "--timeout-s", f"{timeout_s:.1f}",
                "--session-id", str(sid), "--start-mono", f"{start_mono:.6f}",
                "--ready-file", str(ready), "--out", str(cli_out),
            ]
            if paced:
                cmd.append("--paced")
            cp = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            dl = time.perf_counter() + 10.0
            while not ready.exists() and time.perf_counter() < dl and cp.poll() is None:
                time.sleep(0.01)
            _send_json_line(conn, {"cmd": "udp_client_ready"})
            _recv_json_line(conn, timeout_s=15.0)  # udp_started ack
            try:
                cp.wait(timeout=timeout_s + 15.0)
            except subprocess.TimeoutExpired:
                cp.kill()
            try:
                _send_json_line(conn, {"cmd": "client_done"})
                fin = _recv_json_line(conn, timeout_s=20.0) or {}
            except OSError:
                fin = {}
            sstats = fin.get("server_stats") or {}
            cdata = json.loads(cli_out.read_text(encoding="utf-8")) if cli_out.exists() else {}
            disp = [float("inf") if x is None else float(x) for x in cdata.get("display_t", [None] * n)]
            wb = int(sstats.get("wire_bytes", n * 52))
            log = M.SessionLog(0.0, gen, disp, wb, tr.payload_bytes())
            return log, sstats, time.perf_counter() - t_wall0
    finally:
        conn.close()


def _append_fsync(csv_path: Path, rows: List[Dict[str, Any]]) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    need_hdr = (not csv_path.exists()) or csv_path.stat().st_size == 0
    with open(csv_path, "a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELD_COLUMNS)
        if need_hdr:
            w.writeheader()
        w.writerows(rows)
        fh.flush()
        os.fsync(fh.fileno())


def _summarize_field(csv_path: Path, out_summary: Path) -> None:
    if not csv_path.exists():
        return
    with open(csv_path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    groups: Dict[Tuple[str, str, str], List[Dict[str, str]]] = defaultdict(list)
    for r in rows:
        groups[(r["network_tag"], r["display_mode"], r["protocol"])].append(r)
    out_rows = []
    for (tag, dm, pr), rs in sorted(groups.items()):
        n = len(rs)
        stalls = [float(x["stall_ratio"]) * 100.0 for x in rs]
        mu, lo, hi = ST.bootstrap_ci95(stalls, n_boot=5000, seed=42)
        k_st = sum(1 for x in rs if float(x["any_stall"]) > 0.5)
        out_rows.append({
            "network_tag": tag,
            "display_mode": dm,
            "protocol": pr,
            "n": n,
            "stall_mean_pct": f"{mu:.4f}",
            "stall_ci_lo_pct": f"{lo:.4f}",
            "stall_ci_hi_pct": f"{hi:.4f}",
            "stalled_runs": k_st,
            "stall_prob_ub95_pct": f"{ST.zero_event_upper_bound_95(n, k_st) * 100.0:.2f}",
            "red_mean": f"{sum(float(x['redundancy']) for x in rs) / n:.4f}",
            "wire_bpt_mean": f"{sum(float(x['wire_bytes_per_token']) for x in rs) / n:.2f}",
            "ttft_mean_ms": f"{sum(float(x['ttft_s']) * 1000.0 for x in rs) / n:.1f}",
            "delivered_mean": f"{sum(float(x['delivered_fraction']) for x in rs) / n:.4f}",
        })
    if out_rows:
        with open(out_summary, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(out_rows[0].keys()))
            w.writeheader()
            w.writerows(out_rows)
            fh.flush()
            os.fsync(fh.fileno())


def run_client(args: argparse.Namespace) -> int:
    csv_path = Path(args.out_csv)
    sum_path = csv_path.with_name(csv_path.stem.replace("_runs", "") + "_summary.csv")
    cfg_path = Path(args.config)
    cfg = C.ControllerConfig.from_json(cfg_path)
    protos = [p.strip() for p in args.protocols.split(",") if p.strip()]
    traces = _list_medium_traces()

    done: Set[Tuple[str, str, str, int]] = set()
    if csv_path.exists():
        with open(csv_path, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                done.add((r["network_tag"], r["protocol"], r["display_mode"], int(r["trial"])))

    rng = random.Random(args.seed)
    print(f"[F1/F2 CLIENT] server={args.server_ip}:{args.ctrl_port} tag={args.network_tag} trials={args.trials} protos={protos}", flush=True)

    for tr_i in range(args.trials):
        order = list(protos)
        rng.shuffle(order)  # interleaved randomized order prevents time-of-day wireless bias
        tpath = traces[tr_i % len(traces)]
        tr = T.load_trace(tpath)
        gen = tr.gen_times(args.speed)
        n = len(gen)
        ideal = M.ideal_from_trace(gen, 0.025)
        trace_rate = tr.mean_rate_tps() * args.speed
        disp_rate = max(1.0, cfg.display_rate_ratio * trace_rate)

        for pr in order:
            need = [dm for dm in ("raw", "paced") if (args.network_tag, pr, dm, tr_i) not in done]
            if not need:
                continue
            modes_to_run = [[dm] for dm in need] if pr in BUFFER_AWARE_PROTOS else [need]
            for mlist in modes_to_run:
                run_paced = (mlist == ["paced"]) and (pr in BUFFER_AWARE_PROTOS)
                sid = (tr_i * 97 + hash(pr) + (1 if run_paced else 0)) & 0xFFFF
                log = sstats = wall = None
                for attempt in range(1, 5):
                    try:
                        log, sstats, wall = _run_client_one_socket(
                            args.server_ip, args.ctrl_port, pr, run_paced,
                            tpath, tr, cfg, cfg_path, args.speed, args.timeout_s, sid,
                        )
                        break
                    except (OSError, RuntimeError) as exc:
                        print(f"  [F1/F2 t={tr_i:2d}] {pr} attempt {attempt}/4 error: {exc}; retrying in 2s...", flush=True)
                        time.sleep(2.0)
                if log is None:
                    print(f"  [F1/F2 t={tr_i:2d}] {pr} skipped after 4 failed control-channel attempts", flush=True)
                    continue
                tok_entries = int(sstats.get("token_entries", n))
                red = tok_entries / max(1, n) - 1.0
                wbpt = log.bytes_sent / max(1, n)
                rows_out = []
                ts_now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

                for dm in mlist:
                    if dm == "paced" and not run_paced:
                        pr_res = pacer.pace_timeline_online(log.display_t, display_rate_ratio=cfg.display_rate_ratio, prebuf_ms=cfg.prebuf_ms)
                        use_log = M.SessionLog(0.0, gen, pr_res.display_t, log.bytes_sent, tr.payload_bytes())
                        span_s = max(1e-9, pr_res.display_t[-1] - pr_res.display_t[0]) if len(pr_res.display_t) >= 2 else 1.0
                        underrun_r = pr_res.underrun_time_s / span_s
                    else:
                        use_log = log
                        underrun_r = 0.0
                    m = M.compute_metrics(use_log, ideal)
                    rows_out.append({
                        "exp": "F1_F2",
                        "network_tag": args.network_tag,
                        "server_ip": args.server_ip,
                        "protocol": pr,
                        "display_mode": dm,
                        "trial": tr_i,
                        "trace": tpath.name,
                        "stall_ratio": f"{m['stall_ratio']:.6f}",
                        "any_stall": int(m["any_stall"]),
                        "underrun_ratio": f"{underrun_r:.6f}",
                        "stall_count": int(m["stall_count"]),
                        "max_stall_s": f"{m['max_stall_s']:.6f}",
                        "gap_p95_ms": f"{m['gap_p95_ms']:.3f}",
                        "gap_p99_ms": f"{m['gap_p99_ms']:.3f}",
                        "qoe": f"{m['qoe']:.6f}",
                        "ttft_s": f"{m['ttft_s']:.6f}",
                        "ttlt_s": f"{m['ttlt_s']:.6f}",
                        "redundancy": f"{red:.5f}",
                        "wire_bytes_per_token": f"{wbpt:.3f}",
                        "delivered_fraction": f"{m['delivered_fraction']:.5f}",
                        "wall_s": f"{wall:.3f}",
                        "timestamp_utc": ts_now,
                    })
                _append_fsync(csv_path, rows_out)
                r0 = rows_out[-1]
                print(
                    f"  [F1/F2 t={tr_i:2d}] {pr:13s}/{r0['display_mode']:5s} "
                    f"stall={float(r0['stall_ratio'])*100:5.2f}% red={float(r0['redundancy']):.2f}x "
                    f"wire={float(r0['wire_bytes_per_token']):5.1f} deliv={r0['delivered_fraction']}",
                    flush=True,
                )

    _summarize_field(csv_path, sum_path)
    print(f"Saved {csv_path} & {sum_path}", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--role", choices=["server", "client"], required=True)
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--server-ip", default="127.0.0.1")
    ap.add_argument("--ctrl-port", type=int, default=9000)
    ap.add_argument("--data-port-min", type=int, default=9001)
    ap.add_argument("--data-port-max", type=int, default=9050)
    ap.add_argument("--network-tag", default="eduroam_wifi")
    ap.add_argument("--protocols", default=",".join(DEFAULT_PROTOS))
    ap.add_argument("--trials", type=int, default=20)
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--timeout-s", type=float, default=45.0)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--config", default=str(ROOT / "configs" / "b1_tuned.json"))
    ap.add_argument("--out-csv", default=str(OUT_DIR / "f1_f2_field_runs.csv"))
    args = ap.parse_args()

    if args.role == "server":
        return run_server(args.bind, args.ctrl_port, args.data_port_min, args.data_port_max, Path(args.config))
    return run_client(args)


if __name__ == "__main__":
    raise SystemExit(main())
