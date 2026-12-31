#!/usr/bin/env bash
# Manage isolated Linux network namespaces + veth pairs for parallel, repeatable
# tc netem / tbf experiments without touching the host's loopback or Wi-Fi.
#
# Usage (requires root):
#   sudo ./netns_setup.sh create <num_workers>
#   sudo ./netns_setup.sh apply  <worker_id> <cond 1..11> [shaper=netem_rate|tbf] [limit=1000]
#   sudo ./netns_setup.sh clear  <worker_id>
#   sudo ./netns_setup.sh destroy
#
# Each worker w gets:
#   Server namespace: pub_s<w>, iface veth_s<w>, IP 10.201.<w>.1/24
#   Client namespace: pub_c<w>, iface veth_c<w>, IP 10.201.<w>.2/24
set -euo pipefail

CMD="${1:?usage: $0 <create|apply|clear|destroy> ...}"

apply_one_iface() {
  local ns="$1"
  local dev="$2"
  local delay_ms="$3"
  local jitter_ms="$4"
  local loss_args="$5"
  local bw="$6"
  local shaper="$7"
  local limit="$8"

  ip netns exec "$ns" tc qdisc del dev "$dev" root 2>/dev/null || true

  if [[ "$shaper" == "tbf" ]]; then
    # Separate TBF rate limiter as child of netem (or root tbf + child netem)
    # Using root netem (delay + loss) -> child tbf (rate + burst + latency/limit)
    # Burst = 15400 B (~10 MTU); limit in bytes (~limit packets * 1500 B, capped cleanly)
    local tbf_limit_bytes
    tbf_limit_bytes=$(awk -v l="$limit" 'BEGIN{b = int(l * 1500); if (b < 20000) b = 20000; printf "%d", b}')
    # shellcheck disable=SC2086
    ip netns exec "$ns" tc qdisc add dev "$dev" root handle 1: netem delay "${delay_ms}ms" "${jitter_ms}ms" $loss_args limit "$limit"
    ip netns exec "$ns" tc qdisc add dev "$dev" parent 1:1 handle 10: tbf rate "${bw}mbit" burst 15400 limit "$tbf_limit_bytes"
  elif [[ "$shaper" == "tbf_root" ]]; then
    # Root TBF (rate shaping + queue drop) -> child netem (delay + loss)
    local tbf_limit_bytes
    tbf_limit_bytes=$(awk -v l="$limit" 'BEGIN{b = int(l * 1500); if (b < 20000) b = 20000; printf "%d", b}')
    ip netns exec "$ns" tc qdisc add dev "$dev" root handle 1: tbf rate "${bw}mbit" burst 15400 limit "$tbf_limit_bytes"
    # shellcheck disable=SC2086
    ip netns exec "$ns" tc qdisc add dev "$dev" parent 1:1 handle 10: netem delay "${delay_ms}ms" "${jitter_ms}ms" $loss_args limit "$limit"
  else
    # Default: single netem qdisc with integrated rate parameter (matching netem_setup.sh)
    # shellcheck disable=SC2086
    ip netns exec "$ns" tc qdisc add dev "$dev" root netem delay "${delay_ms}ms" "${jitter_ms}ms" $loss_args rate "${bw}mbit" limit "$limit"
  fi
}

case "$CMD" in
  create)
    N="${2:?missing num_workers}"
    for ((w=0; w<N; w++)); do
      NS_S="pub_s${w}"
      NS_C="pub_c${w}"
      VS="veth_s${w}"
      VC="veth_c${w}"
      ip netns del "$NS_S" 2>/dev/null || true
      ip netns del "$NS_C" 2>/dev/null || true
      ip link del "$VS" 2>/dev/null || true

      ip netns add "$NS_S"
      ip netns add "$NS_C"
      ip link add "$VS" type veth peer name "$VC"
      ip link set "$VS" netns "$NS_S"
      ip link set "$VC" netns "$NS_C"

      ip netns exec "$NS_S" ip link set lo up
      ip netns exec "$NS_C" ip link set lo up
      ip netns exec "$NS_S" ip addr add "10.201.${w}.1/24" dev "$VS"
      ip netns exec "$NS_C" ip addr add "10.201.${w}.2/24" dev "$VC"
      ip netns exec "$NS_S" ip link set "$VS" up
      ip netns exec "$NS_C" ip link set "$VC" up

      # Disable TSO/GSO/GRO on veth so netem sees real packet boundaries
      ip netns exec "$NS_S" ethtool -K "$VS" tso off gso off gro off 2>/dev/null || true
      ip netns exec "$NS_C" ethtool -K "$VC" tso off gso off gro off 2>/dev/null || true

      # Pre-warm ARP cache so trial 0 TTFT never includes ARP resolution delay
      ip netns exec "$NS_S" ping -c 1 -W 1 "10.201.${w}.2" >/dev/null 2>&1 || true
    done
    echo "created $N netns veth pairs (pub_s0..pub_s$((N-1)))"
    ;;

  apply)
    W="${2:?missing worker_id}"
    COND="${3:?missing cond 1..11}"
    SHAPER="${4:-netem_rate}"
    LIMIT="${5:-1000}"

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
      *)  echo "unknown condition $COND" >&2; exit 1 ;;
    esac

    DELAY_MS=$(awk -v r="$RTT" 'BEGIN{printf "%g", r/2}')
    JITTER_MS=2

    case "$M" in
      none)      LOSS="" ;;
      bernoulli) LOSS="loss random ${P}%" ;;
      ge)
        R_PCT=$(awk -v b="$B" 'BEGIN{printf "%.6f", 100.0/b}')
        PGB_PCT=$(awk -v p="$P" -v r="$R_PCT" 'BEGIN{printf "%.6f", p*r/(100.0-p)}')
        LOSS="loss gemodel ${PGB_PCT}% ${R_PCT}% 100% 0%" ;;
    esac

    apply_one_iface "pub_s${W}" "veth_s${W}" "$DELAY_MS" "$JITTER_MS" "$LOSS" "$BW" "$SHAPER" "$LIMIT"
    apply_one_iface "pub_c${W}" "veth_c${W}" "$DELAY_MS" "$JITTER_MS" "$LOSS" "$BW" "$SHAPER" "$LIMIT"
    ;;

  clear)
    W="${2:?missing worker_id}"
    ip netns exec "pub_s${W}" tc qdisc del dev "veth_s${W}" root 2>/dev/null || true
    ip netns exec "pub_c${W}" tc qdisc del dev "veth_c${W}" root 2>/dev/null || true
    ;;

  destroy)
    for ns in $(ip netns list 2>/dev/null | awk '{print $1}' | grep '^pub_[sc][0-9]\+$' || true); do
      ip netns del "$ns" 2>/dev/null || true
    done
    echo "destroyed all pub_* netns"
    ;;

  *)
    echo "unknown command: $CMD" >&2
    exit 1
    ;;
esac
