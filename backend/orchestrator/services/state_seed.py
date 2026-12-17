"""Bootstrap inventory and sign-in accounts from configuration and the live host.

Telemetry columns start at zero. Local mode fills them from process, disk, and HTTP probes.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy.orm import Session

from ..auth import hash_password, verify_password
from ..config import settings
from ..models import SystemMetric, User, VirtualMachine
from .account_secrets import CURRENT_ACCOUNTS, resolve_account_passwords
from .local_runtime import local_runtime


def _vmx_if_present(vm_id: str) -> str | None:
    candidate = Path(settings.vmware_base_dir) / vm_id / f"{vm_id}.vmx"
    if candidate.exists():
        return str(candidate)
    if vm_id == "VM-APP-GOLDEN":
        golden = Path(settings.golden_vmx_path)
        if golden.exists():
            return str(golden)
    return None


def _blank_vm(**kwargs) -> VirtualMachine:
    kwargs.setdefault("cpu_percent", 0.0)
    kwargs.setdefault("memory_percent", 0.0)
    kwargs.setdefault("disk_percent", 0.0)
    kwargs.setdefault("disk_gb", 0.0)
    kwargs.setdefault("disk_used_gb", 0.0)
    kwargs.setdefault("latency_ms", 0.0)
    kwargs.setdefault("active_connections", 0)
    return VirtualMachine(**kwargs)


def _sync_users(db: Session) -> None:
    passwords = resolve_account_passwords()
    existing = {u.username: u for u in db.query(User).all()}
    for account_role, password in passwords.items():
        meta_user = next(a for a in CURRENT_ACCOUNTS if a["username"] == account_role)
        user = existing.get(account_role)
        if user is None:
            db.add(
                User(
                    username=account_role,
                    email=meta_user["email"],
                    full_name=meta_user["full_name"],
                    role=account_role,
                    hashed_password=hash_password(password),
                    is_active=True,
                )
            )
        elif not verify_password(password, user.hashed_password):
            user.hashed_password = hash_password(password)
    db.flush()


def seed_initial_state(db: Session) -> None:
    """Create the control-plane accounts and the configured node inventory when the database is empty."""
    _sync_users(db)

    if db.query(VirtualMachine).count() == 0:
        app_port = settings.app_port
        p_oct = settings.app_ip_start_octet
        db_is_sqlite = settings.database_url.startswith("sqlite")
        db.add_all(
            [
                _blank_vm(
                    vm_id="VM-LB",
                    name="HAProxy Edge Load Balancer",
                    ip_address=settings.lb_ip,
                    port=settings.vip_port,
                    network_tier="DMZ",
                    subnet=settings.dmz_subnet,
                    role="load_balancer",
                    state="running",
                    haproxy_state="n/a",
                    haproxy_weight=0,
                    vcpu=1,
                    ram_mb=1024,
                    clone_type="full",
                    is_protected=True,
                    is_healthy=True,
                    vmx_path=_vmx_if_present("VM-LB"),
                ),
                _blank_vm(
                    vm_id="VM-APP-01",
                    name="Application worker 01",
                    ip_address=f"{settings.app_ip_prefix}{p_oct + 1}",
                    port=app_port,
                    listen_port=app_port,
                    network_tier="Application",
                    subnet=settings.app_subnet,
                    role="app_server",
                    state="running",
                    haproxy_state="ready",
                    haproxy_weight=100,
                    vcpu=1,
                    ram_mb=512,
                    clone_type="linked_cow",
                    parent_vm="VM-APP-GOLDEN",
                    is_protected=False,
                    is_healthy=True,
                    vmx_path=_vmx_if_present("VM-APP-01"),
                ),
                _blank_vm(
                    vm_id="VM-APP-02",
                    name="Application worker 02",
                    ip_address=f"{settings.app_ip_prefix}{p_oct + 2}",
                    port=app_port,
                    listen_port=app_port,
                    network_tier="Application",
                    subnet=settings.app_subnet,
                    role="app_server",
                    state="running",
                    haproxy_state="ready",
                    haproxy_weight=100,
                    vcpu=1,
                    ram_mb=512,
                    clone_type="linked_cow",
                    parent_vm="VM-APP-GOLDEN",
                    is_protected=False,
                    is_healthy=True,
                    vmx_path=_vmx_if_present("VM-APP-02"),
                ),
                _blank_vm(
                    vm_id="VM-DB",
                    name="Embedded SQLite database" if db_is_sqlite else "PostgreSQL database",
                    ip_address=settings.db_ip,
                    port=0 if db_is_sqlite else settings.db_port,
                    network_tier="Database",
                    subnet=settings.db_subnet,
                    role="database",
                    state="running",
                    haproxy_state="n/a",
                    haproxy_weight=0,
                    vcpu=1,
                    ram_mb=512,
                    clone_type="full",
                    is_protected=True,
                    is_healthy=True,
                    vmx_path=_vmx_if_present("VM-DB"),
                ),
                _blank_vm(
                    vm_id="VM-APP-GOLDEN",
                    name="Golden workload template",
                    ip_address=f"{settings.app_ip_prefix}{p_oct}",
                    port=app_port,
                    network_tier="Application",
                    subnet=settings.app_subnet,
                    role="golden_base",
                    state="stopped",
                    haproxy_state="n/a",
                    haproxy_weight=0,
                    vcpu=1,
                    ram_mb=512,
                    clone_type="full",
                    is_protected=True,
                    is_healthy=True,
                    vmx_path=_vmx_if_present("VM-APP-GOLDEN"),
                ),
            ]
        )
        db.flush()

    db.commit()


def _measure_vmx_vmdk_gb(vmx_path: str | None) -> float:
    if not vmx_path:
        return 0.0
    vm_dir = Path(vmx_path).parent
    if not vm_dir.exists():
        return 0.0
    total_bytes = sum(p.stat().st_size for p in vm_dir.glob("*.vmdk") if p.is_file())
    return round(total_bytes / (1024 * 1024 * 1024), 4)


def reconcile_live_inventory(db: Session) -> None:
    """Sync inventory disk/RAM/port metadata from real local workspaces or real VMware .vmx/.vmdk files."""
    import psutil
    from ..config import BASE_DIR

    if settings.mode == "vmware":
        golden = db.query(VirtualMachine).filter(VirtualMachine.vm_id == "VM-APP-GOLDEN").first()
        golden_gb = _measure_vmx_vmdk_gb(golden.vmx_path if golden else settings.golden_vmx_path)
        db_file = BASE_DIR / "vcloudheal.db"
        db_gb = round(db_file.stat().st_size / (1024 * 1024 * 1024), 4) if db_file.exists() else 0.001

        for vm in db.query(VirtualMachine).all():
            # Clear stale local-mode process PIDs/loopback ports when running in VMware mode
            if vm.role in {"app_server", "cloud_burst"}:
                vm.pid = None
                vm.listen_port = None
                if vm.vmx_path and Path(vm.vmx_path).exists():
                    # Read real vCPU/RAM from .vmx
                    for line in Path(vm.vmx_path).read_text(encoding="utf-8", errors="replace").splitlines():
                        if "=" in line:
                            k, v = [x.strip() for x in line.split("=", 1)]
                            val = v.strip('"')
                            if k == "memsize" and val.isdigit():
                                vm.ram_mb = int(val)
                            elif k == "numvcpus" and val.isdigit():
                                vm.vcpu = int(val)
            if vm.vmx_path and Path(vm.vmx_path).exists():
                used_gb = _measure_vmx_vmdk_gb(vm.vmx_path)
                vm.disk_used_gb = used_gb
                vm.disk_gb = golden_gb if (vm.clone_type == "linked_cow" and golden_gb > 0) else used_gb
            elif vm.role == "load_balancer":
                vm.cpu_percent = round(psutil.cpu_percent(interval=None), 2)
                vm.memory_percent = round(psutil.virtual_memory().percent, 2)
                vm.disk_gb = 10.0
                vm.disk_used_gb = 0.02
            elif vm.role == "database":
                vm.cpu_percent = round(psutil.cpu_percent(interval=None), 2)
                vm.memory_percent = round(psutil.virtual_memory().percent, 2)
                vm.disk_gb = 10.0
                vm.disk_used_gb = max(0.001, db_gb)
        db.commit()
        return
    if settings.mode != "local":
        return
    local_runtime.ensure_golden_base()
    db_is_sqlite = settings.database_url.startswith("sqlite")
    for vm in db.query(VirtualMachine).all():
        if vm.vmx_path and not Path(vm.vmx_path).exists():
            vm.vmx_path = None
        vm.cpu_percent = 0.0
        vm.memory_percent = 0.0
        vm.disk_percent = 0.0
        vm.latency_ms = 0.0
        vm.active_connections = 0
        # Restore the designed three-tier addressing (Section 6.2) for every managed node.
        if vm.role == "load_balancer":
            vm.ip_address = settings.lb_ip
            vm.port = settings.vip_port
        elif vm.role == "database":
            vm.ip_address = settings.db_ip
            if db_is_sqlite:
                vm.port = 0
        elif vm.role == "golden_base":
            vm.ip_address = f"{settings.app_ip_prefix}{settings.app_ip_start_octet}"
        elif vm.role == "app_server":
            suffix = vm.vm_id.rsplit("-", 1)[-1]
            if suffix.isdigit():
                vm.ip_address = f"{settings.app_ip_prefix}{settings.app_ip_start_octet + int(suffix)}"
            vm.port = settings.app_port
            vm.listen_port = settings.app_port
        if vm.role == "golden_base":
            projected = local_runtime.measure_template_gb()
            vm.disk_gb = projected
            vm.disk_used_gb = projected
            vm.is_healthy = local_runtime.golden_dir.exists()
    db.query(SystemMetric).delete()
    db.commit()
