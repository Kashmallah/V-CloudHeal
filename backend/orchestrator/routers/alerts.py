"""Alertmanager webhook ingestion and alert history endpoints (/api/alerts)."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..auth import get_current_user, require_operator, verify_webhook_secret
from ..database import get_db
from ..models import Alert, InfrastructureAction, User, VirtualMachine
from ..schemas import AlertOut, AlertmanagerWebhookPayload
from ..services.auto_scaler import auto_scaling_engine
from ..services.self_healer import self_healing_engine

router = APIRouter(prefix="/api/alerts", tags=["Alerts"])


@router.get("", response_model=list[AlertOut])
def list_alerts(limit: int = 50, db: Session = Depends(get_db), _user: User = Depends(get_current_user)):
    return db.query(Alert).order_by(Alert.received_at.desc()).limit(limit).all()


@router.post("/webhook")
async def alertmanager_webhook(
    payload: AlertmanagerWebhookPayload,
    db: Session = Depends(get_db),
    _verified: bool = Depends(verify_webhook_secret),
):
    """Receive Prometheus Alertmanager v2 webhooks, validate events, and trigger closed-loop orchestration."""
    processed = []
    for item in payload.alerts:
        labels = {**payload.commonLabels, **item.labels}
        annotations = {**payload.commonAnnotations, **item.annotations}
        alertname = str(labels.get("alertname", "UnknownAlert"))
        instance = str(labels.get("instance", "unknown"))
        severity = str(labels.get("severity", "warning"))
        vm_id = labels.get("vm_id")
        if not vm_id and ":" in instance:
            ip = instance.split(":")[0]
            vm_match = db.query(VirtualMachine).filter(VirtualMachine.ip_address == ip).first()
            if vm_match:
                vm_id = vm_match.vm_id

        fingerprint = item.fingerprint or f"{alertname}-{vm_id or instance}-{int(time.time())}"
        summary = str(annotations.get("summary") or annotations.get("description") or f"{alertname} on {vm_id or instance}")

        alert_rec = Alert(
            fingerprint=fingerprint,
            alertname=alertname,
            vm_id=vm_id,
            instance=instance,
            severity=severity,
            status=item.status,
            summary=summary,
            labels_json=json.dumps(labels),
            annotations_json=json.dumps(annotations),
            handled=False,
        )
        db.add(alert_rec)
        db.commit()
        db.refresh(alert_rec)

        action_taken = "logged"
        if item.status == "firing":
            if alertname in {"InstanceDown", "AppUnhealthy", "ServiceCrash"} and vm_id:
                if not self_healing_engine.is_recovering(vm_id):
                    ev = await self_healing_engine.heal_instance(db, vm_id, trigger_alert=alertname, actor="alertmanager")
                    action_taken = f"self_heal:{ev.status}"
                    alert_rec.handled = True
                    alert_rec.action_taken = action_taken
                else:
                    action_taken = "ignored_duplicate_recovery_active"
            elif alertname in {"HighCPUUtilization", "LowCPUUtilization"}:
                sc_ev = await auto_scaling_engine.evaluate_and_scale(db, actor="alertmanager")
                if sc_ev:
                    action_taken = f"auto_scale:{sc_ev.action}:{sc_ev.target_vm_id}"
                    alert_rec.handled = True
                    alert_rec.action_taken = action_taken
                else:
                    action_taken = "evaluated_no_scale_cooldown_or_bounds"
        elif item.status == "resolved":
            alert_rec.handled = True
            alert_rec.resolved_at = datetime.now(timezone.utc)
            action_taken = "resolved"

        db.add(
            InfrastructureAction(
                action_type="webhook_processed",
                actor="alertmanager",
                target_resource=vm_id or instance,
                command=f"POST /api/alerts/webhook ({alertname}={item.status})",
                result=action_taken,
                status="success",
                duration_ms=14.0,
            )
        )
        db.commit()
        processed.append({"alert_id": alert_rec.id, "alertname": alertname, "vm_id": vm_id, "action": action_taken})

    return {"status": "accepted", "processed_count": len(processed), "results": processed}


@router.post("/{alert_id}/resolve", response_model=AlertOut)
def resolve_alert(alert_id: int, db: Session = Depends(get_db), user: User = Depends(require_operator)):
    al = db.query(Alert).filter(Alert.id == alert_id).first()
    if not al:
        raise HTTPException(status_code=404, detail="Alert not found")
    al.status = "resolved"
    al.handled = True
    al.action_taken = f"Manually resolved by {user.username}"
    al.resolved_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(al)
    return al
