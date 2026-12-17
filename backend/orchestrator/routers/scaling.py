"""Auto-Scaling status, configuration tuning, and manual trigger endpoints (/api/scaling)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from ..auth import get_current_user, require_operator
from ..config import settings
from ..database import get_db
from ..models import InfrastructureAction, ScalingEvent, User
from ..schemas import ScalingConfigUpdate, ScalingEventOut
from ..services.auto_scaler import auto_scaling_engine
from ..services.telemetry_engine import telemetry_engine

router = APIRouter(prefix="/api/scaling", tags=["Auto-Scaling"])


@router.get("/status")
def get_scaling_status(db: Session = Depends(get_db), _user: User = Depends(get_current_user)):
    c_avg, active_count, window = auto_scaling_engine.compute_cluster_cpu_moving_avg(db)
    return {
        "auto_scale_enabled": telemetry_engine.auto_scale_enabled,
        "cluster_cpu_moving_avg": c_avg,
        "active_app_instances": active_count,
        "observation_window_samples": len(window),
        "observation_window_target_n": settings.observation_sample_count,
        "cooldown_remaining_seconds": auto_scaling_engine.cooldown_remaining(),
        "config": {
            "scrape_interval_seconds": settings.scrape_interval_seconds,
            "observation_window_seconds": settings.observation_window_seconds,
            "scale_up_cpu_threshold": settings.scale_up_cpu_threshold,
            "scale_down_cpu_threshold": settings.scale_down_cpu_threshold,
            "cooldown_seconds": settings.cooldown_seconds,
            "min_app_instances": settings.min_app_instances,
            "max_local_app_instances": settings.max_local_app_instances,
            "hybrid_cloud_burst_enabled": settings.hybrid_cloud_burst_enabled,
        },
    }


@router.get("/events", response_model=list[ScalingEventOut])
def list_scaling_events(limit: int = 50, db: Session = Depends(get_db), _user: User = Depends(get_current_user)):
    return db.query(ScalingEvent).order_by(ScalingEvent.created_at.desc()).limit(limit).all()


@router.post("/evaluate")
async def trigger_scaling_evaluation(
    bypass_cooldown: bool = Query(default=False),
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    ev = await auto_scaling_engine.evaluate_and_scale(
        db, force_bypass_cooldown=bypass_cooldown, actor=user.username
    )
    if not ev:
        c_avg, count, _ = auto_scaling_engine.compute_cluster_cpu_moving_avg(db)
        return {
            "action_taken": False,
            "cluster_cpu_moving_avg": c_avg,
            "active_instances": count,
            "cooldown_remaining_seconds": auto_scaling_engine.cooldown_remaining(),
            "reason": "Within steady-state bounds, cooldown active, or capacity limits reached.",
        }
    return {"action_taken": True, "event": ScalingEventOut.model_validate(ev)}


@router.put("/config")
def update_scaling_config(
    payload: ScalingConfigUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    if payload.scale_down_cpu_threshold >= payload.scale_up_cpu_threshold:
        raise HTTPException(
            status_code=400,
            detail="Scale-down threshold must be strictly less than scale-up threshold for anti-flapping hysteresis",
        )

    settings.scale_up_cpu_threshold = payload.scale_up_cpu_threshold
    settings.scale_down_cpu_threshold = payload.scale_down_cpu_threshold
    settings.cooldown_seconds = payload.cooldown_seconds
    settings.min_app_instances = payload.min_app_instances
    settings.max_local_app_instances = payload.max_local_app_instances
    settings.hybrid_cloud_burst_enabled = payload.hybrid_cloud_burst_enabled

    db.add(
        InfrastructureAction(
            action_type="scaling_config_updated",
            actor=user.username,
            target_resource="auto_scaler",
            command=f"UP>{payload.scale_up_cpu_threshold}% DOWN<{payload.scale_down_cpu_threshold}% COOLDOWN={payload.cooldown_seconds}s",
            result="Updated auto-scaling policy thresholds",
            status="success",
            duration_ms=2.0,
        )
    )
    db.commit()
    return {"status": "updated", "config": payload.model_dump()}


@router.post("/toggle")
def toggle_auto_scaling(enabled: bool, user: User = Depends(require_operator)):
    telemetry_engine.auto_scale_enabled = enabled
    return {"auto_scale_enabled": telemetry_engine.auto_scale_enabled, "updated_by": user.username}
