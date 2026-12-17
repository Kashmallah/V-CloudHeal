#!/usr/bin/env bash
# Ubuntu Server 22.04 LTS Golden Base Image Setup (VM-APP-GOLDEN)
# Run once before powering off and taking VMware snapshot 'golden-base-v1'.

set -euo pipefail

apt-get update && apt-get install -y python3 python3-pip python3-venv curl wget ufw open-vm-tools

# Install Prometheus Node Exporter (:9100)
NODE_EXPORTER_VERSION="1.8.2"
wget -q "https://github.com/prometheus/node_exporter/releases/download/v${NODE_EXPORTER_VERSION}/node_exporter-${NODE_EXPORTER_VERSION}.linux-amd64.tar.gz" -O /tmp/node_exporter.tar.gz
tar -xzf /tmp/node_exporter.tar.gz -C /tmp
cp "/tmp/node_exporter-${NODE_EXPORTER_VERSION}.linux-amd64/node_exporter" /usr/local/bin/
useradd --no-create-home --shell /bin/false node_exporter || true

cat <<'EOF' > /etc/systemd/system/node_exporter.service
[Unit]
Description=Prometheus Node Exporter
After=network.target

[Service]
User=node_exporter
ExecStart=/usr/local/bin/node_exporter
Restart=always

[Install]
WantedBy=multi-user.target
EOF

# Install V-CloudHeal FastAPI Workload App (:8000)
mkdir -p /opt/vcloudheal
python3 -m venv /opt/vcloudheal/venv
/opt/vcloudheal/venv/bin/pip install --no-cache-dir fastapi uvicorn psutil

cat <<'EOF' > /etc/systemd/system/vcloudheal-app.service
[Unit]
Description=V-CloudHeal FastAPI Application Node
After=network.target

[Service]
WorkingDirectory=/opt/vcloudheal
ExecStart=/opt/vcloudheal/venv/bin/uvicorn backend.app_server.main:app --host 0.0.0.0 --port 8000
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable node_exporter vcloudheal-app
echo "Golden base setup complete. Power off VM and take snapshot 'golden-base-v1'."
