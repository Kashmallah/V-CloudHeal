"""Virtual machine inventory, lifecycle operations, and Chaos/Load testing endpoints."""

from __future__ import annotations

from datetime import datetime, timezone
import socket

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..auth import get_current_user, require_operator
from ..config import local_route_ip, settings
from ..database import get_db
from ..models import InfrastructureAction, SystemMetric, User, VirtualMachine
from ..schemas import VMFaultInjectRequest, VMLoadInjectRequest, VMOut
from ..services.haproxy_driver import haproxy_driver
from ..services.local_runtime import local_runtime
from ..services.vmware_driver import vmware_driver

router = APIRouter(prefix="/api/vms", tags=["Virtual Machines"])


class VMCreateRequest(BaseModel):
    vm_id: str = Field(..., min_length=2, max_length=64)
    name: str = Field(..., min_length=2, max_length=100)
    ip_address: str = Field(..., min_length=7, max_length=45)
    port: int = Field(default=8000, ge=1, le=65535)
    network_tier: str = Field(default="Application", pattern="^(DMZ|Application|Database|Hybrid)$")
    role: str = Field(default="app_server", pattern="^(load_balancer|app_server|database|golden_base|cloud_burst)$")
    vcpu: int = Field(default=2, ge=1, le=64)
    ram_mb: int = Field(default=2048, ge=256, le=131072)
    disk_gb: float = Field(default=20.0, ge=1.0, le=2000.0)
    clone_type: str = Field(default="full", pattern="^(full|linked_cow|cloud_ami)$")
    vmx_path: str | None = None
    is_protected: bool = False


@router.get("", response_model=list[VMOut])
def list_vms(db: Session = Depends(get_db), _user: User = Depends(get_current_user)):
    vms = db.query(VirtualMachine).order_by(VirtualMachine.id.asc()).all()
    out = [VMOut.model_validate(v) for v in vms]
    if settings.mode == "local":
        for item in out:
            if item.role in {"app_server", "cloud_burst"}:
                item.listen_host = local_runtime.node_host(item.vm_id)
    return out


@router.post("", response_model=VMOut, status_code=201)
async def register_vm(payload: VMCreateRequest, db: Session = Depends(get_db), user: User = Depends(require_operator)):
    """Dynamically register a new VM or VMware .vmx instance into the inventory."""
    if db.query(VirtualMachine).filter(VirtualMachine.vm_id == payload.vm_id).first():
        raise HTTPException(status_code=409, detail=f"VM '{payload.vm_id}' already exists")

    subnet_map = {
        "DMZ": settings.dmz_subnet,
        "Application": settings.app_subnet,
        "Database": settings.db_subnet,
        "Hybrid": f"AWS VPC ({settings.aws_region})",
    }
    listen_port = local_runtime.allocate_port(payload.vm_id) if (settings.mode == "local" and payload.role == "app_server") else None
    vm = VirtualMachine(
        vm_id=payload.vm_id,
        name=payload.name,
        ip_address=payload.ip_address,
        port=payload.port,
        listen_port=listen_port,
        network_tier=payload.network_tier,
        subnet=subnet_map[payload.network_tier],
        role=payload.role,
        state="stopped" if payload.role == "golden_base" else "running",
        haproxy_state="ready" if payload.role in {"app_server", "cloud_burst"} else "n/a",
        haproxy_weight=100 if payload.role in {"app_server", "cloud_burst"} else 0,
        vcpu=payload.vcpu,
        ram_mb=payload.ram_mb,
        disk_gb=payload.disk_gb,
        disk_used_gb=vmware_driver._measure_vm_disk_gb(payload.vmx_path) if payload.vmx_path else 0.0,
        clone_type=payload.clone_type,
        vmx_path=payload.vmx_path,
        is_protected=payload.is_protected,
        is_healthy=True,
    )
    if settings.mode == "local" and payload.role == "app_server":
        local_runtime.clone_workspace(payload.vm_id)
        ok, pid, actual_port, _msg, _ms = await local_runtime.spawn_worker(payload.vm_id, port=listen_port)
        vm.listen_port = actual_port
        vm.pid = pid if ok else None
        vm.is_healthy = ok
        await haproxy_driver.register_server(payload.vm_id, payload.ip_address, payload.port, 100, listen_port=actual_port)

    db.add(vm)
    db.add(
        InfrastructureAction(
            action_type="vm_registered",
            actor=user.username,
            target_resource=payload.vm_id,
            command=f"register_vm({payload.vm_id}, tier={payload.network_tier}, ip={payload.ip_address})",
            result=f"Registered {payload.vm_id}",
            status="success",
            duration_ms=5.0,
        )
    )
    db.commit()
    db.refresh(vm)
    return vm


@router.delete("/{vm_id}")
async def delete_vm_record(vm_id: str, db: Session = Depends(get_db), user: User = Depends(require_operator)):
    vm = db.query(VirtualMachine).filter(VirtualMachine.vm_id == vm_id).first()
    if not vm:
        raise HTTPException(status_code=404, detail="VM not found")
    if vm.is_protected:
        raise HTTPException(status_code=400, detail=f"{vm_id} is protected infrastructure")
    if vm.role in {"app_server", "cloud_burst"}:
        remaining = (
            db.query(VirtualMachine)
            .filter(VirtualMachine.role.in_(["app_server", "cloud_burst"]), VirtualMachine.state == "running", VirtualMachine.vm_id != vm_id)
            .count()
        )
        if remaining < settings.min_app_instances:
            raise HTTPException(status_code=400, detail=f"Cannot delete {vm_id}: must preserve minimum {settings.min_app_instances} app instances")
        await haproxy_driver.remove_server(vm_id)
        await vmware_driver.delete_vm(vm_id, vm.vmx_path)
    db.delete(vm)
    db.add(
        InfrastructureAction(
            action_type="vm_deleted",
            actor=user.username,
            target_resource=vm_id,
            command=f"DELETE /api/vms/{vm_id}",
            result=f"Removed {vm_id} from inventory",
            status="success",
            duration_ms=4.0,
        )
    )
    db.commit()
    return {"deleted": vm_id}


@router.post("/{vm_id}/start", response_model=VMOut)
async def start_vm(
    vm_id: str,
    gui: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    vm = db.query(VirtualMachine).filter(VirtualMachine.vm_id == vm_id).first()
    if not vm:
        raise HTTPException(status_code=404, detail="VM not found")
    if vm.role == "golden_base":
        raise HTTPException(status_code=400, detail="Golden base image is read-only and must stay powered off for safe CoW cloning")

    res = await vmware_driver.start_vm(vm_id, vm.vmx_path, listen_port=vm.listen_port, gui=gui)
    vm.state = "running"
    vm.is_healthy = True
    vm.fault_injected = None
    if res.pid:
        vm.pid = res.pid
    if res.listen_port:
        vm.listen_port = res.listen_port
    if res.guest_ip:
        vm.ip_address = res.guest_ip
    if vm.role in {"app_server", "cloud_burst"}:
        await haproxy_driver.register_server(vm_id, vm.ip_address, vm.port, vm.haproxy_weight or 100, listen_port=vm.listen_port)
        await haproxy_driver.set_server_state(vm_id, "ready")
        vm.haproxy_state = "ready"
    db.add(
        InfrastructureAction(
            action_type="vm_manual_start",
            actor=user.username,
            target_resource=vm_id,
            command=res.command,
            result=res.output,
            status="success" if res.success else "failed",
            duration_ms=res.duration_ms,
        )
    )
    db.commit()
    db.refresh(vm)
    return vm


@router.post("/{vm_id}/open-gui")
async def open_vm_gui(vm_id: str, db: Session = Depends(get_db), user: User = Depends(require_operator)):
    """Open or attach the visible VMware Workstation Pro GUI window for live demonstration."""
    vm = db.query(VirtualMachine).filter(VirtualMachine.vm_id == vm_id).first()
    if not vm or not vm.vmx_path:
        raise HTTPException(status_code=404, detail="VMware .vmx path not configured for this VM")
    if not vmware_driver.vmrun_available():
        raise HTTPException(status_code=400, detail="vmrun.exe is not installed on this host")
    res = await vmware_driver.open_gui(vm_id, vm.vmx_path)
    db.add(
        InfrastructureAction(
            action_type="vmware_open_gui",
            actor=user.username,
            target_resource=vm_id,
            command=res.command,
            result=res.output,
            status="success" if res.success else "failed",
            duration_ms=res.duration_ms,
        )
    )
    db.commit()
    if not res.success:
        raise HTTPException(status_code=400, detail=res.output)
    return {"vm_id": vm_id, "success": res.success, "output": res.output}


@router.get("/{vm_id}/inspect")
async def inspect_vm_live(vm_id: str, db: Session = Depends(get_db), _user: User = Depends(get_current_user)):
    """Return live purpose, VMX/ISO metadata, and live HTTP /health + /api/workload output for faculty demo."""
    vm = db.query(VirtualMachine).filter(VirtualMachine.vm_id == vm_id).first()
    if not vm:
        raise HTTPException(status_code=404, detail="VM not found")

    purpose_map = {
        "load_balancer": "DMZ Edge Load Balancer: Receives user traffic on VIP :8000 and distributes requests across healthy Application VMs using weighted round-robin.",
        "app_server": "Application Tier Worker: Runs Ubuntu + FastAPI workload node (:8000), serves HTTP requests, exposes /health & Prometheus /metrics.",
        "database": "Database Tier Engine: Stores persistent VM inventory, alerts, scaling events, self-healing audit trail, and historical metrics.",
        "golden_base": "Protected Golden Base Image: Read-only Ubuntu master snapshot (golden-base-v1) used to provision <10s Copy-on-Write linked clones.",
        "cloud_burst": "Hybrid Cloud Burst Node: AWS EC2 capacity extension bound dynamically to HAProxy pool when local capacity ceiling is reached.",
    }

    vmx_meta = vmware_driver.read_vmx_metadata(vm.vmx_path) if vm.vmx_path else {}
    live_health = None
    live_workload = None
    if vm.role in {"app_server", "cloud_burst"} and vm.state == "running":
        host = local_route_ip(vm.ip_address) if settings.mode == "local" else vm.ip_address
        port = vm.listen_port or vm.port
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                rh = await client.get(f"http://{host}:{port}/health")
                live_health = rh.json() if rh.status_code == 200 else {"status_code": rh.status_code, "detail": rh.text}
                rw = await client.get(f"http://{host}:{port}/api/workload")
                live_workload = rw.json() if rw.status_code == 200 else {"status_code": rw.status_code}
        except Exception as exc:
            live_health = {"error": str(exc)}

    return {
        "vm_id": vm.vm_id,
        "name": vm.name,
        "role": vm.role,
        "purpose": purpose_map.get(vm.role, "Managed Infrastructure Node"),
        "state": vm.state,
        "ip_address": vm.ip_address,
        "port": vm.port,
        "vmx_path": vm.vmx_path,
        "vmx_metadata": vmx_meta,
        "live_health": live_health,
        "live_workload": live_workload,
    }


@router.post("/{vm_id}/stop", response_model=VMOut)
async def stop_vm(vm_id: str, db: Session = Depends(get_db), user: User = Depends(require_operator)):
    vm = db.query(VirtualMachine).filter(VirtualMachine.vm_id == vm_id).first()
    if not vm:
        raise HTTPException(status_code=404, detail="VM not found")
    if vm.is_protected:
        raise HTTPException(status_code=400, detail=f"{vm_id} is protected infrastructure and cannot be stopped via dashboard")

    healthy_count = (
        db.query(VirtualMachine)
        .filter(VirtualMachine.role.in_(["app_server", "cloud_burst"]), VirtualMachine.state == "running", VirtualMachine.is_healthy == True)  # noqa: E712
        .count()
    )
    if vm.role == "app_server" and vm.state == "running" and healthy_count <= 1:
        raise HTTPException(status_code=400, detail="Safety guard: cannot stop the final healthy application instance")

    if vm.role in {"app_server", "cloud_burst"}:
        await haproxy_driver.set_server_state(vm_id, "maint")
        vm.haproxy_state = "maint"

    res = await vmware_driver.stop_vm(vm_id, vm.vmx_path, hard=False)
    vm.state = "stopped"
    vm.cpu_percent = 0.0
    vm.pid = None
    db.add(
        InfrastructureAction(
            action_type="vm_manual_stop",
            actor=user.username,
            target_resource=vm_id,
            command=res.command,
            result=res.output,
            status="success" if res.success else "failed",
            duration_ms=res.duration_ms,
        )
    )
    db.commit()
    db.refresh(vm)
    return vm


@router.post("/{vm_id}/inject-load", response_model=VMOut)
async def inject_cpu_load(
    vm_id: str,
    payload: VMLoadInjectRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    """Inject CPU/memory workload into a VM (pushes real load profile to live worker /api/load)."""
    vm = db.query(VirtualMachine).filter(VirtualMachine.vm_id == vm_id).first()
    if not vm:
        raise HTTPException(status_code=404, detail="VM not found")
    if vm.state != "running":
        raise HTTPException(status_code=400, detail="Cannot inject load on a non-running VM")

    vm.cpu_percent = payload.cpu_percent
    if payload.memory_percent is not None:
        vm.memory_percent = payload.memory_percent

    if settings.mode == "local" and vm.listen_port:
        try:
            async with httpx.AsyncClient(timeout=1.5) as client:
                await client.post(
                    f"http://{local_route_ip(vm.ip_address)}:{vm.listen_port}/api/load",
                    json={"cpu_percent": payload.cpu_percent, "burn_seconds": 1.5 if payload.cpu_percent > 75 else 0.0},
                )
        except Exception:
            pass
    elif settings.mode == "vmware":
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                await client.post(
                    f"http://{vm.ip_address}:{vm.port}/api/load",
                    json={"cpu_percent": payload.cpu_percent, "burn_seconds": 1.5 if payload.cpu_percent > 75 else 0.0},
                )
        except Exception:
            pass

    # Push 10 samples into system_metrics so moving average reflects sustained workload cleanly
    for _ in range(10):
        db.add(
            SystemMetric(
                vm_id=vm.vm_id,
                cpu_percent=payload.cpu_percent,
                memory_percent=vm.memory_percent,
                disk_percent=vm.disk_percent,
                request_rate=round(payload.cpu_percent * 1.4, 1),
                error_rate=0.0,
                latency_ms=round(10.0 + payload.cpu_percent * 0.25, 1),
                is_healthy=vm.is_healthy,
                recorded_at=datetime.now(timezone.utc),
            )
        )

    db.add(
        InfrastructureAction(
            action_type="chaos_load_inject",
            actor=user.username,
            target_resource=vm_id,
            command=f"stress-ng --cpu 2 --cpu-load {payload.cpu_percent}%",
            result=f"Sustained CPU workload set to {payload.cpu_percent}%",
            status="success",
            duration_ms=5.0,
        )
    )
    db.commit()
    db.refresh(vm)
    return vm


@router.post("/cluster/load")
async def inject_cluster_load(
    payload: VMLoadInjectRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    """Set sustained CPU utilization across all active application servers (real /api/load calls in local mode)."""
    apps = (
        db.query(VirtualMachine)
        .filter(VirtualMachine.role.in_(["app_server", "cloud_burst"]), VirtualMachine.state == "running")
        .all()
    )
    for vm in apps:
        vm.cpu_percent = payload.cpu_percent
        if settings.mode == "local" and vm.listen_port:
            try:
                async with httpx.AsyncClient(timeout=1.5) as client:
                    await client.post(
                        f"http://{local_route_ip(vm.ip_address)}:{vm.listen_port}/api/load",
                        json={"cpu_percent": payload.cpu_percent, "burn_seconds": 1.5 if payload.cpu_percent > 75 else 0.0},
                    )
            except Exception:
                pass
        elif settings.mode == "vmware":
            try:
                async with httpx.AsyncClient(timeout=2.0) as client:
                    await client.post(
                        f"http://{vm.ip_address}:{vm.port}/api/load",
                        json={"cpu_percent": payload.cpu_percent, "burn_seconds": 1.5 if payload.cpu_percent > 75 else 0.0},
                    )
            except Exception:
                pass
        for _ in range(10):
            db.add(
                SystemMetric(
                    vm_id=vm.vm_id,
                    cpu_percent=payload.cpu_percent,
                    memory_percent=vm.memory_percent,
                    disk_percent=vm.disk_percent,
                    request_rate=round(payload.cpu_percent * 1.5, 1),
                    error_rate=0.0,
                    latency_ms=round(10.0 + payload.cpu_percent * 0.25, 1),
                    is_healthy=vm.is_healthy,
                    recorded_at=datetime.now(timezone.utc),
                )
            )
    db.add(
        InfrastructureAction(
            action_type="cluster_load_inject",
            actor=user.username,
            target_resource="app_cluster",
            command=f"cluster_stress --cpu-load {payload.cpu_percent}%",
            result=f"Updated {len(apps)} active app instances to {payload.cpu_percent}% CPU",
            status="success",
            duration_ms=8.0,
        )
    )
    db.commit()
    return {"updated_instances": [v.vm_id for v in apps], "cpu_percent": payload.cpu_percent}


@router.post("/{vm_id}/inject-fault", response_model=VMOut)
async def inject_fault(
    vm_id: str,
    payload: VMFaultInjectRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    """Inject a real fault (service_crash -> HTTP 503 on worker, vm_down -> kill OS process) to demonstrate Self-Healing."""
    vm = db.query(VirtualMachine).filter(VirtualMachine.vm_id == vm_id).first()
    if not vm:
        raise HTTPException(status_code=404, detail="VM not found")
    if vm.role == "golden_base":
        raise HTTPException(status_code=400, detail="Golden base image is protected")

    if payload.fault_type == "none":
        vm.fault_injected = None
        vm.is_healthy = True
        vm.state = "running"
        vm.recovery_attempts = 0
        if settings.mode == "local" and vm.listen_port:
            await vmware_driver.restart_service_in_guest(vm_id, vm.vmx_path, listen_port=vm.listen_port)
            vm.pid = local_runtime.get_pid(vm_id)
    else:
        vm.fault_injected = payload.fault_type
        if payload.fault_type in {"service_crash", "vm_down"}:
            vm.is_healthy = False
            if settings.mode == "local" and vm.listen_port:
                if payload.fault_type == "service_crash":
                    try:
                        async with httpx.AsyncClient(timeout=1.5) as client:
                            await client.post(f"http://{local_route_ip(vm.ip_address)}:{vm.listen_port}/api/crash?healthy=false")
                    except Exception:
                        pass
                elif payload.fault_type == "vm_down":
                    await local_runtime.stop_worker(vm_id, hard=True)
                    vm.pid = None
            elif settings.mode == "vmware":
                if payload.fault_type == "service_crash":
                    try:
                        async with httpx.AsyncClient(timeout=2.0) as client:
                            await client.post(f"http://{vm.ip_address}:{vm.port}/api/crash?healthy=false")
                    except Exception:
                        pass
                elif payload.fault_type == "vm_down":
                    await vmware_driver.stop_vm(vm_id, vm.vmx_path, hard=True)
            if payload.fault_type == "vm_down":
                vm.state = "failed"
                vm.cpu_percent = 0.0

    db.add(
        InfrastructureAction(
            action_type="chaos_fault_inject",
            actor=user.username,
            target_resource=vm_id,
            command=f"inject-fault --type {payload.fault_type}",
            result=f"Fault '{payload.fault_type}' active on {vm_id}",
            status="success",
            duration_ms=4.0,
        )
    )
    db.commit()
    db.refresh(vm)
    return vm


@router.post("/network/test-firewall")
def test_firewall_segmentation(
    source: str,
    destination: str,
    port: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Evaluate 3-tier micro-segmentation policy and run live TCP socket reachability probe."""
    src = source.lower()
    dst = destination.lower()
    allowed_rules = {
        ("dmz", "app", settings.app_port): f"ALLOW: DMZ HAProxy ({settings.lb_ip}) -> App Tier ({settings.app_subnet}:{settings.app_port})",
        ("app", "db", settings.db_port): f"ALLOW: App Tier ({settings.app_subnet}) -> Database Tier ({settings.db_ip}:{settings.db_port})",
        ("monitoring", "app", 9100): "ALLOW: Prometheus -> Node Exporter (:9100)",
        ("monitoring", "db", 9100): "ALLOW: Prometheus -> DB Node Exporter (:9100)",
    }

    # Also test actual live TCP socket reachability when checking local workers or live VMware targets
    probe_note = ""
    if (src, dst, port) == ("dmz", "app", settings.app_port) and settings.mode == "local":
        app_vm = db.query(VirtualMachine).filter(VirtualMachine.role == "app_server", VirtualMachine.state == "running").first()
        if app_vm and app_vm.listen_port:
            host = local_route_ip(app_vm.ip_address)
            try:
                with socket.create_connection((host, app_vm.listen_port), timeout=1.0):
                    probe_note = f" [Live TCP handshake OK on {host}:{app_vm.listen_port}]"
            except OSError as exc:
                probe_note = f" [Live TCP probe failed: {exc}]"
    elif settings.mode == "vmware":
        target_ip = settings.db_ip if dst == "db" else settings.lb_ip
        if dst == "app":
            app_vm = db.query(VirtualMachine).filter(VirtualMachine.role == "app_server").first()
            if app_vm:
                target_ip = app_vm.ip_address
        try:
            with socket.create_connection((target_ip, port), timeout=1.0):
                probe_note = f" [Live TCP socket {target_ip}:{port} reachable]"
        except OSError:
            probe_note = f" [Live TCP socket {target_ip}:{port} closed/blocked]"

    key = (src, dst, port)
    if key in allowed_rules:
        verdict = "ALLOW"
        detail = allowed_rules[key] + probe_note
    else:
        verdict = "BLOCKED"
        detail = f"DENY (Micro-Segmentation): Unauthorized path {source.upper()} -> {destination.upper()}:{port} blocked.{probe_note}"

    db.add(
        InfrastructureAction(
            action_type="firewall_policy_test",
            actor=user.username,
            target_resource=f"{source}->{destination}:{port}",
            command=f"tcp_probe({src} -> {dst}:{port})",
            result=detail,
            status="success" if verdict == "ALLOW" else "blocked",
            duration_ms=6.5,
        )
    )
    db.commit()
    return {"source": source, "destination": destination, "port": port, "verdict": verdict, "detail": detail}
