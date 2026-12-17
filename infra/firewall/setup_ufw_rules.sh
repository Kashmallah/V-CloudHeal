#!/usr/bin/env bash
# V-CloudHeal Three-Tier Micro-Segmentation UFW Firewall Script (Section 6.2 & 6.3)
# Usage: sudo bash setup_ufw_rules.sh <dmz|app|db>

set -euo pipefail

TIER="${1:-}"
if [[ -z "$TIER" ]]; then
  echo "Usage: $0 <dmz|app|db>"
  exit 1
fi

ufw --force reset
ufw default deny incoming
ufw default allow outgoing

case "$TIER" in
  dmz)
    # VM-LB (192.168.10.10): Allow HTTP/HTTPS from users, SSH & Runtime API from mgmt host only
    ufw allow 80/tcp comment "Public HTTP to HAProxy"
    ufw allow 443/tcp comment "Public HTTPS to HAProxy"
    ufw allow from 192.168.10.1 to any port 9999 proto tcp comment "Restricted HAProxy Runtime API"
    ufw allow from 192.168.10.1 to any port 9100 proto tcp comment "Prometheus Node Exporter"
    ufw allow from 192.168.10.1 to any port 22 proto tcp comment "Admin SSH"
    ;;
  app)
    # VM-APP-01..N (192.168.20.0/24): Allow port 8000 ONLY from DMZ HAProxy, 9100 from monitoring
    ufw allow from 192.168.10.10 to any port 8000 proto tcp comment "HAProxy DMZ -> App Server"
    ufw allow from 192.168.20.1 to any port 8000 proto tcp comment "Orchestrator Health Verification"
    ufw allow from 192.168.20.1 to any port 9100 proto tcp comment "Prometheus Node Exporter"
    ufw allow from 192.168.20.1 to any port 22 proto tcp comment "Admin SSH"
    ;;
  db)
    # VM-DB (192.168.30.50): Allow PostgreSQL 5432 ONLY from Application Subnet (192.168.20.0/24)
    # Direct DMZ (192.168.10.0/24) -> DB access is explicitly DENIED.
    ufw deny from 192.168.10.0/24 to any port 5432 proto tcp comment "Block direct DMZ -> DB"
    ufw allow from 192.168.20.0/24 to any port 5432 proto tcp comment "App Tier -> PostgreSQL"
    ufw allow from 192.168.30.1 to any port 9100 proto tcp comment "Prometheus Node Exporter"
    ufw allow from 192.168.30.1 to any port 22 proto tcp comment "Admin SSH"
    ;;
  *)
    echo "Unknown tier: $TIER (expected dmz, app, or db)"
    exit 1
    ;;
esac

ufw --force enable
ufw status verbose
