"""VMware Workstation Pro discovery, snapshot, binding, and runtime mode configuration router (/api/vmware)."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..auth import get_current_user, require_operator
from ..config import persist_env_settings, settings
from ..database import get_db
from ..models import InfrastructureAction, User, VirtualMachine
from ..services.haproxy_driver import haproxy_driver
from ..services.vmware_driver import vmware_driver

router = APIRouter(prefix="/api/vmware", tags=["VMware & Cluster Setup"])


class ModeChangeRequest(BaseModel):
    mode: str = Field(..., pattern="^(local|vmware|simulation)$")


class BindVMXRequest(BaseModel):
    vm_id: str = Field(..., min_length=2, max_length=64)
    vmx_path: str = Field(..., min_length=5, max_length=500)
    snapshot_name: str | None = None


class SnapshotCreateRequest(BaseModel):
    vmx_path: str = Field(..., min_length=5, max_length=500)
    snapshot_name: str = Field(default="golden-base-v1", min_length=2, max_length=64)


class DeployAgentRequest(BaseModel):
    vm_id: str = Field(..., min_length=2, max_length=64)
    guest_user: str | None = None
    guest_password: str = Field(..., min_length=1, max_length=128)


class AttachISORequest(BaseModel):
    vmx_path: str = Field(..., min_length=5, max_length=500)
    iso_path: str = Field(..., min_length=5, max_length=500)


class CreateCloneRequest(BaseModel):
    vm_id: str = Field(..., min_length=2, max_length=64)
    start_gui: bool = False


class CreateFromISORequest(BaseModel):
    vm_id: str = Field(..., min_length=2, max_length=64)
    iso_path: str = Field(..., min_length=5, max_length=500)
    ram_mb: int = Field(default=1536, ge=512, le=8192)
    disk_gb: int = Field(default=20, ge=5, le=200)
    start_vm: bool = True
    start_gui: bool = True


class ClusterConfigUpdateRequest(BaseModel):
    vmware_base_dir: str | None = None
    golden_vmx_path: str | None = None
    golden_snapshot_name: str | None = None
    vm_guest_user: str | None = None
    dmz_subnet: str | None = None
    app_subnet: str | None = None
    db_subnet: str | None = None
    lb_ip: str | None = None
    db_ip: str | None = None


@router.get("/status")
async def vmware_status(_user: User = Depends(get_current_user)):
    status = await vmware_driver.get_readiness_status()
    status["network"] = {
        "dmz_subnet": settings.dmz_subnet,
        "app_subnet": settings.app_subnet,
        "db_subnet": settings.db_subnet,
        "lb_ip": settings.lb_ip,
        "db_ip": settings.db_ip,
        "app_port": settings.app_port,
        "db_port": settings.db_port,
    }
    return status


@router.get("/discover")
async def discover_vmware_vms(_user: User = Depends(get_current_user)):
    """Scan host directories for real VMware .vmx machines, snapshots, and attached ISOs."""
    discovered = await vmware_driver.discover_local_vmx_files()
    isos = vmware_driver.discover_local_isos()
    return {"count": len(discovered), "vmx_files": discovered, "isos": isos}


@router.get("/isos")
def list_available_isos(_user: User = Depends(get_current_user)):
    return {"isos": vmware_driver.discover_local_isos()}


@router.post("/attach-iso")
def attach_iso(
    payload: AttachISORequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    ok, msg = vmware_driver.attach_iso_to_vmx(payload.vmx_path, payload.iso_path)
    db.add(
        InfrastructureAction(
            action_type="vmware_attach_iso",
            actor=user.username,
            target_resource=Path(payload.vmx_path).stem,
            command=f"attach_iso({payload.iso_path})",
            result=msg,
            status="success" if ok else "failed",
            duration_ms=4.0,
        )
    )
    db.commit()
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "attached", "detail": msg}


@router.post("/create-clone")
async def create_and_start_clone(
    payload: CreateCloneRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    """Create a real CoW linked clone from Golden Base and register it into the live pool."""
    if db.query(VirtualMachine).filter(VirtualMachine.vm_id == payload.vm_id).first():
        raise HTTPException(status_code=409, detail=f"{payload.vm_id} already exists")

    clone_res = await vmware_driver.create_linked_clone(payload.vm_id)
    if not clone_res.success:
        raise HTTPException(status_code=500, detail=clone_res.output)

    start_res = await vmware_driver.start_vm(payload.vm_id, clone_res.vmx_path, gui=payload.start_gui)
    ip_addr = start_res.guest_ip or f"{settings.app_ip_prefix}{settings.app_ip_start_octet + 10}"
    vm = VirtualMachine(
        vm_id=payload.vm_id,
        name=f"Linked Clone ({payload.vm_id})",
        ip_address=ip_addr,
        port=settings.app_port,
        listen_port=start_res.listen_port,
        pid=start_res.pid,
        network_tier="Application",
        subnet=settings.app_subnet,
        role="app_server",
        state="running" if start_res.success else "stopped",
        haproxy_state="ready",
        haproxy_weight=100,
        vcpu=2,
        ram_mb=settings.clone_ram_mb,
        disk_gb=20.0,
        disk_used_gb=clone_res.disk_used_gb or 0.05,
        clone_type="linked_cow",
        parent_vm="VM-APP-GOLDEN",
        vmx_path=clone_res.vmx_path,
        is_protected=False,
        is_healthy=start_res.success,
    )
    db.add(vm)
    await haproxy_driver.register_server(
        payload.vm_id, ip_addr, settings.app_port, 100, listen_port=start_res.listen_port
    )
    db.add(
        InfrastructureAction(
            action_type="vmware_manual_clone",
            actor=user.username,
            target_resource=payload.vm_id,
            command=clone_res.command,
            result=clone_res.output,
            status="success",
            duration_ms=clone_res.duration_ms + start_res.duration_ms,
        )
    )
    db.commit()
    return {"vm_id": vm.vm_id, "ip_address": vm.ip_address, "vmx_path": vm.vmx_path, "disk_used_gb": vm.disk_used_gb}


@router.post("/create-from-iso")
async def create_vm_from_iso_endpoint(
    payload: CreateFromISORequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    """Create a brand-new VMware VM (.vmx + .vmdk) mounted with a bootable .iso and register it."""
    if db.query(VirtualMachine).filter(VirtualMachine.vm_id == payload.vm_id).first():
        raise HTTPException(status_code=409, detail=f"{payload.vm_id} already exists")

    res = await vmware_driver.create_vm_from_iso(
        payload.vm_id, payload.iso_path, ram_mb=payload.ram_mb, disk_gb=payload.disk_gb
    )
    if not res.success:
        raise HTTPException(status_code=400, detail=res.output)

    vm_state = "stopped"
    ip_addr = f"{settings.app_ip_prefix}{settings.app_ip_start_octet + 20}"
    if payload.start_vm and vmware_driver.vmrun_available():
        st_res = await vmware_driver.start_vm(payload.vm_id, res.vmx_path, gui=payload.start_gui)
        if st_res.success:
            vm_state = "running"
        if st_res.guest_ip:
            ip_addr = st_res.guest_ip

    vm = VirtualMachine(
        vm_id=payload.vm_id,
        name=f"ISO VM ({Path(payload.iso_path).name})",
        ip_address=ip_addr,
        port=settings.app_port,
        network_tier="Application",
        subnet=settings.app_subnet,
        role="app_server",
        state=vm_state,
        haproxy_state="maint",
        haproxy_weight=100,
        vcpu=2,
        ram_mb=payload.ram_mb,
        disk_gb=float(payload.disk_gb),
        disk_used_gb=res.disk_used_gb or 0.0,
        clone_type="full",
        vmx_path=res.vmx_path,
        is_protected=False,
        is_healthy=True,
    )
    db.add(vm)
    db.add(
        InfrastructureAction(
            action_type="vmware_create_from_iso",
            actor=user.username,
            target_resource=payload.vm_id,
            command=res.command,
            result=res.output,
            status="success",
            duration_ms=res.duration_ms,
        )
    )
    db.commit()
    return {
        "vm_id": vm.vm_id,
        "state": vm.state,
        "vmx_path": vm.vmx_path,
        "iso_path": payload.iso_path,
        "detail": res.output,
    }


@router.post("/bind")
def bind_vmx_to_vm(
    payload: BindVMXRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    """Bind a real .vmx file on disk to a V-CloudHeal VM role (e.g., VM-APP-GOLDEN, VM-APP-01)."""
    p = Path(payload.vmx_path)
    if not p.exists():
        raise HTTPException(status_code=404, detail=f".vmx file not found: {payload.vmx_path}")

    vm = db.query(VirtualMachine).filter(VirtualMachine.vm_id == payload.vm_id).first()
    if not vm:
        raise HTTPException(status_code=404, detail=f"VM '{payload.vm_id}' not found")

    vm.vmx_path = str(p.resolve())
    disk_gb = vmware_driver._measure_vm_disk_gb(vm.vmx_path)
    if disk_gb > 0:
        vm.disk_used_gb = disk_gb

    env_updates: dict[str, str] = {}
    if payload.vm_id == "VM-APP-GOLDEN":
        settings.golden_vmx_path = vm.vmx_path
        settings.vmware_base_dir = str(p.parent.parent)
        env_updates["GOLDEN_VMX_PATH"] = vm.vmx_path
        env_updates["VMWARE_BASE_DIR"] = settings.vmware_base_dir
        if payload.snapshot_name:
            settings.golden_snapshot_name = payload.snapshot_name
            env_updates["GOLDEN_SNAPSHOT_NAME"] = payload.snapshot_name
        persist_env_settings(env_updates)

    db.add(
        InfrastructureAction(
            action_type="vmware_vmx_bound",
            actor=user.username,
            target_resource=payload.vm_id,
            command=f"bind_vmx({payload.vm_id} -> {vm.vmx_path})",
            result=f"Bound real .vmx ({disk_gb} GB VMDK)",
            status="success",
            duration_ms=4.0,
        )
    )
    db.commit()
    return {"vm_id": vm.vm_id, "vmx_path": vm.vmx_path, "disk_used_gb": vm.disk_used_gb}


@router.post("/snapshot")
async def create_vm_snapshot(
    payload: SnapshotCreateRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    """Take a real VMware snapshot (e.g. golden-base-v1) via vmrun."""
    res = await vmware_driver.create_snapshot(payload.vmx_path, payload.snapshot_name)
    db.add(
        InfrastructureAction(
            action_type="vmware_snapshot",
            actor=user.username,
            target_resource=Path(payload.vmx_path).stem,
            command=res.command,
            result=res.output,
            status="success" if res.success else "failed",
            duration_ms=res.duration_ms,
        )
    )
    db.commit()
    if not res.success:
        raise HTTPException(status_code=500, detail=res.output)
    return {"status": "created", "snapshot_name": payload.snapshot_name, "output": res.output}


@router.post("/deploy-agent")
async def deploy_agent_to_vmware_guest(
    payload: DeployAgentRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    """Push V-CloudHeal workload FastAPI server into a running Ubuntu VMware guest and start it on port 8000."""
    vm = db.query(VirtualMachine).filter(VirtualMachine.vm_id == payload.vm_id).first()
    if not vm or not vm.vmx_path:
        raise HTTPException(status_code=404, detail="VM or bound .vmx path not found")

    guest_user = payload.guest_user or settings.vm_guest_user
    res = await vmware_driver.deploy_agent_to_guest(
        vm.vmx_path, vm.vm_id, guest_user, payload.guest_password, app_port=vm.port or settings.app_port
    )
    if res.guest_ip:
        vm.ip_address = res.guest_ip
        await haproxy_driver.register_server(vm.vm_id, vm.ip_address, vm.port, vm.haproxy_weight or 100)
    db.add(
        InfrastructureAction(
            action_type="vmware_deploy_agent",
            actor=user.username,
            target_resource=vm.vm_id,
            command=res.command,
            result=res.output,
            status="success" if res.success else "failed",
            duration_ms=res.duration_ms,
        )
    )
    db.commit()
    if not res.success:
        raise HTTPException(status_code=500, detail=res.output)
    return {"vm_id": vm.vm_id, "guest_ip": vm.ip_address, "detail": res.output}


@router.post("/sync")
async def sync_vmware_live_state(db: Session = Depends(get_db), user: User = Depends(require_operator)):
    """Query vmrun list + getGuestIPAddress and synchronize DB & live Load Balancer backends."""
    running = {p.lower() for p in await vmware_driver.list_running_vmx()}
    vms = db.query(VirtualMachine).filter(VirtualMachine.role.in_(["app_server", "cloud_burst"])).all()
    synced = []
    for vm in vms:
        if not vm.vmx_path:
            continue
        is_up = vm.vmx_path.lower() in running
        vm.state = "running" if is_up else "stopped"
        if is_up:
            ip = await vmware_driver.get_guest_ip(vm.vmx_path, wait=False)
            if ip:
                vm.ip_address = ip
            await haproxy_driver.register_server(vm.vm_id, vm.ip_address, vm.port, vm.haproxy_weight or 100)
        synced.append({"vm_id": vm.vm_id, "state": vm.state, "ip_address": vm.ip_address})
    db.add(
        InfrastructureAction(
            action_type="vmware_sync",
            actor=user.username,
            target_resource="vmware_cluster",
            command="vmrun list + getGuestIPAddress",
            result=f"Synced {len(synced)} VMware VMs",
            status="success",
            duration_ms=10.0,
        )
    )
    db.commit()
    return {"synced": synced}


@router.post("/mode")
async def set_runtime_mode(
    payload: ModeChangeRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    if payload.mode == "vmware" and not vmware_driver.vmrun_available():
        raise HTTPException(status_code=400, detail="VMware vmrun.exe was not found on this host")
    settings.mode = payload.mode
    persist_env_settings({"VCLOUDHEAL_MODE": payload.mode})
    if payload.mode == "vmware":
        from ..main import _attach_vmware_backends
        await _attach_vmware_backends()
    elif payload.mode == "local":
        from ..main import _boot_local_workers
        await _boot_local_workers()
    db.add(
        InfrastructureAction(
            action_type="runtime_mode_changed",
            actor=user.username,
            target_resource="orchestrator",
            command=f"VCLOUDHEAL_MODE={payload.mode}",
            result=f"Switched execution driver to {payload.mode}",
            status="success",
            duration_ms=2.0,
        )
    )
    db.commit()
    return {"mode": settings.mode}


@router.post("/config")
def update_cluster_config(
    payload: ClusterConfigUpdateRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    updates: dict[str, str] = {}
    if payload.vmware_base_dir is not None:
        settings.vmware_base_dir = payload.vmware_base_dir
        updates["VMWARE_BASE_DIR"] = payload.vmware_base_dir
    if payload.golden_vmx_path is not None:
        settings.golden_vmx_path = payload.golden_vmx_path
        updates["GOLDEN_VMX_PATH"] = payload.golden_vmx_path
    if payload.golden_snapshot_name is not None:
        settings.golden_snapshot_name = payload.golden_snapshot_name
        updates["GOLDEN_SNAPSHOT_NAME"] = payload.golden_snapshot_name
    if payload.vm_guest_user is not None:
        settings.vm_guest_user = payload.vm_guest_user
        updates["VM_GUEST_USER"] = payload.vm_guest_user
    if payload.dmz_subnet is not None:
        settings.dmz_subnet = payload.dmz_subnet
        updates["DMZ_SUBNET"] = payload.dmz_subnet
    if payload.app_subnet is not None:
        settings.app_subnet = payload.app_subnet
        updates["APP_SUBNET"] = payload.app_subnet
    if payload.db_subnet is not None:
        settings.db_subnet = payload.db_subnet
        updates["DB_SUBNET"] = payload.db_subnet
    if payload.lb_ip is not None:
        settings.lb_ip = payload.lb_ip
        updates["LB_IP"] = payload.lb_ip
    if payload.db_ip is not None:
        settings.db_ip = payload.db_ip
        updates["DB_IP"] = payload.db_ip

    if updates:
        persist_env_settings(updates)
        db.add(
            InfrastructureAction(
                action_type="cluster_config_updated",
                actor=user.username,
                target_resource="settings",
                command=f"update_env({', '.join(updates.keys())})",
                result="Persisted configuration to .env",
                status="success",
                duration_ms=3.0,
            )
        )
        db.commit()
    return {"updated": list(updates.keys())}
