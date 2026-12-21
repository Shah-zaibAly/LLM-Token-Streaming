#!/usr/bin/env bash
# Capture one TCP CUBIC run and one Full UDP run under Condition 6 (GE 5% burst 4, RTT 50 ms)
# for Wireshark report screenshots (PDF section 8, step 4.5).
#
#   sudo bash experiments/capture_wireshark.sh
set -euo pipefail

IFACE="${1:-lo}"
TRACE="${2:-traces/llama3.2-1b_medium_0.json}"
CONFIG="${3:-configs/spec_controller.json}"
OUT="results"
mkdir -p "$OUT"

cleanup() {
  sudo bash experiments/netem_setup.sh "$IFACE" clear || true
}
trap cleanup EXIT

sudo bash experiments/netem_setup.sh "$IFACE" 6

echo "=== Capturing TCP CUBIC + SSE -> $OUT/capture_tcp.pcap ==="
sudo tshark -i "$IFACE" -f "tcp" -w - > "$OUT/capture_tcp.pcap" 2>/dev/null &
TPID=$!
sleep 0.5
python3 src/tcp_sse.py --trace "$TRACE" --cc cubic --rtt-ms 50
sleep 0.5
sudo kill "$TPID" 2>/dev/null || true
wait "$TPID" 2>/dev/null || true

echo "=== Capturing Full Adaptive UDP -> $OUT/capture_full.pcap ==="
sudo tshark -i "$IFACE" -f "udp" -w - > "$OUT/capture_full.pcap" 2>/dev/null &
UPID=$!
sleep 0.5
python3 src/realrun.py --trace "$TRACE" --mode full --config "$CONFIG" --rtt-ms 50
sleep 0.5
sudo kill "$UPID" 2>/dev/null || true
wait "$UPID" 2>/dev/null || true

echo "=== TCP Retransmissions Summary ==="
tshark -r "$OUT/capture_tcp.pcap" -Y "tcp.analysis.retransmission" 2>/dev/null | head -n 20 || true
echo "Total TCP retx frames:"
tshark -r "$OUT/capture_tcp.pcap" -Y "tcp.analysis.retransmission" 2>/dev/null | wc -l || true

echo "=== UDP Packet Summary ==="
tshark -r "$OUT/capture_full.pcap" 2>/dev/null | head -n 20 || true
echo "Total UDP frames:"
tshark -r "$OUT/capture_full.pcap" 2>/dev/null | wc -l || true
chmod 644 "$OUT/capture_tcp.pcap" "$OUT/capture_full.pcap" 2>/dev/null || true
echo "Open $OUT/capture_tcp.pcap and $OUT/capture_full.pcap in Wireshark for report screenshots."
