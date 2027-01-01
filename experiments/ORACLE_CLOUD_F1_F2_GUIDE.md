# Zero-Cost Oracle Cloud Always Free Setup Guide (Experiments F1 & F2)

This guide sets up a **$0/month** Oracle Cloud Always Free Ubuntu 24.04 VM as your remote WAN server for live Wi-Fi (`F1`, e.g., campus `eduroam` strong + weak signal) and mobile 4G/5G (`F2`, stationary + moving) field experiments.

---

## 1. Create the Free Oracle Cloud VM (~5 minutes)
1. Sign up at https://www.oracle.com/cloud/free/ (**Always Free** tier — no recurring charges).
2. In the OCI Console: **Compute → Instances → Create Instance**:
   - **Image:** `Canonical Ubuntu 24.04`
   - **Shape:** `VM.Standard.A1.Flex` (Always Free ARM: 1–2 OCPUs, 6–12 GB RAM) *or* `VM.Standard.E2.1.Micro` (Always Free AMD: 1 OCPU, 1 GB RAM).
   - **Networking:** Assign a **Public IPv4 address**.
   - **SSH Keys:** Download the generated private key (`ssh-key-*.key`).

## 2. Open OCI VCN Security List Ports (~2 minutes)
In your instance page, click the **Subnet** → **Default Security List** → **Add Ingress Rules**:

| Source CIDR | IP Protocol | Destination Port Range | Purpose |
| :--- | :--- | :--- | :--- |
| `0.0.0.0/0` | TCP | `9000-9050` | Control channel (`9000`) + TCP CUBIC/BBR streams |
| `0.0.0.0/0` | UDP | `9001-9050` | UDP protocols (`b1_tuned_rg`, `b1_tfrc_split`, `dup`, `eloquent`, `retx_only`) + QUIC |
| `0.0.0.0/0` | ICMP (Type 8) | *(leave blank)* | Baseline RTT/jitter ping verification |

## 3. One-Command Server Bootstrap on the VM (~2 minutes)
SSH into your new Ubuntu VM (`ssh -i ssh-key-*.key ubuntu@<VM_PUBLIC_IP>`) and run:

```bash
curl -fsSL https://raw.githubusercontent.com/Shah-zaibAly/LLM-Token-Streaming/publication-experiments/experiments/oracle_cloud_setup.sh | sudo bash
```

What this script does automatically:
- Enables Linux **TCP BBR** + `fq` qdisc.
- Fixes Oracle Cloud Ubuntu's built-in `iptables REJECT` rule (inserts `ACCEPT` rules at the top and persists them).
- Installs `aioquic`, `cryptography`, and `iperf3`, clones `publication-experiments`, and starts `llm-field-server.service` on port `9000`.

## 4. Run Live Field Experiments from Your Laptop (Linux or Windows)
Replace `<VM_IP>` with your Oracle Cloud VM public IP. Every trial flushes + `fsync`s row-by-row to `results_pub/f1_f2_field_runs.csv` (safe to Ctrl-C and resume anytime) and uses randomized interleaved protocol order to eliminate time-of-day wireless bias.

```bash
# F1a: Strong campus eduroam Wi-Fi (near AP)
python3 experiments/run_field_f1_f2.py --role client \
  --server-ip <VM_IP> --network-tag eduroam_strong --trials 20

# F1b: Weak campus eduroam Wi-Fi (far corner / corridor, -75 dBm or worse)
python3 experiments/run_field_f1_f2.py --role client \
  --server-ip <VM_IP> --network-tag eduroam_weak --trials 20

# F2a: Mobile 4G/5G hotspot (stationary)
python3 experiments/run_field_f1_f2.py --role client \
  --server-ip <VM_IP> --network-tag mobile_4g_static --trials 20

# F2b: Mobile 4G/5G hotspot (walking / commuting)
python3 experiments/run_field_f1_f2.py --role client \
  --server-ip <VM_IP> --network-tag mobile_4g_moving --trials 20
```

> **Two-Laptop Zero-Cloud Fallback (No OCI Account Needed):**
> Run `python3 experiments/run_field_f1_f2.py --role server --bind 0.0.0.0 --ctrl-port 9000` on a teammate's laptop or campus lab PC, and point `--server-ip` at its IP address!

## 5. Regenerate Paper Tables & PDF
Once `results_pub/f1_f2_field_summary.csv` is generated:
```bash
python3 experiments/generate_linux_latex_tables.py
python3 experiments/build_paper_pdf.py
```
