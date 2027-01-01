#!/usr/bin/env bash
# Turnkey setup script for Oracle Cloud Always Free Ubuntu 24.04 VM (ARM A1.Flex or AMD E2.1.Micro)
# Sets up TCP BBR, fixes OCI's default iptables REJECT rule, installs Python deps (aioquic/cryptography),
# clones the `publication-experiments` branch, and installs an optional systemd service.
#
# Usage on fresh Oracle Cloud Ubuntu VM:
#   curl -fsSL https://raw.githubusercontent.com/Shah-zaibAly/LLM-Token-Streaming/publication-experiments/experiments/oracle_cloud_setup.sh | sudo bash
# Or after cloning:
#   sudo bash experiments/oracle_cloud_setup.sh
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/Shah-zaibAly/LLM-Token-Streaming.git}"
BRANCH="${BRANCH:-publication-experiments}"
INSTALL_DIR="${INSTALL_DIR:-/opt/llm-token-streaming}"
CTRL_PORT="${CTRL_PORT:-9000}"
DATA_PORT_MIN="${DATA_PORT_MIN:-9001}"
DATA_PORT_MAX="${DATA_PORT_MAX:-9050}"

echo "=== [1/5] Installing system packages ==="
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq git python3 python3-pip python3-venv iperf3 iproute2 iptables-persistent

echo "=== [2/5] Enabling Linux TCP BBR + fq qdisc ==="
modprobe tcp_bbr || true
cat >/etc/sysctl.d/99-llm-streaming.conf <<'EOF'
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr
net.core.rmem_max = 16777216
net.core.wmem_max = 16777216
EOF
sysctl --system >/dev/null

echo "=== [3/5] Opening firewall ports (fixing OCI default iptables REJECT trap) ==="
# Oracle Cloud Ubuntu images ship with an iptables INPUT REJECT rule that blocks ports
# even after you open them in the OCI VCN Security List. Insert ACCEPT rules at the top.
for proto in tcp udp; do
  iptables -C INPUT -p "$proto" --dport "${CTRL_PORT}:${DATA_PORT_MAX}" -j ACCEPT 2>/dev/null \
    || iptables -I INPUT 1 -p "$proto" --dport "${CTRL_PORT}:${DATA_PORT_MAX}" -j ACCEPT
done
# Also allow ICMP echo for RTT baseline measurements
iptables -C INPUT -p icmp --icmp-type echo-request -j ACCEPT 2>/dev/null \
  || iptables -I INPUT 1 -p icmp --icmp-type echo-request -j ACCEPT
netfilter-persistent save || true

if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
  ufw allow "${CTRL_PORT}:${DATA_PORT_MAX}/tcp"
  ufw allow "${CTRL_PORT}:${DATA_PORT_MAX}/udp"
fi

echo "=== [4/5] Cloning repository (${BRANCH}) and installing Python packages ==="
if [ -d "${INSTALL_DIR}/.git" ]; then
  git -C "${INSTALL_DIR}" fetch origin "${BRANCH}"
  git -C "${INSTALL_DIR}" checkout "${BRANCH}"
  git -C "${INSTALL_DIR}" reset --hard "origin/${BRANCH}"
else
  git clone --branch "${BRANCH}" --depth 1 "${REPO_URL}" "${INSTALL_DIR}"
fi

pip3 install --break-system-packages -q aioquic cryptography

echo "=== [5/5] Installing systemd service llm-field-server.service ==="
cat >/etc/systemd/system/llm-field-server.service <<EOF
[Unit]
Description=LLM Token Streaming F1/F2 Field Experiment Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${INSTALL_DIR}
ExecStart=/usr/bin/python3 ${INSTALL_DIR}/experiments/run_field_f1_f2.py --role server --bind 0.0.0.0 --ctrl-port ${CTRL_PORT} --data-port-min ${DATA_PORT_MIN} --data-port-max ${DATA_PORT_MAX}
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now llm-field-server.service
sleep 1
systemctl --no-pager status llm-field-server.service || true

PUB_IP="$(curl -fsS --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
echo ""
echo "=================================================================="
echo "Oracle Cloud Field Server READY!"
echo "  Public IP    : ${PUB_IP}"
echo "  Control Port : TCP ${CTRL_PORT}"
echo "  Data Ports   : TCP & UDP ${DATA_PORT_MIN}-${DATA_PORT_MAX}"
echo "  Verify OCI VCN Security List allows ingress:"
echo "    - TCP ${CTRL_PORT}-${DATA_PORT_MAX} from 0.0.0.0/0"
echo "    - UDP ${DATA_PORT_MIN}-${DATA_PORT_MAX} from 0.0.0.0/0"
echo ""
echo "Run from your laptop (eduroam Wi-Fi or 4G/5G hotspot):"
echo "  python3 experiments/run_field_f1_f2.py --role client \\"
echo "    --server-ip ${PUB_IP} --ctrl-port ${CTRL_PORT} \\"
echo "    --network-tag eduroam_weak --trials 20"
echo "=================================================================="
