"""Zero-cost empirical measurement of the host's live Wi-Fi (eduroam) link:
- Queries Wi-Fi PHY link status (`iw dev`) and default gateway (`ip route`).
- Probes default gateway (Wi-Fi last hop) and public WAN endpoints (1.1.1.1, 8.8.8.8)
  with rapid 50 ms ICMP echo bursts (200 probes each) to measure real-world
  Wi-Fi RTT distribution (min/med/p95/p99/max), jitter, loss rate, and consecutive
  loss burst length.
- Saves raw samples to results_pub/f1_eduroam_wifi_samples.csv and summary to
  results_pub/f1_eduroam_wifi_probe.json.
"""
from __future__ import annotations

import csv
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "results_pub"


def _run(cmd: List[str], timeout: float = 40.0) -> str:
    try:
        cp = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout)
        return cp.stdout
    except Exception as exc:
        return f"ERROR: {exc}"


def _get_gateway() -> Optional[str]:
    out = _run(["ip", "route", "show", "default"], timeout=5.0)
    m = re.search(r"default via ([0-9.]+)", out)
    return m.group(1) if m else None


def _get_wifi_info() -> Dict[str, str]:
    info: Dict[str, str] = {}
    out = _run(["iw", "dev"], timeout=5.0)
    iface_m = re.search(r"Interface\s+(\S+)", out)
    if iface_m:
        iface = iface_m.group(1)
        info["interface"] = iface
        link = _run(["iw", "dev", iface, "link"], timeout=5.0)
        for key, pat in (
            ("ssid", r"SSID:\s*(.+)"),
            ("freq_mhz", r"freq:\s*(\S+)"),
            ("signal_dbm", r"signal:\s*([-\d.]+)\s*dBm"),
            ("tx_bitrate", r"tx bitrate:\s*(.+)"),
            ("rx_bitrate", r"rx bitrate:\s*(.+)"),
        ):
            mm = re.search(pat, link)
            if mm:
                info[key] = mm.group(1).strip()
    return info


def _probe_target(label: str, host: str, count: int = 200, interval_s: float = 0.05) -> Tuple[Dict, List[Dict]]:
    out = _run(["ping", "-n", "-c", str(count), "-i", str(interval_s), "-W", "1", host], timeout=count * interval_s + 15.0)
    seq_rtt: Dict[int, float] = {}
    for line in out.splitlines():
        m = re.search(r"icmp_seq=(\d+).*time=([\d.]+)\s*ms", line)
        if m:
            seq_rtt[int(m.group(1))] = float(m.group(2))

    samples = []
    rtts = []
    bursts = []
    cur_burst = 0
    for seq in range(1, count + 1):
        if seq in seq_rtt:
            rtt = seq_rtt[seq]
            rtts.append(rtt)
            if cur_burst > 0:
                bursts.append(cur_burst)
                cur_burst = 0
            samples.append({"target": label, "host": host, "seq": seq, "lost": 0, "rtt_ms": f"{rtt:.3f}"})
        else:
            cur_burst += 1
            samples.append({"target": label, "host": host, "seq": seq, "lost": 1, "rtt_ms": ""})
    if cur_burst > 0:
        bursts.append(cur_burst)

    rtts_s = sorted(rtts)
    n_rx = len(rtts_s)
    n_lost = count - n_rx
    jitters = [abs(rtts[i] - rtts[i - 1]) for i in range(1, len(rtts))]
    summary = {
        "target": label,
        "host": host,
        "sent": count,
        "received": n_rx,
        "lost": n_lost,
        "loss_pct": round(100.0 * n_lost / count, 3),
        "mean_burst": round(sum(bursts) / len(bursts), 3) if bursts else 0.0,
        "max_burst": max(bursts) if bursts else 0,
        "rtt_min_ms": round(rtts_s[0], 2) if n_rx else None,
        "rtt_med_ms": round(rtts_s[n_rx // 2], 2) if n_rx else None,
        "rtt_p95_ms": round(rtts_s[int(0.95 * (n_rx - 1))], 2) if n_rx else None,
        "rtt_p99_ms": round(rtts_s[int(0.99 * (n_rx - 1))], 2) if n_rx else None,
        "rtt_max_ms": round(rtts_s[-1], 2) if n_rx else None,
        "mean_jitter_ms": round(sum(jitters) / len(jitters), 2) if jitters else None,
        "p95_jitter_ms": round(sorted(jitters)[int(0.95 * (len(jitters) - 1))], 2) if jitters else None,
    }
    return summary, samples


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    wifi = _get_wifi_info()
    gw = _get_gateway()
    targets = []
    if gw:
        targets.append(("wifi_gateway", gw))
    targets.extend([("cloudflare_1.1.1.1", "1.1.1.1"), ("google_8.8.8.8", "8.8.8.8")])

    summaries = []
    all_samples = []
    for label, host in targets:
        s, samp = _probe_target(label, host, count=200, interval_s=0.05)
        summaries.append(s)
        all_samples.extend(samp)
        print(
            f"[eduroam] {label:18s} ({host}): loss={s['loss_pct']:.2f}% (max_burst={s['max_burst']}) | "
            f"RTT med={s['rtt_med_ms']} p95={s['rtt_p95_ms']} p99={s['rtt_p99_ms']} max={s['rtt_max_ms']} ms | "
            f"jitter mean={s['mean_jitter_ms']} p95={s['p95_jitter_ms']} ms",
            flush=True,
        )

    payload = {
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "wifi": wifi,
        "gateway": gw,
        "probes": summaries,
    }
    (OUT_DIR / "f1_eduroam_wifi_probe.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    with open(OUT_DIR / "f1_eduroam_wifi_samples.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["target", "host", "seq", "lost", "rtt_ms"])
        w.writeheader()
        w.writerows(all_samples)
    print("Saved results_pub/f1_eduroam_wifi_probe.json & f1_eduroam_wifi_samples.csv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
