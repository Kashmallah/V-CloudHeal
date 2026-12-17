"""Dashboard overview, performance targets (Section 15.2), CoW disk metrics, and dynamic network topology."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..config import settings
from ..database import engine, get_db
from ..models import (
    Alert,
    CloudInstance,
    InfrastructureAction,
    RecoveryEvent,
    ScalingEvent,
    SystemMetric,
    User,
    VirtualMachine,
)
from ..services.auto_scaler import auto_scaling_engine
from ..services.telemetry_engine import telemetry_engine
from ..services.vmware_driver import vmware_driver

router = APIRouter(prefix="/api/dashboard", tags=["Dashboard"])


@router.get("/overview")
async def get_overview(db: Session = Depends(get_db), _user: User = Depends(get_current_user)):
    vms = db.query(VirtualMachine).all()
    active_apps = [v for v in vms if v.role in {"app_server", "cloud_burst"} and v.state == "running"]
    healthy_apps = [v for v in active_apps if v.is_healthy]

    c_avg, _, cpu_window = auto_scaling_engine.compute_cluster_cpu_moving_avg(db)

    recoveries = db.query(RecoveryEvent).all()
    completed_recoveries = [r for r in recoveries if r.status == "recovered"]
    avg_mttd = (
        round(sum(r.mttd_seconds for r in completed_recoveries) / len(completed_recoveries), 2)
        if completed_recoveries
        else None
    )
    avg_mttr = (
        round(sum(r.mttr_seconds for r in completed_recoveries) / len(completed_recoveries), 2)
        if completed_recoveries
        else None
    )

    scale_ups = db.query(ScalingEvent).filter(ScalingEvent.action == "scale_up", ScalingEvent.status == "success").all()
    avg_clone_ms = (
        round(sum(s.provisioning_time_ms for s in scale_ups) / len(scale_ups), 1)
        if scale_ups
        else None
    )

    # CoW disk savings calculation from actual VM records
    cow_vms = [v for v in vms if v.clone_type == "linked_cow"]
    full_clone_projected_gb = round(sum(v.disk_gb for v in cow_vms), 2)
    cow_actual_gb = round(sum(v.disk_used_gb for v in cow_vms), 4)
    disk_saved_gb = round(max(0.0, full_clone_projected_gb - cow_actual_gb), 2)

    firing_alerts = db.query(Alert).filter(Alert.status == "firing").count()
    total_actions = db.query(InfrastructureAction).count()
    failed_actions = db.query(InfrastructureAction).filter(InfrastructureAction.status == "failed").count()
    active_cloud = db.query(CloudInstance).filter(CloudInstance.state == "running").count()

    recent_app_ids = [v.vm_id for v in active_apps] or [v.vm_id for v in vms[:1]]
    recent_metrics = (
        db.query(SystemMetric)
        .filter(SystemMetric.vm_id.in_(recent_app_ids))
        .order_by(SystemMetric.recorded_at.desc())
        .limit(80)
        .all()
        if recent_app_ids
        else []
    )

    buckets: dict[str, list[float]] = {}
    for m in reversed(recent_metrics):
        key = m.recorded_at.strftime("%H:%M:%S")
        buckets.setdefault(key, []).append(m.cpu_percent)
    cpu_timeline = [
        {"ts": ts, "cpu": round(sum(vals) / len(vals), 2)}
        for ts, vals in list(buckets.items())[-20:]
    ]

    db_backend = "PostgreSQL" if "postgresql" in engine.dialect.name else "SQLite"

    return {
        "environment": {
            "mode": settings.mode,
            "env": settings.env,
            "db_backend": db_backend,
            "vmrun_available": vmware_driver.vmrun_available(),
            "last_stage": telemetry_engine.last_stage,
            "tick_count": telemetry_engine.tick_count,
            "auto_heal_enabled": telemetry_engine.auto_heal_enabled,
            "auto_scale_enabled": telemetry_engine.auto_scale_enabled,
            "hybrid_burst_enabled": settings.hybrid_cloud_burst_enabled,
            "aws_simulation_mode": settings.aws_simulation_mode,
        },
        "network_tiers": [
            {"key": "DMZ", "title": "Tier 1: DMZ Network", "subnet": settings.dmz_subnet},
            {"key": "Application", "title": "Tier 2: Application Network", "subnet": settings.app_subnet},
            {"key": "Database", "title": "Tier 3: Database Network", "subnet": settings.db_subnet},
            {"key": "Hybrid", "title": "Optional Hybrid Cloud", "subnet": f"AWS VPC ({settings.aws_region})"},
        ],
        "kpis": {
            "total_vms": len(vms),
            "active_app_instances": len(active_apps),
            "healthy_app_instances": len(healthy_apps),
            "min_instances": settings.min_app_instances,
            "max_local_instances": settings.max_local_app_instances,
            "cluster_cpu_avg": c_avg,
            "cooldown_remaining_seconds": auto_scaling_engine.cooldown_remaining(),
            "cooldown_remaining_s": auto_scaling_engine.cooldown_remaining(),
            "firing_alerts": firing_alerts,
            "total_recoveries": len(recoveries),
            "successful_recoveries": len(completed_recoveries),
            "total_scaling_events": db.query(ScalingEvent).count(),
            "active_cloud_burst_nodes": active_cloud,
            "total_actions": total_actions,
            "failed_actions": failed_actions,
        },
        "performance_benchmarks": {
            "scrape_interval_s": settings.scrape_interval_seconds,
            "mttd_seconds": avg_mttd,
            "mttr_seconds": avg_mttr,
            "avg_clone_provisioning_ms": avg_clone_ms,
            "scale_up_threshold": settings.scale_up_cpu_threshold,
            "scale_down_threshold": settings.scale_down_cpu_threshold,
            "cooldown_seconds": settings.cooldown_seconds,
            "cow_storage": {
                "linked_clones_count": len(cow_vms),
                "full_clone_projected_gb": full_clone_projected_gb,
                "cow_actual_gb": cow_actual_gb,
                "storage_saved_gb": disk_saved_gb,
                "savings_percent": round((disk_saved_gb / full_clone_projected_gb) * 100, 1)
                if full_clone_projected_gb > 0
                else 0.0,
            },
        },
        "cpu_window": cpu_window,
        "cpu_timeline": cpu_timeline,
        "firewall_matrix": [
            {"source": "Users (Public)", "destination": f"HAProxy (DMZ {settings.lb_ip})", "port": "80/443", "policy": "ALLOW", "purpose": "Application Access"},
            {"source": "HAProxy (DMZ)", "destination": f"App VMs ({settings.app_subnet})", "port": str(settings.app_port), "policy": "ALLOW", "purpose": "Load-Balanced HTTP"},
            {"source": f"App VMs ({settings.app_subnet})", "destination": f"PostgreSQL ({settings.db_ip})", "port": str(settings.db_port), "policy": "ALLOW", "purpose": "Database Queries"},
            {"source": f"DMZ ({settings.dmz_subnet})", "destination": f"PostgreSQL ({settings.db_ip})", "port": str(settings.db_port), "policy": "DENY", "purpose": "Micro-Segmentation Isolation"},
            {"source": "Monitoring (Prometheus)", "destination": "Node Exporter", "port": "9100", "policy": "ALLOW", "purpose": "2s Metrics Scrape"},
            {"source": "Alertmanager", "destination": "FastAPI Orchestrator", "port": str(settings.port), "policy": "ALLOW", "purpose": "Webhook Delivery"},
            {"source": "Authorized Mgmt Host", "destination": "HAProxy Runtime API", "port": f"Socket/{settings.haproxy_socket_port}", "policy": "RESTRICTED", "purpose": "Dynamic Backend Control"},
        ],
    }
