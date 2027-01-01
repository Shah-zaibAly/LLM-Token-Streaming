"""Crash-safe, dual-boot-safe, parallel, resumable Tier 1 publication runner.

All results are written row-by-row with flush + fsync under `results_pub/` so
you can press Ctrl-C at any time (e.g. to reboot into Windows) without losing
any completed runs. Re-running the exact same command resumes seamlessly.

Usage:
    python3 experiments/pub_runner.py --status
    python3 experiments/pub_runner.py --stage a4 --workers 4
    python3 experiments/pub_runner.py --stage a1_a2 --workers 4
    python3 experiments/pub_runner.py --stage b1 --config configs/pub_controller.json --workers 4
    python3 experiments/pub_runner.py --summarize
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT_DIR = ROOT / "results_pub"
NETNS_SCRIPT = HERE / "netns_setup.sh"
NETEM_LO_SCRIPT = HERE / "netem_setup.sh"
ENDPOINT_CLI = ROOT / "src" / "endpoint_cli.py"

sys.path.insert(0, str(ROOT / "src"))

import controller as C
import metrics as M
import netmodel as N
import pacer
import realrun
import sim as S
import stats as ST
import tcp_sse
import tokentrace as T

TIER1_CONDS = [1, 4, 6, 7, 10, 11]
A1_A2_PROTOS = ["tcp_cubic", "tcp_bbr", "retx_only", "dup", "fixed2", "fixed4", "eloquent", "full"]
A1_A2_B1_PROTOS = A1_A2_PROTOS + ["b1"]
D1_CONDS = [6, 7, 10]
D1_RATES = [20.0, 35.0, 50.0]
D1_PROTOS = ["tcp_cubic", "tcp_bbr", "retx_only", "dup", "eloquent", "b1_tuned"]
A4_PROTOS = ["tcp_cubic", "eloquent", "full"]
A4_LINK_CONFIGS: List[Tuple[str, str, str, int]] = [
    # (name, transport, shaper, limit)
    ("lo_netem_1000", "lo", "netem_rate", 1000),
    ("veth_netem_1000", "veth", "netem_rate", 1000),
    ("veth_tbf_1000", "veth", "tbf_root", 1000),
    ("veth_tbf_50", "veth", "tbf_root", 50),
]

FIELDNAMES = [
    "exp",
    "link_cfg",
    "cond",
    "cond_label",
    "protocol",
    "display_mode",
    "trial",
    "trace",
    "stall_ratio",
    "any_stall",
    "underrun_ratio",
    "stall_count",
    "max_stall_s",
    "gap_p95_ms",
    "gap_p99_ms",
    "qoe",
    "qoe_paced",
    "late_share",
    "ttft_s",
    "ttlt_s",
    "jitter_ms",
    "redundancy",
    "wire_bytes_per_token",
    "delivered_fraction",
    "mean_k",
    "peak_buffer_ms",
    "retx_packets",
    "wall_s",
]

STOP_EVENT = threading.Event()
WRITE_LOCK = threading.Lock()


def _install_signal_handlers() -> None:
    def _handler(signum, _frame):
        if not STOP_EVENT.is_set():
            print(f"\n[pub_runner] Signal {signum} received — finishing in-flight trials, flushing disk, cleaning up namespaces...", flush=True)
            STOP_EVENT.set()

    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)


def _sudo(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    full = ["sudo", "-n"] + cmd if os.geteuid() != 0 else list(cmd)
    return subprocess.run(full, check=check, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _cleanup_network() -> None:
    try:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)
    except Exception:
        pass
    try:
        _sudo(["bash", str(NETEM_LO_SCRIPT), "lo", "clear"], check=False)
    except Exception:
        pass


def _medium_traces() -> List[Tuple[Path, T.Trace]]:
    tdir = ROOT / "traces"
    files = sorted(tdir.glob("*_medium_*.json"))
    if not files:
        files = sorted((ROOT / "traces_synthetic").glob("*_medium_*.json"))
    return [(p, T.load_trace(p)) for p in files]


def _apply_shared_pacer(res: S.RunResult, trace: T.Trace, cond: N.Condition, cfg: C.ControllerConfig, speed: float) -> S.RunResult:
    trace_rate = trace.mean_rate_tps() * speed
    display_rate = max(1.0, cfg.display_rate_ratio * trace_rate) if trace_rate > 0 else 20.0
    pr = pacer.pace_timeline(res.log.display_t, display_rate, cfg.prebuf_ms)
    paced_log = M.SessionLog(
        request_t=res.log.request_t,
        gen_t=list(res.log.gen_t),
        display_t=pr.display_t,
        bytes_sent=res.log.bytes_sent,
        unique_bytes=res.log.unique_bytes,
    )
    extra = dict(res.extra)
    pm = M.compute_paced_metrics(
        paced_log,
        display_rate,
        cond.rtt_ms / 2000.0,
        underrun_count=pr.underrun_count,
        underrun_time_s=pr.underrun_time_s,
    )
    extra.update(pm)
    extra["prebuf_chosen_ms"] = float(cfg.prebuf_ms)
    extra["peak_buffer_ms"] = float(pr.peak_buffer_ms)
    return S.RunResult(paced_log, res.ideal_t, extra, res.traces)


def _apply_online_pacer(res: S.RunResult, trace: T.Trace, cond: N.Condition, cfg: C.ControllerConfig, speed: float) -> S.RunResult:
    """Apply the strictly causal online pacer (D2: no trace_rate given)."""
    trace_rate = trace.mean_rate_tps() * speed
    display_rate = max(1.0, cfg.display_rate_ratio * trace_rate) if trace_rate > 0 else 20.0
    pr = pacer.pace_timeline_online(res.log.display_t, display_rate_ratio=cfg.display_rate_ratio, prebuf_ms=cfg.prebuf_ms)
    paced_log = M.SessionLog(
        request_t=res.log.request_t,
        gen_t=list(res.log.gen_t),
        display_t=pr.display_t,
        bytes_sent=res.log.bytes_sent,
        unique_bytes=res.log.unique_bytes,
    )
    extra = dict(res.extra)
    pm = M.compute_paced_metrics(
        paced_log,
        display_rate,
        cond.rtt_ms / 2000.0,
        underrun_count=pr.underrun_count,
        underrun_time_s=pr.underrun_time_s,
    )
    extra.update(pm)
    extra["prebuf_chosen_ms"] = float(cfg.prebuf_ms)
    extra["peak_buffer_ms"] = float(pr.peak_buffer_ms)
    return S.RunResult(paced_log, res.ideal_t, extra, res.traces)


def _run_in_netns(
    worker_id: int,
    proto: str,
    paced: bool,
    trace_path: Path,
    trace: T.Trace,
    cond: N.Condition,
    cfg: C.ControllerConfig,
    cfg_path: Optional[Path],
    speed: float,
    timeout_s: float,
    trial: int,
) -> Tuple[S.RunResult, float]:
    """Run one protocol trial across isolated namespaces pub_s{w} <-> pub_c{w}."""
    ns_s = f"pub_s{worker_id}"
    ns_c = f"pub_c{worker_id}"
    ip_s = f"10.201.{worker_id}.1"
    ip_c = f"10.201.{worker_id}.2"
    prefix_s = (["sudo", "-n"] if os.geteuid() != 0 else []) + ["ip", "netns", "exec", ns_s, sys.executable, str(ENDPOINT_CLI)]
    prefix_c = (["sudo", "-n"] if os.geteuid() != 0 else []) + ["ip", "netns", "exec", ns_c, sys.executable, str(ENDPOINT_CLI)]

    t_wall0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix=f"pub_w{worker_id}_") as td:
        tdp = Path(td)
        ready_f = tdp / "ready"
        srv_out = tdp / "srv.json"
        cli_out = tdp / "cli.json"
        gen = trace.gen_times(speed)
        n = len(gen)
        lag = cond.rtt_ms / 2000.0
        ideal = M.ideal_from_trace(gen, lag)

        if proto in ("tcp_cubic", "tcp_bbr"):
            cc = "bbr" if proto == "tcp_bbr" else "cubic"
            srv_cmd = prefix_s + [
                "--role", "tcp-server",
                "--trace", str(trace_path),
                "--cc", cc,
                "--bind", ip_s,
                "--port", "0",
                "--speed", str(speed),
                "--rtt-ms", str(cond.rtt_ms),
                "--timeout-s", str(timeout_s),
                "--ready-file", str(ready_f),
                "--out", str(srv_out),
            ]
            srv_p = subprocess.Popen(srv_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                dl = time.perf_counter() + 5.0
                while not ready_f.exists() and time.perf_counter() < dl:
                    if srv_p.poll() is not None:
                        break
                    time.sleep(0.01)
                bound_port = int(ready_f.read_text(encoding="utf-8").strip()) if ready_f.exists() else 19100
                start_mono = time.perf_counter() + 0.05
                cli_cmd = prefix_c + [
                    "--role", "tcp-client",
                    "--trace", str(trace_path),
                    "--peer-host", ip_s,
                    "--peer-port", str(bound_port),
                    "--speed", str(speed),
                    "--rtt-ms", str(cond.rtt_ms),
                    "--timeout-s", str(timeout_s),
                    "--start-mono", f"{start_mono:.6f}",
                    "--out", str(cli_out),
                ]
                cli_p = subprocess.Popen(cli_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    cli_p.wait(timeout=timeout_s + 10.0)
                except subprocess.TimeoutExpired:
                    cli_p.kill()
                finally:
                    if cli_p.poll() is None:
                        cli_p.kill()
                try:
                    srv_p.wait(timeout=10.0)
                except subprocess.TimeoutExpired:
                    srv_p.kill()
            finally:
                if srv_p.poll() is None:
                    srv_p.kill()

            srv_data = json.loads(srv_out.read_text(encoding="utf-8")) if srv_out.exists() else {}
            cli_data = json.loads(cli_out.read_text(encoding="utf-8")) if cli_out.exists() else {}
            first_arrival = cli_data.get("first_arrival", [None] * n)
            display = M.in_order_times(first_arrival)
            app_bytes = int(srv_data.get("app_bytes", 0))
            retx = int(srv_data.get("retx_packets", 0))
            pkts_sent = int(srv_data.get("packets_sent", n + 1))
            wire_bytes = app_bytes + pkts_sent * S.TCP_HDR
            log = M.SessionLog(
                request_t=0.0,
                gen_t=list(gen),
                display_t=display,
                bytes_sent=wire_bytes,
                unique_bytes=trace.payload_bytes(),
            )
            extra: Dict[str, float] = {
                "packets": float(pkts_sent),
                "token_entries": float(n + retx),
                "wire_bytes": float(wire_bytes),
                "retx_packets": float(retx),
                "underrun_count": 0.0,
                "underrun_time_s": 0.0,
                "underrun_ratio": 0.0,
                "mean_k": 0.0,
                "peak_buffer_ms": 0.0,
            }
            trace_rate = trace.mean_rate_tps() * speed
            display_rate = max(1.0, cfg.display_rate_ratio * trace_rate) if trace_rate > 0 else 20.0
            extra["qoe_paced"] = M.qoe(display, M.ideal_from_speed(0.0, gen[0] + lag, display_rate, n))
            return S.RunResult(log, ideal, extra, {}), time.perf_counter() - t_wall0

        # UDP protocol
        session_id = (cond.id * 100 + trial * 2 + (1 if paced else 0)) & 0xFFFF
        start_mono = time.perf_counter() + 0.12
        cli_cmd = prefix_c + [
            "--role", "udp-client",
            "--trace", str(trace_path),
            "--mode", proto,
            "--bind", ip_c,
            "--port", "0",
            "--speed", str(speed),
            "--rtt-ms", str(cond.rtt_ms),
            "--timeout-s", str(timeout_s),
            "--session-id", str(session_id),
            "--start-mono", f"{start_mono:.6f}",
            "--ready-file", str(ready_f),
            "--out", str(cli_out),
        ]
        if cfg_path is not None:
            cli_cmd += ["--config", str(cfg_path)]
        if paced:
            cli_cmd.append("--paced")

        cli_p = subprocess.Popen(cli_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            dl = time.perf_counter() + 5.0
            while not ready_f.exists() and time.perf_counter() < dl:
                if cli_p.poll() is not None:
                    break
                time.sleep(0.01)
            bound_port = int(ready_f.read_text(encoding="utf-8").strip()) if ready_f.exists() else 19100

            srv_cmd = prefix_s + [
                "--role", "udp-server",
                "--trace", str(trace_path),
                "--mode", proto,
                "--bind", ip_s,
                "--peer-host", ip_c,
                "--peer-port", str(bound_port),
                "--speed", str(speed),
                "--rtt-ms", str(cond.rtt_ms),
                "--timeout-s", str(timeout_s),
                "--session-id", str(session_id),
                "--start-mono", f"{start_mono:.6f}",
                "--out", str(srv_out),
            ]
            if cfg_path is not None:
                srv_cmd += ["--config", str(cfg_path)]
            if paced:
                srv_cmd.append("--paced")

            srv_p = subprocess.Popen(srv_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                srv_p.wait(timeout=timeout_s + 10.0)
            except subprocess.TimeoutExpired:
                srv_p.kill()
            finally:
                if srv_p.poll() is None:
                    srv_p.kill()
            try:
                cli_p.wait(timeout=timeout_s + 10.0)
            except subprocess.TimeoutExpired:
                cli_p.kill()
        finally:
            if cli_p.poll() is None:
                cli_p.kill()

        srv_data = json.loads(srv_out.read_text(encoding="utf-8")) if srv_out.exists() else {}
        cli_data = json.loads(cli_out.read_text(encoding="utf-8")) if cli_out.exists() else {}
        raw_disp = cli_data.get("display_t", [None] * n)
        display = [math.inf if d is None else float(d) for d in raw_disp]
        wire_bytes = int(srv_data.get("wire_bytes", 0))
        log = M.SessionLog(
            request_t=0.0,
            gen_t=list(gen),
            display_t=display,
            bytes_sent=wire_bytes,
            unique_bytes=trace.payload_bytes(),
        )
        display_rate = float(cli_data.get("display_rate_tps", 20.0))
        extra = {
            "packets": float(srv_data.get("packets", n)),
            "token_entries": float(srv_data.get("token_entries", n)),
            "wire_bytes": float(wire_bytes),
            "retx_packets": float(srv_data.get("retx_packets", 0)),
            "redundancy_dropped_by_bucket": float(srv_data.get("redundancy_dropped_by_bucket", 0)),
            "feedbacks_sent": float(cli_data.get("feedbacks_sent", 0)),
            "prebuf_chosen_ms": float(cli_data.get("prebuf_chosen_ms", 0.0)),
            "peak_buffer_ms": float(cli_data.get("peak_buffer_ms", 0.0)),
            "mean_k": float(srv_data.get("mean_k", 0.0)),
        }
        if paced:
            pm = M.compute_paced_metrics(
                log,
                display_rate,
                lag,
                underrun_count=int(cli_data.get("underrun_count", 0)),
                underrun_time_s=float(cli_data.get("underrun_time_s", 0.0)),
            )
            extra.update(pm)
        else:
            extra["underrun_count"] = 0.0
            extra["underrun_time_s"] = 0.0
            extra["underrun_ratio"] = 0.0
            extra["qoe_paced"] = M.qoe(display, M.ideal_from_speed(0.0, gen[0] + lag, display_rate, n))
        return S.RunResult(log, ideal, extra, {}), time.perf_counter() - t_wall0


def _result_to_row(
    exp: str,
    link_cfg: str,
    cond: N.Condition,
    proto: str,
    dmode: str,
    trial: int,
    trace_name: str,
    res: S.RunResult,
    wall_s: float,
) -> Dict[str, Any]:
    m = res.metrics()
    return {
        "exp": exp,
        "link_cfg": link_cfg,
        "cond": cond.id,
        "cond_label": cond.label(),
        "protocol": proto,
        "display_mode": dmode,
        "trial": trial,
        "trace": trace_name,
        "stall_ratio": f"{m['stall_ratio']:.6f}",
        "any_stall": f"{m['any_stall']:.0f}",
        "underrun_ratio": f"{m.get('underrun_ratio', 0.0):.6f}",
        "stall_count": f"{m['stall_count']:.0f}",
        "max_stall_s": f"{m['max_stall_s']:.6f}",
        "gap_p95_ms": f"{m['gap_p95_ms']:.3f}",
        "gap_p99_ms": f"{m['gap_p99_ms']:.3f}",
        "qoe": f"{m['qoe']:.6f}",
        "qoe_paced": f"{m.get('qoe_paced', 0.0):.6f}",
        "late_share": f"{m['late_share']:.6f}",
        "ttft_s": f"{m['ttft_s']:.6f}",
        "ttlt_s": f"{m['ttlt_s']:.6f}",
        "jitter_ms": f"{m['jitter_ms']:.4f}",
        "redundancy": f"{m['redundancy']:.5f}",
        "wire_bytes_per_token": f"{m['wire_bytes_per_token']:.3f}",
        "delivered_fraction": f"{m['delivered_fraction']:.5f}",
        "mean_k": f"{m.get('mean_k', 0.0):.4f}",
        "peak_buffer_ms": f"{m.get('peak_buffer_ms', 0.0):.2f}",
        "retx_packets": f"{res.extra.get('retx_packets', 0.0):.0f}",
        "wall_s": f"{wall_s:.3f}",
    }


def _load_done_keys(csv_path: Path) -> Set[Tuple[str, str, int, str, str, int]]:
    done: Set[Tuple[str, str, int, str, str, int]] = set()
    if not csv_path.exists():
        return done
    with open(csv_path, "r", newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            try:
                done.add((r["exp"], r["link_cfg"], int(r["cond"]), r["protocol"], r["display_mode"], int(r["trial"])))
            except Exception:
                continue
    return done


def _append_rows_fsync(csv_path: Path, rows: List[Dict[str, Any]]) -> None:
    if not rows:
        return
    with WRITE_LOCK:
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        need_header = (not csv_path.exists()) or csv_path.stat().st_size == 0
        with open(csv_path, "a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=FIELDNAMES)
            if need_header:
                w.writeheader()
            w.writerows(rows)
            fh.flush()
            os.fsync(fh.fileno())


def _is_buffer_aware(proto: str) -> bool:
    return proto in (
        "full", "b1", "b1_tuned", "b1_tuned_rg", "b1_tfrc", "b1_tfrc_split",
        "b1_no_burst", "b1_no_buf", "b1_no_holes", "b1_no_bucket",
    )


def _run_stage_a4(workers: int, trials: int, cfg_path: Path) -> None:
    csv_path = OUT_DIR / "a4_cond11_runs.csv"
    done = _load_done_keys(csv_path)
    cfg = C.ControllerConfig.from_json(cfg_path)
    traces = _medium_traces()
    cond = N.condition_by_id(11)
    total_expected = len(A4_LINK_CONFIGS) * len(A4_PROTOS) * trials
    done_now = sum(1 for k in done if k[0] == "A4")
    print(f"\n=== Stage A4 (Condition #11 raw mismatch): {done_now}/{total_expected} already saved ===", flush=True)
    if done_now >= total_expected:
        print("Stage A4 already complete.", flush=True)
        return

    # 1. Run loopback arm sequentially on host `lo`
    lo_jobs = [
        (proto, trial)
        for trial in range(trials)
        for proto in A4_PROTOS
        if ("A4", "lo_netem_1000", 11, proto, "raw", trial) not in done
    ]
    if lo_jobs and not STOP_EVENT.is_set():
        print(f"[A4] Applying Condition 11 on lo ({len(lo_jobs)} trials left)...", flush=True)
        _sudo(["bash", str(NETEM_LO_SCRIPT), "lo", "11"])
        try:
            for idx, (proto, trial) in enumerate(lo_jobs, 1):
                if STOP_EVENT.is_set():
                    break
                tpath, tr = traces[trial % len(traces)]
                t0 = time.perf_counter()
                if proto == "tcp_cubic":
                    res = tcp_sse.run_tcp_real(tr, cc="cubic", speed=1.0, rtt_ms=cond.rtt_ms, timeout_s=45.0)
                else:
                    res = realrun.run_udp_real(tr, proto, cfg=cfg, speed=1.0, rtt_ms=cond.rtt_ms, timeout_s=45.0, session_id=(1100 + trial) & 0xFFFF, paced=False)
                wall = time.perf_counter() - t0
                row = _result_to_row("A4", "lo_netem_1000", cond, proto, "raw", trial, tpath.name, res, wall)
                _append_rows_fsync(csv_path, [row])
                if idx % 10 == 0 or idx == len(lo_jobs):
                    print(f"  [A4 lo] {idx}/{len(lo_jobs)} | {proto} t={trial} stall={float(row['stall_ratio'])*100:.2f}% deliv={row['delivered_fraction']}", flush=True)
        finally:
            _sudo(["bash", str(NETEM_LO_SCRIPT), "lo", "clear"], check=False)

    # 2. Run the 3 veth arms in parallel across `workers` isolated namespaces
    veth_cfgs = [c for c in A4_LINK_CONFIGS if c[1] == "veth"]
    remaining_veth = [
        (name, shaper, limit, proto, trial)
        for (name, _tr, shaper, limit) in veth_cfgs
        for trial in range(trials)
        for proto in A4_PROTOS
        if ("A4", name, 11, proto, "raw", trial) not in done
    ]
    if not remaining_veth or STOP_EVENT.is_set():
        return

    _sudo(["bash", str(NETNS_SCRIPT), "create", str(workers)])
    try:
        for (name, _tr, shaper, limit) in veth_cfgs:
            if STOP_EVENT.is_set():
                break
            jobs = [
                (proto, trial)
                for trial in range(trials)
                for proto in A4_PROTOS
                if ("A4", name, 11, proto, "raw", trial) not in done
            ]
            if not jobs:
                continue
            print(f"[A4] Running {name} (shaper={shaper}, limit={limit}, {len(jobs)} runs across {workers} workers)...", flush=True)
            for w in range(workers):
                _sudo(["bash", str(NETNS_SCRIPT), "apply", str(w), "11", shaper, str(limit)])

            q_idx = [0]
            q_lock = threading.Lock()
            completed = [0]

            def _worker(wid: int) -> None:
                while not STOP_EVENT.is_set():
                    with q_lock:
                        if q_idx[0] >= len(jobs):
                            return
                        proto, trial = jobs[q_idx[0]]
                        q_idx[0] += 1
                    tpath, tr = traces[trial % len(traces)]
                    res, wall = _run_in_netns(wid, proto, False, tpath, tr, cond, cfg, cfg_path, 1.0, 45.0, trial)
                    row = _result_to_row("A4", name, cond, proto, "raw", trial, tpath.name, res, wall)
                    _append_rows_fsync(csv_path, [row])
                    with q_lock:
                        completed[0] += 1
                        c = completed[0]
                    if c % 15 == 0 or c == len(jobs):
                        print(f"  [A4 {name}] {c}/{len(jobs)} | {proto} t={trial} stall={float(row['stall_ratio'])*100:.2f}% deliv={row['delivered_fraction']}", flush=True)

            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(_worker, w) for w in range(workers)]
                for f in as_completed(futs):
                    f.result()
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)


def _run_matrix_stage(
    exp_tag: str,
    protos: List[str],
    conds: List[int],
    trials: int,
    workers: int,
    cfg_path: Path,
    csv_path: Path,
    shaper: str = "netem_rate",
    limit: int = 1000,
) -> None:
    link_cfg = f"veth_{shaper}_{limit}"
    done = _load_done_keys(csv_path)
    cfg = C.ControllerConfig.from_json(cfg_path)
    traces = _medium_traces()

    total_rows = len(conds) * len(protos) * 2 * trials
    done_rows = sum(1 for k in done if k[0] == exp_tag and k[1] == link_cfg and k[2] in conds and k[3] in protos)
    print(f"\n=== Stage {exp_tag} ({link_cfg}): {done_rows}/{total_rows} rows already saved ===", flush=True)
    if done_rows >= total_rows:
        print(f"Stage {exp_tag} already complete.", flush=True)
        return

    _sudo(["bash", str(NETNS_SCRIPT), "create", str(workers)])
    try:
        for cid in conds:
            if STOP_EVENT.is_set():
                break
            cond = N.condition_by_id(cid)
            # Build socket-level jobs for this condition
            jobs: List[Tuple[str, int, List[str]]] = []
            for trial in range(trials):
                for proto in protos:
                    need = [dm for dm in ("raw", "paced") if (exp_tag, link_cfg, cid, proto, dm, trial) not in done]
                    if not need:
                        continue
                    if _is_buffer_aware(proto):
                        for dm in need:
                            jobs.append((proto, trial, [dm]))
                    else:
                        jobs.append((proto, trial, need))
            if not jobs:
                print(f"  [{exp_tag} cond #{cid}] complete, skipping.", flush=True)
                continue

            print(f"[{exp_tag}] Condition #{cid} ({cond.label()}): {len(jobs)} socket runs across {workers} workers...", flush=True)
            for w in range(workers):
                _sudo(["bash", str(NETNS_SCRIPT), "apply", str(w), str(cid), shaper, str(limit)])

            q_idx = [0]
            q_lock = threading.Lock()
            completed = [0]
            t_cond0 = time.perf_counter()

            def _worker(wid: int) -> None:
                while not STOP_EVENT.is_set():
                    with q_lock:
                        if q_idx[0] >= len(jobs):
                            return
                        proto, trial, modes_needed = jobs[q_idx[0]]
                        q_idx[0] += 1
                    tpath, tr = traces[trial % len(traces)]
                    rows_out: List[Dict[str, Any]] = []
                    if _is_buffer_aware(proto):
                        dm = modes_needed[0]
                        res, wall = _run_in_netns(wid, proto, dm == "paced", tpath, tr, cond, cfg, cfg_path, 1.0, 45.0, trial)
                        rows_out.append(_result_to_row(exp_tag, link_cfg, cond, proto, dm, trial, tpath.name, res, wall))
                    else:
                        raw_res, wall = _run_in_netns(wid, proto, False, tpath, tr, cond, cfg, cfg_path, 1.0, 45.0, trial)
                        if "raw" in modes_needed:
                            rows_out.append(_result_to_row(exp_tag, link_cfg, cond, proto, "raw", trial, tpath.name, raw_res, wall))
                        if "paced" in modes_needed:
                            paced_res = _apply_shared_pacer(raw_res, tr, cond, cfg, 1.0)
                            rows_out.append(_result_to_row(exp_tag, link_cfg, cond, proto, "paced", trial, tpath.name, paced_res, wall))
                    _append_rows_fsync(csv_path, rows_out)
                    with q_lock:
                        completed[0] += 1
                        c = completed[0]
                    if c % 20 == 0 or c == len(jobs):
                        elapsed = time.perf_counter() - t_cond0
                        eta = elapsed * (len(jobs) - c) / max(1, c)
                        r0 = rows_out[-1]
                        print(
                            f"  [{exp_tag} c#{cid}] {c}/{len(jobs)} ({elapsed:.0f}s, ETA {eta:.0f}s) | "
                            f"{proto}/{r0['display_mode']} t={trial} stall={float(r0['stall_ratio'])*100:.2f}% "
                            f"red={float(r0['redundancy']):.2f} deliv={r0['delivered_fraction']}",
                            flush=True,
                        )

            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(_worker, w) for w in range(workers)]
                for f in as_completed(futs):
                    f.result()
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)


def summarize_all() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    # 1. Summarize A4
    a4_csv = OUT_DIR / "a4_cond11_runs.csv"
    if a4_csv.exists():
        rows = list(csv.DictReader(open(a4_csv, "r", newline="", encoding="utf-8")))
        grp = defaultdict(list)
        for r in rows:
            grp[(r["link_cfg"], r["protocol"], r["display_mode"])].append(r)
        summ = []
        for (lcfg, proto, dm), rs in sorted(grp.items()):
            sr = [float(r["stall_ratio"]) for r in rs]
            any_s = [float(r["any_stall"]) for r in rs]
            red = [float(r["redundancy"]) for r in rs]
            deliv = [float(r["delivered_fraction"]) for r in rs]
            p99 = [float(r["gap_p99_ms"]) for r in rs]
            mu, lo, hi = ST.bootstrap_ci95(sr)
            k_stalled = sum(1 for v in any_s if v > 0.5)
            summ.append({
                "link_cfg": lcfg,
                "protocol": proto,
                "display_mode": dm,
                "n": len(rs),
                "stall_mean_pct": round(mu * 100, 3),
                "stall_ci_lo_pct": round(lo * 100, 3),
                "stall_ci_hi_pct": round(hi * 100, 3),
                "stalled_runs": k_stalled,
                "stall_prob_ub95_pct": round(ST.zero_event_upper_bound_95(len(rs), k_stalled) * 100, 2),
                "gap_p99_ms": round(sum(p99) / len(p99), 2),
                "redundancy": round(sum(red) / len(red), 3),
                "delivered_fraction": round(sum(deliv) / len(deliv), 4),
            })
        out_s = OUT_DIR / "a4_cond11_summary.csv"
        with open(out_s, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(summ[0]))
            w.writeheader()
            w.writerows(summ)
        print(f"\n=== A4 Summary ({out_s}) ===")
        print(f"{'link_cfg':18s} {'proto':10s} {'n':>2} {'stall% [boot 95% CI]':>24s} {'stalled':>8s} {'p99ms':>7s} {'red':>5s} {'deliv':>6s}")
        for d in summ:
            print(
                f"{d['link_cfg']:18s} {d['protocol']:10s} {d['n']:>2} "
                f"{d['stall_mean_pct']:6.2f}% [{d['stall_ci_lo_pct']:5.2f}, {d['stall_ci_hi_pct']:5.2f}] "
                f"{d['stalled_runs']:>2}/{d['n']:<2}({d['stall_prob_ub95_pct']:4.1f}%) "
                f"{d['gap_p99_ms']:7.1f} {d['redundancy']:5.2f} {d['delivered_fraction']:6.3f}"
            )

    # 2. Summarize Tier 1 Matrix (A1 + A2 + B1)
    m_csv = OUT_DIR / "tier1_matrix_runs.csv"
    if m_csv.exists():
        rows = list(csv.DictReader(open(m_csv, "r", newline="", encoding="utf-8")))
        grp = defaultdict(list)
        by_key: Dict[Tuple[int, str, str, int], Dict[str, str]] = {}
        for r in rows:
            grp[(int(r["cond"]), r["display_mode"], r["protocol"])].append(r)
            by_key[(int(r["cond"]), r["display_mode"], r["protocol"], int(r["trial"]))] = r

        summ = []
        for (cid, dm, proto), rs in sorted(grp.items()):
            sr = [float(r["stall_ratio"]) for r in rs]
            any_s = [float(r["any_stall"]) for r in rs]
            red = [float(r["redundancy"]) for r in rs]
            wb = [float(r["wire_bytes_per_token"]) for r in rs]
            ttft = [float(r["ttft_s"]) * 1000.0 for r in rs]
            ttlt = [float(r["ttlt_s"]) for r in rs]
            p95 = [float(r["gap_p95_ms"]) for r in rs]
            p99 = [float(r["gap_p99_ms"]) for r in rs]
            deliv = [float(r["delivered_fraction"]) for r in rs]
            mu, lo, hi = ST.bootstrap_ci95(sr)
            k_stalled = sum(1 for v in any_s if v > 0.5)
            summ.append({
                "cond": cid,
                "cond_label": rs[0]["cond_label"],
                "display_mode": dm,
                "protocol": proto,
                "n": len(rs),
                "stall_mean_pct": round(mu * 100, 3),
                "stall_ci_lo_pct": round(lo * 100, 3),
                "stall_ci_hi_pct": round(hi * 100, 3),
                "stalled_runs": k_stalled,
                "stall_prob_ub95_pct": round(ST.zero_event_upper_bound_95(len(rs), k_stalled) * 100, 2),
                "gap_p95_ms": round(sum(p95) / len(p95), 2),
                "gap_p99_ms": round(sum(p99) / len(p99), 2),
                "ttft_ms": round(sum(ttft) / len(ttft), 2),
                "ttlt_s": round(sum(ttlt) / len(ttlt), 3),
                "redundancy": round(sum(red) / len(red), 3),
                "wire_bytes_per_token": round(sum(wb) / len(wb), 2),
                "delivered_fraction": round(sum(deliv) / len(deliv), 4),
            })
        out_s = OUT_DIR / "tier1_matrix_summary.csv"
        with open(out_s, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(summ[0]))
            w.writeheader()
            w.writerows(summ)

        # Paired Wilcoxon + Holm tests: full (and b1/b1_tuned if present) vs every baseline
        paired_report: Dict[str, Any] = {}
        for anchor in ("full", "b1", "b1_tuned"):
            comps = []
            for cid in sorted({k[0] for k in grp}):
                for dm in ("raw", "paced"):
                    for base in ("tcp_cubic", "tcp_bbr", "retx_only", "dup", "fixed2", "fixed4", "eloquent"):
                        xs, ys = [], []
                        for tr_i in range(30):
                            ra = by_key.get((cid, dm, anchor, tr_i))
                            rb = by_key.get((cid, dm, base, tr_i))
                            if ra and rb:
                                xs.append(float(ra["stall_ratio"]))
                                ys.append(float(rb["stall_ratio"]))
                        if len(xs) >= 5:
                            wres = ST.wilcoxon_signed_rank(xs, ys)
                            comps.append({
                                "cond": cid,
                                "display_mode": dm,
                                "anchor": anchor,
                                "baseline": base,
                                "n_pairs": len(xs),
                                "mean_diff_pct": round(wres["mean_diff"] * 100, 4),
                                "p_raw": round(wres["p_value"], 6),
                            })
            if comps:
                padj = ST.holm_bonferroni([c["p_raw"] for c in comps])
                for c, pa in zip(comps, padj):
                    c["p_holm"] = round(pa, 6)
                paired_report[anchor] = comps

        (OUT_DIR / "tier1_paired_stats.json").write_text(json.dumps(paired_report, indent=2), encoding="utf-8")
        print(f"\n=== Tier 1 Matrix Summary ({out_s}) ===")
        print(f"{'c#':>2} {'mode':5s} {'proto':10s} {'n':>2} {'stall% [boot 95% CI]':>24s} {'stalled':>7s} {'p99ms':>7s} {'red':>5s} {'B/tok':>6s}")
        for d in summ:
            print(
                f"{d['cond']:>2} {d['display_mode']:5s} {d['protocol']:10s} {d['n']:>2} "
                f"{d['stall_mean_pct']:6.2f}% [{d['stall_ci_lo_pct']:5.2f}, {d['stall_ci_hi_pct']:5.2f}] "
                f"{d['stalled_runs']:>2}/{d['n']:<2} "
                f"{d['gap_p99_ms']:7.1f} {d['redundancy']:5.2f} {d['wire_bytes_per_token']:6.1f}"
            )


def _run_stage_d1_d2(
    workers: int,
    trials: int,
    cfg_path: Path,
    shaper: str = "netem_rate",
    limit: int = 1000,
) -> None:
    """D1 + D2: realistic LLM token rates (20, 35, 50 tok/s) on #6, #7, #10,
    comparing known-rate pacer (`paced`) against strictly causal online pacer (`paced_online`).
    """
    csv_path = OUT_DIR / "d1_d2_rates_runs.csv"
    done = _load_done_keys(csv_path)
    cfg = C.ControllerConfig.from_json(cfg_path)
    traces = _medium_traces()

    total_rows = len(D1_CONDS) * len(D1_RATES) * len(D1_PROTOS) * 2 * trials
    done_rows = len(done)
    print(f"\n=== Stage D1/D2 (20/35/50 tok/s + online pacer): {done_rows}/{total_rows} rows already saved ===", flush=True)
    if done_rows >= total_rows:
        print("Stage D1/D2 already complete.", flush=True)
        return

    _sudo(["bash", str(NETNS_SCRIPT), "create", str(workers)])
    try:
        for cid in D1_CONDS:
            if STOP_EVENT.is_set():
                break
            cond = N.condition_by_id(cid)
            for w in range(workers):
                _sudo(["bash", str(NETNS_SCRIPT), "apply", str(w), str(cid), shaper, str(limit)])

            for rate_tps in D1_RATES:
                if STOP_EVENT.is_set():
                    break
                lcfg = f"veth_{shaper}_{limit}_r{int(rate_tps)}"
                jobs: List[Tuple[str, int, List[str]]] = []
                for trial in range(trials):
                    for proto in D1_PROTOS:
                        need = [dm for dm in ("paced", "paced_online") if ("D1D2", lcfg, cid, proto, dm, trial) not in done]
                        if need:
                            jobs.append((proto, trial, need))
                if not jobs:
                    continue
                print(f"[D1D2] Cond #{cid} @ {rate_tps:.0f} tok/s: {len(jobs)} socket runs across {workers} workers...", flush=True)
                q_idx = [0]
                q_lock = threading.Lock()
                completed = [0]
                t0_block = time.perf_counter()

                def _worker(wid: int) -> None:
                    while not STOP_EVENT.is_set():
                        with q_lock:
                            if q_idx[0] >= len(jobs):
                                return
                            proto, trial, modes_needed = jobs[q_idx[0]]
                            q_idx[0] += 1
                        tpath, tr = traces[trial % len(traces)]
                        base_rate = tr.mean_rate_tps()
                        speed = rate_tps / base_rate if base_rate > 0 else 1.0
                        timeout_s = max(60.0, (len(tr.tokens) / max(1.0, rate_tps)) * 2.5 + 25.0)
                        rows_out: List[Dict[str, Any]] = []
                        if _is_buffer_aware(proto):
                            # Live paced run for known-rate pacer, plus raw-timeline online pacer comparison
                            if "paced" in modes_needed:
                                res_p, wall_p = _run_in_netns(wid, proto, True, tpath, tr, cond, cfg, cfg_path, speed, timeout_s, trial)
                                rows_out.append(_result_to_row("D1D2", lcfg, cond, proto, "paced", trial, tpath.name, res_p, wall_p))
                            if "paced_online" in modes_needed:
                                raw_r, wall_r = _run_in_netns(wid, proto, False, tpath, tr, cond, cfg, cfg_path, speed, timeout_s, trial)
                                onl_r = _apply_online_pacer(raw_r, tr, cond, cfg, speed)
                                rows_out.append(_result_to_row("D1D2", lcfg, cond, proto, "paced_online", trial, tpath.name, onl_r, wall_r))
                        else:
                            raw_res, wall = _run_in_netns(wid, proto, False, tpath, tr, cond, cfg, cfg_path, speed, timeout_s, trial)
                            if "paced" in modes_needed:
                                paced_res = _apply_shared_pacer(raw_res, tr, cond, cfg, speed)
                                rows_out.append(_result_to_row("D1D2", lcfg, cond, proto, "paced", trial, tpath.name, paced_res, wall))
                            if "paced_online" in modes_needed:
                                onl_res = _apply_online_pacer(raw_res, tr, cond, cfg, speed)
                                rows_out.append(_result_to_row("D1D2", lcfg, cond, proto, "paced_online", trial, tpath.name, onl_res, wall))
                        _append_rows_fsync(csv_path, rows_out)
                        with q_lock:
                            completed[0] += 1
                            c = completed[0]
                        if c % 15 == 0 or c == len(jobs):
                            el = time.perf_counter() - t0_block
                            eta = el * (len(jobs) - c) / max(1, c)
                            r0 = rows_out[-1]
                            print(
                                f"  [D1D2 c#{cid} {rate_tps:.0f}tps] {c}/{len(jobs)} ({el:.0f}s, ETA {eta:.0f}s) | "
                                f"{proto}/{r0['display_mode']} stall={float(r0['stall_ratio'])*100:.2f}% red={float(r0['redundancy']):.2f}",
                                flush=True,
                            )

                with ThreadPoolExecutor(max_workers=workers) as ex:
                    futs = [ex.submit(_worker, w) for w in range(workers)]
                    for f in as_completed(futs):
                        f.result()
    finally:
        _sudo(["bash", str(NETNS_SCRIPT), "destroy"], check=False)


def print_status(trials: int) -> None:
    a4_done = len(_load_done_keys(OUT_DIR / "a4_cond11_runs.csv"))
    a4_tot = len(A4_LINK_CONFIGS) * len(A4_PROTOS) * trials
    m_keys = _load_done_keys(OUT_DIR / "tier1_matrix_runs.csv")
    a1a2_done = sum(1 for k in m_keys if k[0] == "A1A2")
    a1a2_tot = len(TIER1_CONDS) * len(A1_A2_PROTOS) * 2 * trials
    b1_done = sum(1 for k in m_keys if k[0] == "B1")
    b1_tot = len(TIER1_CONDS) * 2 * trials
    b1t_done = sum(1 for k in m_keys if k[0] == "B1_TUNED")
    b1t_tot = len(TIER1_CONDS) * 2 * trials
    a3_done = 0
    a3_csv = OUT_DIR / "a3_quic_runs.csv"
    if a3_csv.exists():
        with open(a3_csv, "r", newline="", encoding="utf-8") as fh:
            a3_done = sum(1 for r in csv.DictReader(fh) if not r.get("error"))
    a3_tot = len(TIER1_CONDS) * 2 * 2 * trials
    d1_done = len(_load_done_keys(OUT_DIR / "d1_d2_rates_runs.csv"))
    d1_tot = len(D1_CONDS) * len(D1_RATES) * len(D1_PROTOS) * 2 * trials
    print("=== Publication Tier 1 Progress (results_pub/) ===")
    print(f"  A4       (#11 raw mismatch) : {a4_done:4d} / {a4_tot:4d} ({100*a4_done/max(1,a4_tot):5.1f}%)")
    print(f"  A1A2     (8 protos, n={trials})  : {a1a2_done:4d} / {a1a2_tot:4d} ({100*a1a2_done/max(1,a1a2_tot):5.1f}%)")
    print(f"  A3       (QUIC CUBIC/BBR)   : {a3_done:4d} / {a3_tot:4d} ({100*a3_done/max(1,a3_tot):5.1f}%)")
    print(f"  B1       (default ctrl)     : {b1_done:4d} / {b1_tot:4d} ({100*b1_done/max(1,b1_tot):5.1f}%)")
    print(f"  B1_TUNED (k4,m2.5,r100)     : {b1t_done:4d} / {b1t_tot:4d} ({100*b1t_done/max(1,b1t_tot):5.1f}%)")
    print(f"  D1D2     (20/35/50+online)  : {d1_done:4d} / {d1_tot:4d} ({100*d1_done/max(1,d1_tot):5.1f}%)")


def main() -> int:
    _install_signal_handlers()
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["a4", "a1_a2", "b1", "b1_tuned", "d1_d2", "all"], default=None)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--trials", type=int, default=30)
    ap.add_argument("--conds", nargs="*", type=int, default=None)
    ap.add_argument("--protos", nargs="*", default=None)
    ap.add_argument("--config", default=str(ROOT / "configs" / "pub_controller.json"))
    ap.add_argument("--shaper", default="netem_rate", choices=["netem_rate", "tbf", "tbf_root"])
    ap.add_argument("--limit", type=int, default=1000)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--summarize", action="store_true")
    args = ap.parse_args()

    if args.status:
        print_status(args.trials)
        return 0
    if args.summarize:
        summarize_all()
        return 0
    if not args.stage:
        print_status(args.trials)
        return 0

    cfg_path = Path(args.config)
    try:
        if args.stage in ("a4", "all") and not STOP_EVENT.is_set():
            _run_stage_a4(args.workers, args.trials, cfg_path)
            summarize_all()

        if args.stage in ("a1_a2", "all") and not STOP_EVENT.is_set():
            _run_matrix_stage(
                exp_tag="A1A2",
                protos=args.protos or A1_A2_PROTOS,
                conds=args.conds or TIER1_CONDS,
                trials=args.trials,
                workers=args.workers,
                cfg_path=cfg_path,
                csv_path=OUT_DIR / "tier1_matrix_runs.csv",
                shaper=args.shaper,
                limit=args.limit,
            )
            summarize_all()

        if args.stage in ("b1", "all") and not STOP_EVENT.is_set():
            _run_matrix_stage(
                exp_tag="B1",
                protos=["b1"],
                conds=args.conds or TIER1_CONDS,
                trials=args.trials,
                workers=args.workers,
                cfg_path=cfg_path,
                csv_path=OUT_DIR / "tier1_matrix_runs.csv",
                shaper=args.shaper,
                limit=args.limit,
            )
            summarize_all()

        if args.stage in ("b1_tuned", "all") and not STOP_EVENT.is_set():
            tuned_cfg_path = ROOT / "configs" / "b1_tuned.json"
            _run_matrix_stage(
                exp_tag="B1_TUNED",
                protos=["b1_tuned"],
                conds=args.conds or TIER1_CONDS,
                trials=args.trials,
                workers=args.workers,
                cfg_path=tuned_cfg_path,
                csv_path=OUT_DIR / "tier1_matrix_runs.csv",
                shaper=args.shaper,
                limit=args.limit,
            )
            summarize_all()

        if args.stage in ("d1_d2", "all") and not STOP_EVENT.is_set():
            _run_stage_d1_d2(
                workers=args.workers,
                trials=args.trials,
                cfg_path=cfg_path,
                shaper=args.shaper,
                limit=args.limit,
            )
            summarize_all()
    finally:
        _cleanup_network()
        # Ensure results_pub files are owned by the invoking non-root user when run under sudo
        suid = os.environ.get("SUDO_UID")
        sgid = os.environ.get("SUDO_GID")
        if suid and sgid and OUT_DIR.exists():
            uid, gid = int(suid), int(sgid)
            try:
                os.chown(OUT_DIR, uid, gid)
                for p in OUT_DIR.rglob("*"):
                    os.chown(p, uid, gid)
            except OSError:
                pass
        print_status(args.trials)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
