"""Crash-safe, resumable Linux veth/netns runner for Experiment A3 (QUIC CUBIC & BBR).

Writes row-by-row with flush + fsync to `results_pub/a3_quic_runs.csv` using the
exact same schema as `experiments/pub_runner.py`, so rows can be concatenated
directly with A1/A2/B1 Linux results for paired Wilcoxon + bootstrap summaries.

Prerequisites on Ubuntu Linux:
    pip install aioquic
    sudo -v

Usage:
    python3 experiments/run_quic_a3.py --status
    python3 experiments/run_quic_a3.py --workers 4
    python3 experiments/run_quic_a3.py --transport lo --workers 1
"""
from __future__ import annotations

import argparse
import csv
import json
import os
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
QUIC_CLI = ROOT / "src" / "quic_endpoint.py"
NETNS_SCRIPT = HERE / "netns_setup.sh"

sys.path.insert(0, str(ROOT / "src"))

import controller as C
import metrics as M
import netmodel as N
import pacer
import stats as ST
import tokentrace as T

TIER1_CONDS = [1, 4, 6, 7, 10, 11]
QUIC_PROTOS = ["quic_cubic", "quic_bbr"]

FIELDNAMES = [
    "exp", "link_cfg", "cond", "cond_label", "protocol", "display_mode",
    "trial", "trace", "stall_ratio", "any_stall", "underrun_ratio",
    "stall_count", "max_stall_s", "gap_p95_ms", "gap_p99_ms",
    "qoe", "qoe_paced", "late_share", "ttft_s", "ttlt_s", "jitter_ms",
    "redundancy", "wire_bytes_per_token", "delivered_fraction",
    "packets_sent", "retx_packets", "cc_applied", "error",
]

_CSV_LOCK = threading.Lock()


def _load_completed(csv_path: Path) -> Set[Tuple[str, int, str, str, int]]:
    done: Set[Tuple[str, int, str, str, int]] = set()
    if not csv_path.exists():
        return done
    with open(csv_path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if row.get("error"):
                continue
            done.add((
                row["link_cfg"],
                int(row["cond"]),
                row["protocol"],
                row["display_mode"],
                int(row["trial"]),
            ))
    return done


def _append_rows(csv_path: Path, rows: List[Dict[str, Any]]) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with _CSV_LOCK:
        write_header = not csv_path.exists() or csv_path.stat().st_size == 0
        with open(csv_path, "a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=FIELDNAMES)
            if write_header:
                w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k, "") for k in FIELDNAMES})
            fh.flush()
            os.fsync(fh.fileno())


def _wait_ready(path: Path, timeout_s: float = 10.0) -> bool:
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        if path.exists():
            return True
        time.sleep(0.02)
    return False


def _run_one_quic_trial(
    worker_id: int,
    cond_id: int,
    protocol: str,
    trial: int,
    trace_path: Path,
    transport: str,
    cfg: C.ControllerConfig,
) -> List[Dict[str, Any]]:
    cond = N.condition_by_id(cond_id)
    tr = T.load_trace(trace_path)
    cc = "bbr" if protocol == "quic_bbr" else "cubic"
    port = 21000 + (worker_id * 500) + ((cond_id * 37 + trial) % 450)
    link_cfg = f"{transport}_netem_1000"

    if transport == "veth":
        ns_srv = f"llm_srv_{worker_id}"
        ns_cli = f"llm_cli_{worker_id}"
        srv_ip = f"10.200.{worker_id}.1"
        srv_prefix = ["sudo", "ip", "netns", "exec", ns_srv]
        cli_prefix = ["sudo", "ip", "netns", "exec", ns_cli]
    else:
        srv_ip = "127.0.0.1"
        srv_prefix = []
        cli_prefix = []

    with tempfile.TemporaryDirectory(prefix=f"a3_w{worker_id}_") as td:
        tdp = Path(td)
        ready = tdp / "ready"
        srv_out = tdp / "srv.json"
        cli_out = tdp / "cli.json"

        srv_cmd = srv_prefix + [
            sys.executable, str(QUIC_CLI),
            "--role", "quic-server",
            "--trace", str(trace_path),
            "--cc", cc,
            "--bind", srv_ip,
            "--port", str(port),
            "--ready-file", str(ready),
            "--out", str(srv_out),
        ]
        cli_cmd = cli_prefix + [
            sys.executable, str(QUIC_CLI),
            "--role", "quic-client",
            "--trace", str(trace_path),
            "--cc", cc,
            "--peer-host", srv_ip,
            "--peer-port", str(port),
            "--out", str(cli_out),
        ]

        srv_proc = subprocess.Popen(srv_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            if not _wait_ready(ready, timeout_s=10.0):
                srv_proc.kill()
                raise RuntimeError("quic server failed to become ready")
            cli_proc = subprocess.run(cli_cmd, capture_output=True, text=True, timeout=60.0)
            srv_proc.wait(timeout=15.0)
        finally:
            if srv_proc.poll() is None:
                srv_proc.kill()

        srv_data = json.loads(srv_out.read_text(encoding="utf-8")) if srv_out.exists() else {"error": "missing_srv_json"}
        cli_data = json.loads(cli_out.read_text(encoding="utf-8")) if cli_out.exists() else {"error": "missing_cli_json"}

    err = srv_data.get("error") or cli_data.get("error") or ""
    arrivals = cli_data.get("first_arrival") or []
    gen = tr.gen_times(1.0)
    ideal_t = [g + cond.rtt_ms / 2000.0 for g in gen]
    n_tok = len(tr.tokens)
    unique_bytes = sum(len(tok.text.encode("utf-8")) for tok in tr.tokens)
    wire_bytes = int(srv_data.get("wire_bytes", 0))
    app_bytes = int(srv_data.get("app_bytes", 0))
    pkts_sent = int(srv_data.get("packets_sent", 0))
    retx_pkts = int(srv_data.get("retx_packets", 0))
    redundancy = (retx_pkts / n_tok) if n_tok else 0.0
    wire_bpt = (wire_bytes / n_tok) if n_tok else 0.0

    rows: List[Dict[str, Any]] = []
    if err or not arrivals:
        for dm in ("raw", "paced"):
            rows.append({
                "exp": "a3", "link_cfg": link_cfg, "cond": cond_id, "cond_label": cond.label(),
                "protocol": protocol, "display_mode": dm, "trial": trial, "trace": trace_path.name,
                "cc_applied": srv_data.get("cc_applied", ""), "error": err or "empty_arrivals",
            })
        return rows

    log_raw = M.SessionLog(
        request_t=0.0,
        gen_t=gen,
        display_t=[float(a) if a is not None else float("inf") for a in arrivals],
        bytes_sent=app_bytes,
        unique_bytes=unique_bytes,
    )
    m_raw = M.compute_metrics(log_raw, ideal_t)
    rows.append({
        "exp": "a3", "link_cfg": link_cfg, "cond": cond_id, "cond_label": cond.label(),
        "protocol": protocol, "display_mode": "raw", "trial": trial, "trace": trace_path.name,
        "stall_ratio": m_raw["stall_ratio"], "any_stall": m_raw["any_stall"],
        "underrun_ratio": 0.0, "stall_count": m_raw["stall_count"],
        "max_stall_s": m_raw["max_stall_s"], "gap_p95_ms": m_raw["gap_p95_ms"],
        "gap_p99_ms": m_raw["gap_p99_ms"], "qoe": m_raw["qoe"], "qoe_paced": m_raw["qoe"],
        "late_share": m_raw["late_share"], "ttft_s": m_raw["ttft_s"], "ttlt_s": m_raw["ttlt_s"],
        "jitter_ms": m_raw["jitter_ms"], "redundancy": redundancy,
        "wire_bytes_per_token": wire_bpt, "delivered_fraction": m_raw["delivered_fraction"],
        "packets_sent": pkts_sent, "retx_packets": retx_pkts,
        "cc_applied": srv_data.get("cc_applied", ""), "error": "",
    })

    # Shared paced mode (identical to pub_runner.py)
    trace_rate = tr.mean_rate_tps()
    pr = pacer.pace_timeline(arrivals, max(1.0, trace_rate * cfg.display_rate_ratio), cfg.prebuf_ms)
    log_paced = M.SessionLog(
        request_t=0.0,
        gen_t=gen,
        display_t=pr.display_t,
        bytes_sent=app_bytes,
        unique_bytes=unique_bytes,
    )
    m_paced = M.compute_metrics(log_paced, ideal_t)
    span_p = (pr.display_t[-1] - pr.display_t[0]) if len(pr.display_t) >= 2 else 0.0
    underrun_ratio = (pr.underrun_time_s / span_p) if span_p > 0 else 0.0
    rows.append({
        "exp": "a3", "link_cfg": link_cfg, "cond": cond_id, "cond_label": cond.label(),
        "protocol": protocol, "display_mode": "paced", "trial": trial, "trace": trace_path.name,
        "stall_ratio": m_paced["stall_ratio"], "any_stall": m_paced["any_stall"],
        "underrun_ratio": underrun_ratio, "stall_count": m_paced["stall_count"],
        "max_stall_s": m_paced["max_stall_s"], "gap_p95_ms": m_paced["gap_p95_ms"],
        "gap_p99_ms": m_paced["gap_p99_ms"], "qoe": m_paced["qoe"], "qoe_paced": m_paced["qoe"],
        "late_share": m_paced["late_share"], "ttft_s": m_paced["ttft_s"], "ttlt_s": m_paced["ttlt_s"],
        "jitter_ms": m_paced["jitter_ms"], "redundancy": redundancy,
        "wire_bytes_per_token": wire_bpt, "delivered_fraction": m_paced["delivered_fraction"],
        "packets_sent": pkts_sent, "retx_packets": retx_pkts,
        "cc_applied": srv_data.get("cc_applied", ""), "error": "",
    })
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description="Resumable Linux runner for Experiment A3 (QUIC)")
    ap.add_argument("--transport", choices=["veth", "lo"], default="veth")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--trials", type=int, default=30)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--out", default=str(OUT_DIR / "a3_quic_runs.csv"))
    args = ap.parse_args()

    csv_path = Path(args.out)
    done = _load_completed(csv_path)
    total = len(TIER1_CONDS) * len(QUIC_PROTOS) * 2 * args.trials
    if args.status:
        print(f"A3 QUIC progress: {len(done)} / {total} completed rows in {csv_path}")
        return 0

    try:
        import aioquic  # noqa: F401
    except ImportError:
        print("ERROR: aioquic is not installed. Run: pip install aioquic", file=sys.stderr)
        return 2

    traces = sorted((ROOT / "traces").glob("*medium*.json"))
    if not traces:
        traces = sorted((ROOT / "traces_synthetic").glob("*medium*.json"))
    cfg = C.ControllerConfig.from_json(str(ROOT / "configs" / "pub_controller.json"))

    link_cfg = f"{args.transport}_netem_1000"
    pending: List[Tuple[int, str, int, Path]] = []
    for cond_id in TIER1_CONDS:
        for proto in QUIC_PROTOS:
            for trial in range(args.trials):
                if (link_cfg, cond_id, proto, "raw", trial) in done and (
                    link_cfg, cond_id, proto, "paced", trial
                ) in done:
                    continue
                pending.append((cond_id, proto, trial, traces[trial % len(traces)]))

    print(f"A3 QUIC: {len(pending)} runs pending ({len(done)}/{total} rows already saved)")
    if not pending:
        return 0

    # Group by condition so netem is applied once per condition
    by_cond: Dict[int, List[Tuple[str, int, Path]]] = {}
    for cid, proto, trial, tp in pending:
        by_cond.setdefault(cid, []).append((proto, trial, tp))

    for cid, jobs in by_cond.items():
        cond = N.condition_by_id(cid)
        if args.transport == "veth":
            for wid in range(args.workers):
                subprocess.run(
                    [
                        "sudo", "bash", str(NETNS_SCRIPT), "apply", str(wid),
                        str(cond.rtt_ms), str(cond.loss_pct), str(cond.burst_corr_pct),
                        str(cond.rate_mbps), "netem_rate", "1000",
                    ],
                    check=True,
                )
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futs = [
                ex.submit(_run_one_quic_trial, idx % args.workers, cid, proto, trial, tp, args.transport, cfg)
                for idx, (proto, trial, tp) in enumerate(jobs)
            ]
            for f in as_completed(futs):
                _append_rows(csv_path, f.result())
        print(f"  Cond #{cid} ({cond.label}) complete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
