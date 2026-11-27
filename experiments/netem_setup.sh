#!/usr/bin/env bash
# Apply one of the 11 experiment conditions with tc netem (Linux, needs root).
#
#   sudo ./netem_setup.sh <iface> <condition 1..11>     apply
#   sudo ./netem_setup.sh <iface> clear                 remove
#
# Each condition is applied to the egress of <iface>. Use it on BOTH ends of a
# veth pair (two network namespaces) so each direction gets RTT/2 of delay and
# its own loss process. On the loopback interface `lo` a single qdisc already
# sees both directions, so RTT = 2 x the per-direction delay, which is what we
# want (the script halves RTT for you).
#
# These numbers are the same as src/netmodel.py CONDITIONS.
# NOTE: written without a Linux box with tc to test on; check with
#   tc qdisc show dev <iface>   and   ping -c 20 <peer>
# before trusting it, and send me any error text.
set -euo pipefail

IFACE="${1:?usage: $0 <iface> <1..11|clear>}"
COND="${2:?usage: $0 <iface> <1..11|clear>}"

if [[ "$COND" == "clear" ]]; then
  tc qdisc del dev "$IFACE" root 2>/dev/null || true
  echo "cleared $IFACE"; exit 0
fi

# id: loss_model loss_pct burst rtt_ms bw_mbps
case "$COND" in
  1)  M=none      P=0 B=0 RTT=50  BW=10 ;;
  2)  M=bernoulli P=1 B=0 RTT=50  BW=10 ;;
  3)  M=bernoulli P=3 B=0 RTT=50  BW=10 ;;
  4)  M=bernoulli P=5 B=0 RTT=50  BW=10 ;;
  5)  M=ge        P=5 B=2 RTT=50  BW=10 ;;
  6)  M=ge        P=5 B=4 RTT=50  BW=10 ;;
  7)  M=ge        P=5 B=8 RTT=50  BW=10 ;;
  8)  M=ge        P=5 B=4 RTT=20  BW=10 ;;
  9)  M=ge        P=5 B=4 RTT=100 BW=10 ;;
  10) M=ge        P=5 B=4 RTT=200 BW=10 ;;
  11) M=ge        P=5 B=4 RTT=50  BW=1  ;;
  *)  echo "unknown condition $COND"; exit 1 ;;
esac

DELAY_MS=$(awk -v r="$RTT" 'BEGIN{printf "%g", r/2}')
JITTER_MS=2

case "$M" in
  none)      LOSS="" ;;
  bernoulli) LOSS="loss random ${P}%" ;;
  ge)
    # netem gemodel: p = P(good->bad), r = P(bad->good), 1-h = loss in bad (100%), 1-k = loss in good (0%)
    R_PCT=$(awk -v b="$B" 'BEGIN{printf "%.6f", 100.0/b}')
    PGB_PCT=$(awk -v p="$P" -v r="$R_PCT" 'BEGIN{printf "%.6f", p*r/(100.0-p)}')
    LOSS="loss gemodel ${PGB_PCT}% ${R_PCT}% 100% 0%" ;;
esac

tc qdisc replace dev "$IFACE" root netem delay "${DELAY_MS}ms" "${JITTER_MS}ms" $LOSS rate "${BW}mbit" limit 1000
echo "applied condition $COND on $IFACE:"
tc qdisc show dev "$IFACE"
