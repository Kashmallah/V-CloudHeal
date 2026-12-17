"""Optional Hybrid Cloud Bursting (AWS EC2 via Boto3) endpoints (/api/hybrid-cloud)."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..auth import get_current_user, require_operator
from ..config import settings
from ..database import get_db
from ..models import CloudInstance, InfrastructureAction, ScalingEvent, User, VirtualMachine
from ..services.aws_burst_driver import aws_burst_driver
from ..services.haproxy_driver import haproxy_driver
from ..services.health_verifier import health_verifier

router = APIRouter(prefix="/api/hybrid-cloud", tags=["Hybrid Cloud (AWS EC2)"])


@router.get("/instances")
def list_cloud_instances(db: Session = Depends(get_db), _user: User = Depends(get_current_user)):
    rows = db.query(CloudInstance).order_by(CloudInstance.launched_at.desc()).all()
    return {
        "enabled": settings.hybrid_cloud_burst_enabled,
        "aws_simulation_mode": settings.aws_simulation_mode,
        "region": settings.aws_region,
        "instance_type": settings.aws_instance_type,
        "max_burst_instances": settings.aws_max_burst_instances,
        "instances": rows,
    }


@router.post("/burst")
async def manual_aws_burst(db: Session = Depends(get_db), user: User = Depends(require_operator)):
    if not settings.hybrid_cloud_burst_enabled:
        raise HTTPException(status_code=400, detail="Hybrid cloud bursting is disabled in configuration")
    active_count = db.query(CloudInstance).filter(CloudInstance.state == "running").count()
    if active_count >= settings.aws_max_burst_instances:
        raise HTTPException(
            status_code=400,
            detail=f"Cost guardrail: AWS max burst ceiling ({settings.aws_max_burst_instances}) already reached",
        )

    alias = f"AWS-BURST-{active_count + 1:02d}"
    # Prevent duplicate alias if old one exists
    while db.query(VirtualMachine).filter(VirtualMachine.vm_id == alias).first():
        active_count += 1
        alias = f"AWS-BURST-{active_count + 1:02d}"

    res = await aws_burst_driver.launch_burst_instance(alias, slot_index=active_count + 1)
    if not res.success:
        raise HTTPException(status_code=502, detail=res.message)

    target_ip = res.public_ip or res.private_ip or "54.210.101.41"
    hc = await health_verifier.check_instance_health(target_ip, 8000, simulated_healthy=True)
    hp = await haproxy_driver.register_server(alias, target_ip, 8000, 80)

    cloud_rec = CloudInstance(
        instance_id=res.instance_id,
        vm_alias=alias,
        region=settings.aws_region,
        instance_type=settings.aws_instance_type,
        ami_id=settings.aws_ami_id,
        public_ip=res.public_ip,
        private_ip=res.private_ip,
        state="running",
        haproxy_bound=hp.success and hc.healthy,
        mode=res.mode,
    )
    db.add(cloud_rec)

    before = db.query(VirtualMachine).filter(VirtualMachine.role.in_(["app_server", "cloud_burst"]), VirtualMachine.state == "running").count()
    vm_rec = VirtualMachine(
        vm_id=alias,
        name=f"AWS EC2 Hybrid Burst ({res.instance_id})",
        ip_address=target_ip,
        port=8000,
        network_tier="Hybrid",
        subnet=f"AWS VPC ({settings.aws_region})",
        role="cloud_burst",
        state="running",
        haproxy_state="ready",
        haproxy_weight=80,
        vcpu=1,
        ram_mb=1024,
        disk_gb=8.0,
        disk_used_gb=2.1,
        clone_type="cloud_ami",
        parent_vm=settings.aws_ami_id,
        is_protected=False,
        is_healthy=hc.healthy,
        cpu_percent=30.0,
        memory_percent=35.0,
        disk_percent=26.0,
        latency_ms=34.0,
        active_connections=6,
        last_health_check_at=datetime.now(timezone.utc),
    )
    db.add(vm_rec)
    db.add(
        ScalingEvent(
            action="cloud_burst",
            target_vm_id=alias,
            trigger_cpu_avg=0.0,
            threshold_cpu=settings.scale_up_cpu_threshold,
            instances_before=before,
            instances_after=before + 1,
            provisioning_time_ms=res.duration_ms,
            status="success",
            reason=f"Manual hybrid cloud burst triggered by {user.username}",
        )
    )
    db.add(
        InfrastructureAction(
            action_type="aws_ec2_burst_launch",
            actor=user.username,
            target_resource=alias,
            command=res.command,
            result=res.message,
            status="success",
            duration_ms=res.duration_ms,
        )
    )
    db.commit()
    db.refresh(cloud_rec)
    return cloud_rec


@router.post("/terminate/{instance_id}")
async def terminate_cloud_instance(
    instance_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    cloud_rec = db.query(CloudInstance).filter(CloudInstance.instance_id == instance_id).first()
    if not cloud_rec or cloud_rec.state == "terminated":
        raise HTTPException(status_code=404, detail="Active AWS EC2 instance not found")

    await haproxy_driver.set_server_state(cloud_rec.vm_alias, "drain")
    await haproxy_driver.set_server_state(cloud_rec.vm_alias, "maint")
    ok, cmd, msg, ms = await aws_burst_driver.terminate_burst_instance(instance_id, mode=cloud_rec.mode)

    cloud_rec.state = "terminated"
    cloud_rec.haproxy_bound = False
    cloud_rec.terminated_at = datetime.now(timezone.utc)

    vm_rec = db.query(VirtualMachine).filter(VirtualMachine.vm_id == cloud_rec.vm_alias).first()
    before = db.query(VirtualMachine).filter(VirtualMachine.role.in_(["app_server", "cloud_burst"]), VirtualMachine.state == "running").count()
    if vm_rec:
        db.delete(vm_rec)

    db.add(
        ScalingEvent(
            action="cloud_terminate",
            target_vm_id=cloud_rec.vm_alias,
            trigger_cpu_avg=0.0,
            threshold_cpu=settings.scale_down_cpu_threshold,
            instances_before=before,
            instances_after=max(0, before - 1),
            provisioning_time_ms=ms,
            status="success" if ok else "failed",
            reason=f"Terminated AWS EC2 {instance_id} by {user.username}",
        )
    )
    db.add(
        InfrastructureAction(
            action_type="aws_ec2_terminate",
            actor=user.username,
            target_resource=cloud_rec.vm_alias,
            command=cmd,
            result=msg,
            status="success" if ok else "failed",
            duration_ms=ms,
        )
    )
    db.commit()
    return {"instance_id": instance_id, "state": "terminated", "message": msg}
