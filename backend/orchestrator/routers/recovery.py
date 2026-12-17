"""Self-Healing operations and recovery telemetry endpoints (/api/recovery)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..auth import get_current_user, require_operator
from ..database import get_db
from ..models import RecoveryEvent, User
from ..schemas import RecoveryEventOut
from ..services.self_healer import self_healing_engine
from ..services.telemetry_engine import telemetry_engine

router = APIRouter(prefix="/api/recovery", tags=["Self-Healing"])


@router.get("/events", response_model=list[RecoveryEventOut])
def list_recovery_events(limit: int = 50, db: Session = Depends(get_db), _user: User = Depends(get_current_user)):
    return db.query(RecoveryEvent).order_by(RecoveryEvent.started_at.desc()).limit(limit).all()


@router.post("/heal/{vm_id}", response_model=RecoveryEventOut)
async def trigger_manual_heal(
    vm_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    try:
        ev = await self_healing_engine.heal_instance(
            db, vm_id, trigger_alert="ManualRecoveryTrigger", mttd_seconds=1.5, actor=user.username
        )
        return RecoveryEventOut.model_validate(ev)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/toggle")
def toggle_auto_heal(enabled: bool, user: User = Depends(require_operator)):
    telemetry_engine.auto_heal_enabled = enabled
    return {"auto_heal_enabled": telemetry_engine.auto_heal_enabled, "updated_by": user.username}
