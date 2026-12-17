"""Audit logging and historical system metrics endpoints (/api/audit)."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..database import get_db
from ..models import InfrastructureAction, SystemMetric, User
from ..schemas import InfrastructureActionOut

router = APIRouter(prefix="/api/audit", tags=["Audit & Telemetry"])


@router.get("/actions", response_model=list[InfrastructureActionOut])
def list_actions(limit: int = 80, db: Session = Depends(get_db), _user: User = Depends(get_current_user)):
    return db.query(InfrastructureAction).order_by(InfrastructureAction.created_at.desc()).limit(limit).all()


@router.get("/metrics/{vm_id}")
def get_vm_metrics(vm_id: str, limit: int = 30, db: Session = Depends(get_db), _user: User = Depends(get_current_user)):
    rows = (
        db.query(SystemMetric)
        .filter(SystemMetric.vm_id == vm_id)
        .order_by(SystemMetric.recorded_at.desc())
        .limit(limit)
        .all()
    )
    return [
        {
            "vm_id": r.vm_id,
            "cpu_percent": r.cpu_percent,
            "memory_percent": r.memory_percent,
            "disk_percent": r.disk_percent,
            "latency_ms": r.latency_ms,
            "is_healthy": r.is_healthy,
            "recorded_at": r.recorded_at.isoformat(),
        }
        for r in reversed(rows)
    ]
