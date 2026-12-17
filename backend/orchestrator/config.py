"""Centralized configuration for V-CloudHeal Control Plane Orchestrator (zero hardcoded secrets or static paths)."""

from __future__ import annotations

import os
import secrets
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parents[2]
ENV_FILE = BASE_DIR / ".env"
SECRET_FILE = BASE_DIR / ".vcloudheal_secret"
load_dotenv(ENV_FILE)


def local_route_ip(design_ip: str) -> str:
    """Map a designed three-tier VM address onto a dedicated Windows loopback alias.

    Windows reserves the whole 127.0.0.0/8 block, so every node can genuinely bind
    and be reached on its own address (127.0.0.<host-octet>) while the designed
    192.168.x address stays authoritative for display/documentation.
    """
    try:
        octet = int(str(design_ip).strip().split(".")[-1])
    except (ValueError, IndexError):
        return design_ip
    return f"127.0.0.{octet}"


def _get_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _get_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


def _get_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw)


def _resolve_secret_key() -> str:
    env_key = os.getenv("SECRET_KEY", "").strip()
    if env_key:
        return env_key
    if SECRET_FILE.exists():
        stored = SECRET_FILE.read_text(encoding="utf-8").strip()
        if stored:
            return stored
    generated = secrets.token_urlsafe(32)
    try:
        SECRET_FILE.write_text(generated, encoding="utf-8")
    except OSError:
        pass
    return generated


def _resolve_webhook_token() -> str:
    return os.getenv("ALERTMANAGER_WEBHOOK_TOKEN", "").strip()


def _detect_vmrun_path() -> str:
    env_path = os.getenv("VMRUN_PATH", "").strip()
    if env_path:
        return env_path
    found = shutil.which("vmrun")
    if found:
        return found
    candidates = [
        Path(r"C:\Program Files (x86)\VMware\VMware Workstation\vmrun.exe"),
        Path(r"C:\Program Files\VMware\VMware Workstation\vmrun.exe"),
        Path("/usr/bin/vmrun"),
        Path("/Applications/VMware Fusion.app/Contents/Library/vmrun"),
    ]
    for cand in candidates:
        if cand.exists():
            return str(cand)
    return ""


def _detect_vmware_base_dir() -> str:
    env_dir = os.getenv("VMWARE_BASE_DIR", "").strip()
    if env_dir:
        return env_dir
    docs_vms = Path.home() / "Documents" / "Virtual Machines"
    if docs_vms.exists():
        return str(docs_vms)
    return str(BASE_DIR / "vms")


def _detect_golden_vmx(base_dir: str) -> str:
    env_vmx = os.getenv("GOLDEN_VMX_PATH", "").strip()
    if env_vmx:
        return env_vmx
    base = Path(base_dir)
    if base.exists():
        for p in sorted(base.rglob("*.vmx")):
            if "golden" in p.stem.lower():
                return str(p)
    return str(base / "VM-APP-GOLDEN" / "VM-APP-GOLDEN.vmx")


@dataclass
class Settings:
    """Runtime settings aligned with V-CloudHeal proposal parameters."""

    env: str = field(default_factory=lambda: os.getenv("VCLOUDHEAL_ENV", "development"))
    # Modes: "local" (real OS FastAPI worker processes + live HTTP proxy/swapping), "vmware" (real vmrun + HAProxy + Prom), "simulation" (unit tests)
    mode: str = field(default_factory=lambda: os.getenv("VCLOUDHEAL_MODE", "local"))

    host: str = field(default_factory=lambda: os.getenv("ORCHESTRATOR_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _get_int("ORCHESTRATOR_PORT", 8080))
    vip_port: int = field(default_factory=lambda: _get_int("VIP_PORT", 8000))
    runtime_dir: str = field(
        default_factory=lambda: os.getenv("RUNTIME_DIR", str(BASE_DIR / ".vcloudheal_runtime"))
    )
    database_url: str = field(
        default_factory=lambda: os.getenv("DATABASE_URL", f"sqlite:///{(BASE_DIR / 'vcloudheal.db').as_posix()}")
    )

    secret_key: str = field(default_factory=_resolve_secret_key)
    alertmanager_webhook_token: str = field(default_factory=_resolve_webhook_token)
    token_ttl_seconds: int = field(default_factory=lambda: _get_int("TOKEN_TTL_SECONDS", 86400))

    # Three-Tier Network Topology Configuration (Proposal Section 6.2)
    dmz_subnet: str = field(default_factory=lambda: os.getenv("DMZ_SUBNET", "192.168.10.0/24"))
    app_subnet: str = field(default_factory=lambda: os.getenv("APP_SUBNET", "192.168.20.0/24"))
    db_subnet: str = field(default_factory=lambda: os.getenv("DB_SUBNET", "192.168.30.0/24"))
    lb_ip: str = field(default_factory=lambda: os.getenv("LB_IP", "192.168.10.10"))
    app_ip_prefix: str = field(default_factory=lambda: os.getenv("APP_IP_PREFIX", "192.168.20."))
    app_ip_start_octet: int = field(default_factory=lambda: _get_int("APP_IP_START_OCTET", 20))
    app_port: int = field(default_factory=lambda: _get_int("APP_PORT", 8000))
    db_ip: str = field(default_factory=lambda: os.getenv("DB_IP", "192.168.30.50"))
    db_port: int = field(default_factory=lambda: _get_int("DB_PORT", 5432))

    # Proposal Section 6.7 & 11.1 Auto-Scaling Parameters
    scrape_interval_seconds: int = field(default_factory=lambda: _get_int("SCRAPE_INTERVAL_SECONDS", 2))
    observation_window_seconds: int = field(default_factory=lambda: _get_int("OBSERVATION_WINDOW_SECONDS", 20))
    scale_up_cpu_threshold: float = field(default_factory=lambda: _get_float("SCALE_UP_CPU_THRESHOLD", 80.0))
    scale_down_cpu_threshold: float = field(default_factory=lambda: _get_float("SCALE_DOWN_CPU_THRESHOLD", 25.0))
    cooldown_seconds: int = field(default_factory=lambda: _get_int("COOLDOWN_SECONDS", 30))
    min_app_instances: int = field(default_factory=lambda: _get_int("MIN_APP_INSTANCES", 2))
    max_local_app_instances: int = field(default_factory=lambda: _get_int("MAX_LOCAL_APP_INSTANCES", 4))
    drain_period_seconds: int = field(default_factory=lambda: _get_int("DRAIN_PERIOD_SECONDS", 4))

    # Proposal Section 6.6 & 11.3 Self-Healing Parameters
    max_recovery_retries: int = field(default_factory=lambda: _get_int("MAX_RECOVERY_RETRIES", 3))
    recovery_timeout_seconds: int = field(default_factory=lambda: _get_int("RECOVERY_TIMEOUT_SECONDS", 60))
    health_check_interval_seconds: int = field(default_factory=lambda: _get_int("HEALTH_CHECK_INTERVAL_SECONDS", 2))
    # Consecutive failed scrapes required before a node is declared down and self-healing fires.
    # Prevents a single transient timeout from triggering a destructive VM rebuild.
    unhealthy_threshold: int = field(default_factory=lambda: _get_int("UNHEALTHY_THRESHOLD", 3))

    # VMware Workstation Pro / vmrun (auto-detected if not set in .env)
    vmrun_path: str = field(default_factory=_detect_vmrun_path)
    vmware_base_dir: str = field(default_factory=_detect_vmware_base_dir)
    golden_vmx_path: str = field(default="")
    golden_snapshot_name: str = field(default_factory=lambda: os.getenv("GOLDEN_SNAPSHOT_NAME", "golden-base-v1"))
    vm_guest_user: str = field(default_factory=lambda: os.getenv("VM_GUEST_USER", "ubuntu"))
    vm_guest_password: str = field(default_factory=lambda: os.getenv("VM_GUEST_PASSWORD", ""))
    clone_ram_mb: int = field(default_factory=lambda: _get_int("CLONE_RAM_MB", 1536))

    # HAProxy Runtime API
    haproxy_socket_host: str = field(default_factory=lambda: os.getenv("HAPROXY_SOCKET_HOST", os.getenv("LB_IP", "192.168.10.10")))
    haproxy_socket_port: int = field(default_factory=lambda: _get_int("HAPROXY_SOCKET_PORT", 9999))
    haproxy_backend_name: str = field(default_factory=lambda: os.getenv("HAPROXY_BACKEND_NAME", "app_backend"))

    # Prometheus
    prometheus_url: str = field(default_factory=lambda: os.getenv("PROMETHEUS_URL", "http://127.0.0.1:9090"))

    # Hybrid Cloud Bursting (AWS EC2)
    hybrid_cloud_burst_enabled: bool = field(default_factory=lambda: _get_bool("HYBRID_CLOUD_BURST_ENABLED", True))
    aws_simulation_mode: bool = field(default_factory=lambda: _get_bool("AWS_SIMULATION_MODE", True))
    aws_region: str = field(default_factory=lambda: os.getenv("AWS_REGION", "us-east-1"))
    aws_ami_id: str = field(default_factory=lambda: os.getenv("AWS_AMI_ID", "ami-0c7217cdde317cfec"))
    aws_instance_type: str = field(default_factory=lambda: os.getenv("AWS_INSTANCE_TYPE", "t2.micro"))
    aws_subnet_id: str = field(default_factory=lambda: os.getenv("AWS_SUBNET_ID", ""))
    aws_security_group_id: str = field(default_factory=lambda: os.getenv("AWS_SECURITY_GROUP_ID", ""))
    aws_max_burst_instances: int = field(default_factory=lambda: _get_int("AWS_MAX_BURST_INSTANCES", 2))

    def __post_init__(self) -> None:
        if not self.golden_vmx_path:
            self.golden_vmx_path = _detect_golden_vmx(self.vmware_base_dir)

    @property
    def observation_sample_count(self) -> int:
        """Number of samples N in the moving average window C_avg(t) = (1/N) * sum(C(t-i))."""
        return max(1, self.observation_window_seconds // max(1, self.scrape_interval_seconds))


def persist_env_settings(updates: dict[str, str]) -> None:
    """Update or insert key=value pairs in .env without losing existing entries."""
    lines: list[str] = []
    if ENV_FILE.exists():
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    remaining = dict(updates)
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            new_lines.append(line)
            continue
        key = line.split("=", 1)[0].strip()
        if key in remaining:
            new_lines.append(f"{key}={remaining.pop(key)}")
        else:
            new_lines.append(line)
    for key, val in remaining.items():
        new_lines.append(f"{key}={val}")
    ENV_FILE.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


settings = Settings()
