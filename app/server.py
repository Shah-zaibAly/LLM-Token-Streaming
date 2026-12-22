"""Self-contained HTTP + JSON server for the EE353 interactive presentation frontend.

Zero external packages (Python stdlib only). Works identically on Windows and Ubuntu.

Usage:
    python app/server.py                  # serves http://127.0.0.1:8000
    python app/server.py --port 8080
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import mimetypes
import os
import subprocess
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

APP_DIR = Path(__file__).resolve().parent
ROOT = APP_DIR.parent
STATIC_DIR = APP_DIR / "static"
RESULTS_DIR = ROOT / "results"
SPEC_CONFIG_PATH = ROOT / "configs" / "spec_controller.json"
TUNED_CONFIG_PATH = ROOT / "configs" / "tuned_controller.json"

if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import controller as C
import metrics as M
import netmodel as N
import pacer
import realrun
import sim as S
import tcp_sse
import tokentrace as T

IS_HOSTED = bool(os.environ.get("VERCEL") or os.environ.get("RENDER"))
IS_LINUX = sys.platform.startswith("linux") and not IS_HOSTED


def _git_commit() -> str:
    for env_key in ("VERCEL_GIT_COMMIT_SHA", "RENDER_GIT_COMMIT"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val[:7]
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(ROOT),
            stderr=subprocess.DEVNULL,
        )
        return out.decode("ascii").strip()
    except Exception:
        return "unknown"


PRESETS = [
    {
        "id": "long_bursts",
        "title": "Long bursts",
        "desc": "GE 5% loss, burst 8, RTT 50 ms, seed 27",
        "cond_id": 7,
        "seed": 27,
    },
    {
        "id": "bursty_main",
        "title": "Bursty loss",
        "desc": "GE 5% loss, burst 4, RTT 50 ms, seed 18",
        "cond_id": 6,
        "seed": 18,
    },
    {
        "id": "high_rtt",
        "title": "High latency",
        "desc": "GE 5% loss, burst 4, RTT 200 ms, seed 10",
        "cond_id": 10,
        "seed": 10,
    },
    {
        "id": "clean_link",
        "title": "Clean network",
        "desc": "No loss, RTT 50 ms, seed 0",
        "cond_id": 1,
        "seed": 0,
    },
]


def _clean_json(obj: Any) -> Any:
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _clean_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean_json(v) for v in obj]
    return obj


def _trace_dir() -> Path:
    real_dir = ROOT / "traces"
    if real_dir.exists() and any(real_dir.glob("*.json")):
        return real_dir
    return ROOT / "traces_synthetic"


def _load_all_trace_meta() -> List[Dict[str, Any]]:
    tdir = _trace_dir()
    items = []
    for p in sorted(tdir.glob("*.json")):
        try:
            tr = T.load_trace(p)
        except Exception:
            continue
        items.append(
            {
                "filename": p.name,
                "source": tr.source,
                "model": tr.model,
                "length_class": tr.length_class,
                "run": tr.run,
                "n_tokens": len(tr),
                "rate_tps": round(tr.mean_rate_tps(), 1),
                "duration_s": round(tr.duration_s(), 2),
            }
        )
    return items


def _load_trace_choice(trace_file: Optional[str], seed: int) -> tuple[T.Trace, str]:
    tdir = _trace_dir()
    if trace_file:
        safe_name = Path(trace_file).name
        candidate = (tdir / safe_name).resolve()
        if candidate.is_relative_to(tdir.resolve()) and candidate.is_file():
            return T.load_trace(candidate), safe_name
    med_paths = []
    for p in sorted(tdir.glob("*.json")):
        tr = T.load_trace(p)
        if tr.length_class == "medium":
            med_paths.append((p.name, tr))
    if med_paths:
        name, tr = med_paths[seed % len(med_paths)]
        return tr, name
    all_paths = sorted(tdir.glob("*.json"))
    if not all_paths:
        raise FileNotFoundError(f"no trace files found in {tdir}")
    p = all_paths[0]
    return T.load_trace(p), p.name


def _load_spec_config() -> C.ControllerConfig:
    if SPEC_CONFIG_PATH.exists():
        return C.ControllerConfig.from_json(SPEC_CONFIG_PATH)
    return C.ControllerConfig()


def _load_tuned_config() -> C.ControllerConfig:
    if TUNED_CONFIG_PATH.exists():
        return C.ControllerConfig.from_json(TUNED_CONFIG_PATH)
    return C.ControllerConfig()


def _config_to_dict(cfg: C.ControllerConfig) -> Dict[str, Any]:
    return {
        "loss_floor": cfg.loss_floor,
        "burst_mult": cfg.burst_mult,
        "buf_low_ms": cfg.buf_low_ms,
        "buf_high_ms": cfg.buf_high_ms,
        "k_max": cfg.k_max,
        "max_tokens_per_pkt": cfg.max_tokens_per_pkt,
        "display_rate_ratio": cfg.display_rate_ratio,
        "prebuf_ms": cfg.prebuf_ms,
        "feedback_interval_ms": cfg.feedback_interval_ms,
        "rate_limit_bps": cfg.rate_limit_bps,
        "bucket_burst_bytes": cfg.bucket_burst_bytes,
    }


def _stall_events(gen_t: List[float], display_t: List[float]) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    n = min(len(gen_t), len(display_t))
    for i in range(1, n):
        d0, d1 = display_t[i - 1], display_t[i]
        if not (math.isfinite(d0) and math.isfinite(d1)):
            continue
        gap = d1 - d0
        gen_gap = gen_t[i] - gen_t[i - 1]
        excess = gap - max(gen_gap, M.STALL_THRESHOLD)
        if excess > M.MIN_EXCESS:
            events.append(
                {
                    "i": i,
                    "start_t": round(d0, 5),
                    "end_t": round(d1, 5),
                    "gap_ms": round(gap * 1000.0, 1),
                    "excess_ms": round(excess * 1000.0, 1),
                }
            )
    return events


def _read_csv_rows(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    out: List[Dict[str, Any]] = []
    with open(path, "r", newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            parsed: Dict[str, Any] = {}
            for k, v in row.items():
                if v is None or v == "":
                    parsed[k] = None
                    continue
                try:
                    fv = float(v)
                    parsed[k] = int(fv) if fv.is_integer() and "." not in v and "e" not in v.lower() else fv
                except ValueError:
                    parsed[k] = v
            out.append(parsed)
    return out


def _serialize_run(res: S.RunResult, include_traces: bool = False) -> Dict[str, Any]:
    m = res.metrics()
    data: Dict[str, Any] = {
        "display_t": [round(x, 5) if math.isfinite(x) else None for x in res.log.display_t],
        "ideal_t": [round(x, 5) for x in res.ideal_t],
        "metrics": {k: _clean_json(v) for k, v in m.items()},
        "stall_events": _stall_events(res.log.gen_t, res.log.display_t),
    }
    if include_traces:
        k_log = res.traces.get("k_log", [])
        data["k_log"] = [
            {
                "t": round(e.t, 4),
                "idx": e.token_idx,
                "k": e.chosen_k,
                "actual_r": e.actual_redundant,
                "p": round(e.p_est, 4),
                "b": round(e.b_est, 2),
                "srtt_ms": round(e.srtt_ms, 1),
                "buf_ms": round(e.buffer_ms, 1),
            }
            for e in k_log
        ]
        data["buffer_trace"] = [
            [round(t, 4), round(b, 1)] for t, b in res.traces.get("buffer_trace", [])
        ]
        data["lost_times"] = [
            round(t, 4) for t, _seq, was_lost in res.traces.get("lost_events", []) if was_lost
        ]
    return data


def _build_condition(body: Dict[str, Any]) -> N.Condition:
    cc = body.get("custom_cond")
    if isinstance(cc, dict):
        lm = str(cc.get("loss_model", "ge"))
        if lm not in ("none", "bernoulli", "ge"):
            lm = "ge"
        loss = max(0.0, min(0.5, float(cc.get("loss", 0.05))))
        burst = max(1.0, min(20.0, float(cc.get("burst", 4.0)))) if lm == "ge" else 0.0
        rtt_ms = max(2.0, min(1000.0, float(cc.get("rtt_ms", 50.0))))
        bw_mbps = max(0.1, min(1000.0, float(cc.get("bw_mbps", 10.0))))
        return N.Condition(0, "custom", lm, loss, burst, rtt_ms, bw_mbps)
    cid = int(body.get("cond_id", 7))
    return N.condition_by_id(cid)


def _build_config(body: Dict[str, Any]) -> C.ControllerConfig:
    cfg = _load_spec_config()
    if body.get("k_max") is not None:
        cfg.k_max = max(0, min(10, int(body["k_max"])))
    ov = body.get("config")
    if isinstance(ov, dict):
        if "loss_floor" in ov and ov["loss_floor"] is not None:
            cfg.loss_floor = max(0.0, min(0.2, float(ov["loss_floor"])))
        if "burst_mult" in ov and ov["burst_mult"] is not None:
            cfg.burst_mult = max(0.0, min(5.0, float(ov["burst_mult"])))
        if "buf_low_ms" in ov and ov["buf_low_ms"] is not None:
            cfg.buf_low_ms = max(0.0, min(2000.0, float(ov["buf_low_ms"])))
        if "buf_high_ms" in ov and ov["buf_high_ms"] is not None:
            cfg.buf_high_ms = max(cfg.buf_low_ms, min(3000.0, float(ov["buf_high_ms"])))
        if "k_max" in ov and ov["k_max"] is not None:
            cfg.k_max = max(0, min(10, int(ov["k_max"])))
        if "prebuf_ms" in ov and ov["prebuf_ms"] is not None:
            cfg.prebuf_ms = max(0.0, min(500.0, float(ov["prebuf_ms"])))
        if "rate_limit_bps" in ov:
            val = ov["rate_limit_bps"]
            if val is None or float(val) <= 0:
                cfg.rate_limit_bps = None
            else:
                cfg.rate_limit_bps = max(5_000.0, float(val))
    return cfg


def _handle_simulate(body: Dict[str, Any]) -> Dict[str, Any]:
    cond = _build_condition(body)
    seed = int(body.get("seed", 1))
    driver = str(body.get("driver", "sim")).lower()
    if driver == "real_linux" and not IS_LINUX:
        raise PermissionError("Real sockets (Linux) requires a Linux host with tc netem; not available on this OS.")
    if driver not in ("sim", "real", "real_linux"):
        driver = "sim"

    display_mode = str(body.get("display_mode", "paced")).lower()
    if display_mode not in ("raw", "paced"):
        display_mode = "paced"
    is_paced = display_mode == "paced"

    cfg = _build_config(body)
    trace, trace_name = _load_trace_choice(body.get("trace_file"), seed)
    commit = _git_commit()

    if driver in ("real", "real_linux"):
        res_tcp = tcp_sse.run_tcp_real(trace, cc="cubic", rtt_ms=cond.rtt_ms, timeout_s=25.0)
        if is_paced:
            rate = max(1.0, cfg.display_rate_ratio * trace.mean_rate_tps())
            pr = pacer.pace_timeline(res_tcp.log.display_t, rate, cfg.prebuf_ms)
            res_tcp.log.display_t = pr.display_t
            res_tcp.extra.update(
                M.compute_paced_metrics(res_tcp.log, rate, cond.rtt_ms / 2000.0, pr.underrun_count, pr.underrun_time_s)
            )
            res_tcp.extra["peak_buffer_ms"] = pr.peak_buffer_ms
        res_elo = realrun.run_udp_real(trace, "eloquent", cfg=cfg, rtt_ms=cond.rtt_ms, timeout_s=25.0, session_id=101, paced=is_paced)
        res_full = realrun.run_udp_real(trace, "full", cfg=cfg, rtt_ms=cond.rtt_ms, timeout_s=25.0, session_id=102, paced=is_paced)
    else:
        res_tcp = S.run_tcp(trace, cond, seed, paced=is_paced, cfg=cfg)
        res_elo = S.run_udp_v2(trace, cond, seed, "eloquent", cfg=cfg, paced=is_paced)
        res_full = S.run_udp_v2(trace, cond, seed, "full", cfg=cfg, paced=is_paced)

    gen = trace.gen_times(1.0)
    tokens = [
        {"i": i, "text": tok.text, "gen_t": round(gen[i], 5)}
        for i, tok in enumerate(trace.tokens)
    ]

    seed_set = "tuning" if seed in C.TUNING_SEEDS else ("held_out" if seed in C.EVAL_SEEDS else "custom")
    cmd_driver = "real" if driver in ("real", "real_linux") else "sim"
    repro_cmd = (
        f"python experiments/reproduce_one.py --cond {cond.id if cond.id else 7} "
        f"--trace {trace_name} --seed {seed} --display-mode {display_mode} "
        f"--k-max {cfg.k_max} --driver {cmd_driver}  # commit {commit}"
    )

    return _clean_json(
        {
            "driver": driver,
            "display_mode": display_mode,
            "seed": seed,
            "seed_set": seed_set,
            "git_commit": commit,
            "reproduce_cmd": repro_cmd,
            "condition": {
                "id": cond.id,
                "name": cond.name,
                "label": cond.label(),
                "loss_model": cond.loss_model,
                "loss": cond.loss,
                "burst": cond.burst,
                "rtt_ms": cond.rtt_ms,
                "bw_mbps": cond.bw_mbps,
            },
            "config": _config_to_dict(cfg),
            "trace_info": {
                "filename": trace_name,
                "source": trace.source,
                "model": trace.model,
                "length_class": trace.length_class,
                "run": trace.run,
                "n_tokens": len(trace),
                "rate_tps": round(trace.mean_rate_tps(), 1),
                "duration_s": round(trace.duration_s(), 2),
            },
            "tokens": tokens,
            "runs": {
                "tcp": _serialize_run(res_tcp, include_traces=False),
                "eloquent": _serialize_run(res_elo, include_traces=False),
                "full": _serialize_run(res_full, include_traces=True),
            },
        }
    )


class AppHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        try:
            raw = json.dumps(_clean_json(payload)).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _send_file(self, base_dir: Path, rel_path: str, allowed_exts: Optional[set] = None) -> None:
        base = base_dir.resolve()
        if ".." in rel_path.replace("\\", "/").split("/"):
            self._send_json({"error": "forbidden"}, HTTPStatus.FORBIDDEN)
            return
        target = (base / rel_path.lstrip("/")).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            return
        if allowed_exts is not None and target.suffix.lower() not in allowed_exts:
            self._send_json({"error": "forbidden"}, HTTPStatus.FORBIDDEN)
            return
        ctype, _ = mimetypes.guess_type(str(target))
        if ctype is None:
            ctype = "application/octet-stream"
        data = target.read_bytes()
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html", "/api/index"):
            self._send_file(STATIC_DIR, "index.html")
            return
        if path.startswith("/static/"):
            self._send_file(STATIC_DIR, path[len("/static/"):])
            return
        if path.startswith("/results/"):
            self._send_file(RESULTS_DIR, path[len("/results/"):], allowed_exts={".png", ".csv"})
            return
        if path == "/api/meta":
            self._send_json(
                {
                    "git_commit": _git_commit(),
                    "platform": sys.platform,
                    "is_linux": IS_LINUX,
                    "stall_definition": M.STALL_DEFINITION,
                    "seed_sets": {
                        "tuning": [C.TUNING_SEEDS[0], C.TUNING_SEEDS[-1]],
                        "held_out": [C.EVAL_SEEDS[0], C.EVAL_SEEDS[-1]],
                    },
                    "conditions": [
                        {
                            "id": c.id,
                            "name": c.name,
                            "label": c.label(),
                            "loss_model": c.loss_model,
                            "loss": c.loss,
                            "burst": c.burst,
                            "rtt_ms": c.rtt_ms,
                            "bw_mbps": c.bw_mbps,
                        }
                        for c in N.CONDITIONS
                    ],
                    "traces": _load_all_trace_meta(),
                    "spec_config": _config_to_dict(_load_spec_config()),
                    "tuned_config": _config_to_dict(_load_tuned_config()),
                    "presets": PRESETS,
                    "has_linux_results": (RESULTS_DIR / "linux_matrix_summary.csv").exists(),
                }
            )
            return
        if path == "/api/results":
            self._send_json(
                {
                    "phase3_summary": _read_csv_rows(RESULTS_DIR / "phase3_summary.csv"),
                    "phase3_ablation": _read_csv_rows(RESULTS_DIR / "phase3_ablation.csv"),
                    "secondary_lengths": _read_csv_rows(RESULTS_DIR / "secondary_lengths_summary.csv"),
                    "fairness": _read_csv_rows(RESULTS_DIR / "fairness_results.csv"),
                    "linux_matrix_summary": _read_csv_rows(RESULTS_DIR / "linux_matrix_summary.csv"),
                    "spec_config": _config_to_dict(_load_spec_config()),
                    "tuned_config": _config_to_dict(_load_tuned_config()),
                }
            )
            return
        self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/api/simulate":
            self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            body = json.loads(raw.decode("utf-8"))
            result = _handle_simulate(body)
            self._send_json(result)
        except PermissionError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)


def create_server(host: str = "127.0.0.1", port: int = 8000) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), AppHandler)


def main() -> int:
    env_port = os.environ.get("PORT")
    default_host = "0.0.0.0" if env_port else "127.0.0.1"
    default_port = int(env_port) if env_port else 8000

    ap = argparse.ArgumentParser(description="EE353 LLM Token Streaming Presentation Dashboard")
    ap.add_argument("--host", default=default_host)
    ap.add_argument("--port", type=int, default=default_port)
    args = ap.parse_args()

    srv = create_server(args.host, args.port)
    url = f"http://{args.host}:{srv.server_address[1]}"
    print(f"EE353 Presentation Frontend running at {url}")
    print("Press Ctrl+C to stop.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
