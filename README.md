# V-CloudHeal: Automated Self-Healing & Auto-Scaling Private Cloud Infrastructure

> **Course:** ITL422 Virtual Systems and Services Lab — Department of Computer Science, Bahria University, Islamabad  
> **Author:** Kashmallah Shah and Manahil Gul(01-135231-041 , 01-135231-048) | **Supervisor:** Ms. Sidra Ayesha

V-CloudHeal is a full-stack **closed-loop private cloud orchestration platform** combining virtualization (`VMware Workstation Pro / vmrun`), three-tier network micro-segmentation (`DMZ`, `Application`, `Database`), dynamic load balancing (`HAProxy 2.8+ Runtime API`), centralized monitoring (`Prometheus + Node Exporter + Alertmanager`), Python `FastAPI` orchestration, `PostgreSQL 15` (with zero-setup SQLite fallback for local demos), `Copy-on-Write` linked-clone provisioning, optional `AWS EC2` hybrid cloud bursting via `Boto3`, and an interactive NOC Administrative Dashboard (`HTML5 / CSS3 / JS / Chart.js`).

---

## Project Architecture

```
V-CloudHeal/
├── run.py                          # Unified launcher for Orchestrator + NOC Dashboard
├── docker-compose.yml              # Optional containerized multi-service stack
├── requirements.txt                # Python 3.10+ dependencies
├── .env.example                    # Environment & threshold configuration template
├── backend/
│   ├── app_server/main.py          # Layer 3 FastAPI workload application (/health, /metrics, /api/workload, /api/stress)
│   └── orchestrator/               # Layer 6 FastAPI Control Plane Orchestrator
│       ├── config.py               # Proposal thresholds (80%/25%, 2s scrape, 20s window, 30s cooldown, min=2)
│       ├── database.py             # SQLAlchemy 2.0 ORM engine (PostgreSQL 15 / SQLite)
│       ├── models.py               # All 8 tables (virtual_machines, alerts, scaling_events, recovery_events, ...)
│       ├── auth.py                 # Bcrypt + HMAC-SHA256 tokens + RBAC (admin, operator, viewer)
│       ├── services/
│       │   ├── vmware_driver.py    # vmrun CLI driver (linked clone, start/stop, guest service restart) + Simulation
│       │   ├── haproxy_driver.py   # HAProxy Runtime API socket (ready/maint/drain/weight) + Simulation
│       │   ├── aws_burst_driver.py # AWS Boto3 EC2 burst & termination with cost guardrails
│       │   ├── health_verifier.py  # Stage 5 post-action HTTP /health probe verification
│       │   ├── self_healer.py      # 10-step zero-touch self-healing with bounded retries
│       │   ├── auto_scaler.py      # 20s moving average C_avg(t), anti-flapping cooldown, CoW clones, AWS burst
│       │   └── telemetry_engine.py # 2s closed-loop telemetry, alert evaluation & WebSocket broadcaster
│       └── routers/                # Modular REST API endpoints (/api/auth, /api/dashboard, /api/vms, /api/alerts, ...)
├── frontend/                       # Layer 1/Management NOC Dashboard (HTML5, CSS3, ES6+, Chart.js)
├── infra/                          # Production VMware/Linux deployment configs
│   ├── haproxy/haproxy.cfg         # HAProxy 2.8+ DMZ config + restricted Runtime API socket
│   ├── prometheus/                 # 2s scrape targets + HighCPU/LowCPU/InstanceDown alert rules
│   ├── alertmanager/               # Webhook routing to FastAPI Orchestrator
│   ├── firewall/setup_ufw_rules.sh # 3-tier UFW micro-segmentation rules (blocks DMZ -> DB)
│   ├── database/init.sql           # PostgreSQL 15 schema
│   └── vmware/provision_lab.py     # Automated real-VM lab builder (golden appliance, cloud-init, linked clones)
├── docs/ARCHITECTURE.md            # Mermaid architecture & sequence diagrams
└── tests/                          # Automated unit & end-to-end integration tests (FR-01..FR-15, TC-01..TC-13)
```

---

## Quick Start (Local Control Plane & Dashboard)

1. **Install dependencies** (if not already installed):
   ```powershell
   pip install -r requirements.txt
   ```
2. **Start V-CloudHeal Control Plane & NOC Dashboard**:
   ```powershell
   python run.py
   ```
3. **Open the Dashboard**:
   Navigate to `http://127.0.0.1:8080` in your browser.

   **Sign-in accounts** (no credentials are hardcoded in the source). On first run the control plane generates one password per role and stores them in `.vcloudheal_credentials` at the project root:

   - **Admin** (`admin`) / **Operator** (`operator`) / **Viewer** (`viewer`, read-only)

   To read your generated passwords:
   ```powershell
   Get-Content .vcloudheal_credentials
   ```
   Or pin your own by setting `VCLOUDHEAL_ADMIN_PASSWORD`, `VCLOUDHEAL_OPERATOR_PASSWORD`, `VCLOUDHEAL_VIEWER_PASSWORD` in `.env` (environment always wins). In non-production environments the dashboard's **Demo Accounts** buttons fetch the active credentials from `GET /api/auth/demo-accounts` for one-click sign-in; that endpoint is disabled when `VCLOUDHEAL_ENV=production`.

   - **OpenAPI Docs:** `http://127.0.0.1:8080/docs`

4. **(Optional) Start a real Layer 3 Workload Node locally**:
   ```powershell
   uvicorn backend.app_server.main:app --host 127.0.0.1 --port 8000
   ```

---

## Running in Full VMware Workstation Pro Lab Mode

V-CloudHeal drives **real VMware Workstation Pro guests** over `vmrun` — no hardcoded/stubbed VMs. The orchestrator starts real linked clones, routes real HTTP traffic to them, and recovers them on real faults.

1. **Build the lab** (one command — seeds the golden appliance, injects cloud-init, and clones the app VMs):
   ```powershell
   python infra/vmware/provision_lab.py up
   ```
   This provisions a **Ubuntu 22.04 golden base** (`VM-APP-GOLDEN`, snapshot `golden-base-v1`) running the Layer-3 FastAPI workload, then creates `VM-APP-01` / `VM-APP-02` as **Copy-on-Write linked clones**. Identity is assigned per clone from its MAC (last octet = the VM's designed host octet); a `vcloudheal-netid.service` unit turns that into a static IP + instance id on every boot, and the workload auto-starts via a `Restart=always` systemd unit.
2. **Point the orchestrator at the lab**: copy `.env.example` to `.env` and set:
   ```ini
   VCLOUDHEAL_MODE=vmware
   VMRUN_PATH=C:\Program Files (x86)\VMware\VMware Workstation\vmrun.exe
   VMWARE_BASE_DIR=<project>\vms
   GOLDEN_VMX_PATH=<project>\vms\VM-APP-GOLDEN\VM-APP-GOLDEN.vmx
   APP_IP_PREFIX=192.168.229.     # the real VMnet8 (NAT) subnet on this host
   APP_IP_START_OCTET=20
   ```
   The proposal's `192.168.20.0/24` application tier is preserved by keeping the same host octets (`.20` golden, `.21`/`.22` apps) on the host's real NAT subnet — the designed per-tier subnets are documented in `docs/ARCHITECTURE.md`.
3. **Start the control plane**: `python run.py` — on startup it attaches the running guest IPs into the live load balancer, so VIP traffic and failover work immediately.

### Verified end-to-end (real guests)
| Scenario | Action | Result |
| --- | --- | --- |
| Round-robin | `GET /vip/api/workload` repeatedly | Alternates `VM-APP-01` ⇄ `VM-APP-02` |
| Failover | Crash a node (`POST :8000/api/crash?healthy=false`) | VIP returns `swapped:true`, keeps serving from the surviving guest (zero downtime) |
| Self-heal (service fault) | Crash a node, let telemetry detect it | `service_restart` → `recovered`, **MTTR ≈ 29 s** |
| Self-heal (VM loss) | Hard power-off a node's `.vmx` | `linked_clone_rebuild` from `golden-base-v1` → `recovered`, **MTTR ≈ 91 s** |
| Scale-up | Drive both guests to ~90% CPU (`POST :8000/api/load {"cpu_percent":90}`) | `scale_up`, 20 s moving avg **80.6% > 80%**, `2→3` → provisions `VM-APP-03` (`.23`) as a CoW linked clone and binds it into the VIP pool |
| Scale-down | Drop the load back to 0% | `scale_down`, 20 s moving avg **24.4% < 25%**, `3→2` → `VM-APP-03` removed and its clone directory reclaimed |

**Fault tolerance for detection:** a node must miss `UNHEALTHY_THRESHOLD` (default `3`) consecutive 2 s scrapes before self-healing fires, so a single transient blip never triggers a destructive rebuild. Recovery is **credential-free**: the orchestrator power-cycles the guest (`vmrun reset`), and the always-on systemd unit restores the workload — it never stores guest passwords.

**Real CPU load generator:** the guest workload keeps one vCPU busy per `VCLOUDHEAL_VCPU` using a **separate OS process per worker** ([main.py](file:///c:/Users/kashm/Desktop/V-CloudHeal/backend/app_server/main.py#L60-L98)), so a multi-vCPU guest can genuinely saturate its full budget and cross the scale-up threshold; a pure in-process loop would be GIL-bound to a single core. The workload source is delivered from this repo by `provision_lab.py`, so re-provisioning always picks up the current code.

---

## Running the Automated Test Suite

```powershell
python -m unittest discover -s tests -v
```
All tests verify `FR-01`..`FR-15`, `TC-01`..`TC-13`, moving-average math, anti-flapping cooldown enforcement, bounded self-healing retries, RBAC authorization, HAProxy safety guards, and AWS EC2 burst/cleanup.
