"""Self-Healing Engine implementing Section 6.6 & 11.3 (10-step closed-loop recovery)."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from ..config import settings
from ..models import Alert, InfrastructureAction, RecoveryEvent, VirtualMachine
from .haproxy_driver import haproxy_driver
from .health_verifier import health_verifier
from .vmware_driver import vmware_driver


def _audit(
    db: Session,
    action_type: str,
    target: str,
    command: str,
    result: str,
    status: str = "success",
    duration_ms: float = 0.0,
    actor: str = "self_healer",
) -> None:
    db.add(
        InfrastructureAction(
            action_type=action_type,
            actor=actor,
            target_resource=target,
            command=command,
            result=result,
            status=status,
            duration_ms=duration_ms,
        )
    )


class SelfHealingEngine:
    """Executes zero-touch self-healing with HAProxy draining, bounded retries, and verification."""

    def __init__(self) -> None:
        self._active_recoveries: set[str] = set()
        self._lock = asyncio.Lock()

    def is_recovering(self, vm_id: str) -> bool:
        return vm_id in self._active_recoveries

    async def heal_instance(
        self,
        db: Session,
        vm_id: str,
        trigger_alert: str = "InstanceDown",
        mttd_seconds: float = 4.2,
        actor: str = "self_healer",
    ) -> RecoveryEvent:
        """Execute the 10-step self-healing algorithm from Section 11.3."""
        # Step 2 & 3: Validate target instance & prevent concurrent duplicate recovery
        vm = db.query(VirtualMachine).filter(VirtualMachine.vm_id == vm_id).first()
        if not vm:
            raise ValueError(f"Unknown target VM: {vm_id}")

        async with self._lock:
            if vm_id in self._active_recoveries:
                raise RuntimeError(f"Recovery already active for {vm_id}")
            if vm.is_protected and vm.role in {"golden_base", "database", "load_balancer"}:
                if vm.role == "golden_base":
                    raise RuntimeError("Golden base image is protected against modification")
            if vm.recovery_attempts >= settings.max_recovery_retries:
                event = RecoveryEvent(
                    vm_id=vm_id,
                    trigger_alert=trigger_alert,
                    strategy="escalated_manual_intervention",
                    attempt_number=vm.recovery_attempts + 1,
                    mttd_seconds=mttd_seconds,
                    mttr_seconds=0.0,
                    health_verified=False,
                    status="escalated",
                    steps_log_json=json.dumps(
                        [
                            {
                                "step": "bounded_retry_guard",
                                "status": "blocked",
                                "detail": f"Max recovery retries ({settings.max_recovery_retries}) reached; halting infinite restart loop.",
                            }
                        ]
                    ),
                    completed_at=datetime.now(timezone.utc),
                )
                db.add(event)
                _audit(
                    db,
                    "self_heal_escalated",
                    vm_id,
                    "retry_guard_check",
                    f"Blocked infinite restart loop after {vm.recovery_attempts} attempts",
                    status="blocked",
                    actor=actor,
                )
                db.add(
                    Alert(
                        fingerprint=f"escalate-{vm_id}-{int(time.time())}",
                        alertname="RecoveryRetriesExhausted",
                        vm_id=vm_id,
                        instance=f"{vm.ip_address}:{vm.port}",
                        severity="critical",
                        status="firing",
                        summary=f"Self-healing exhausted {settings.max_recovery_retries} retries for {vm_id}. Manual intervention required.",
                        handled=False,
                    )
                )
                db.commit()
                db.refresh(event)
                return event

            self._active_recoveries.add(vm_id)

        t_start = time.perf_counter()
        steps_log: list[dict[str, str]] = []
        vm.recovery_attempts += 1
        attempt = vm.recovery_attempts
        strategy = "service_restart" if vm.fault_injected == "service_crash" else "linked_clone_rebuild"

        event = RecoveryEvent(
            vm_id=vm_id,
            trigger_alert=trigger_alert,
            strategy=strategy,
            attempt_number=attempt,
            mttd_seconds=round(mttd_seconds, 2),
            status="in_progress",
            steps_log_json="[]",
        )
        db.add(event)
        vm.state = "recovering"
        db.commit()

        try:
            # Step 4: Mark unhealthy backend unavailable (maint/drain) in HAProxy
            if vm.role in {"app_server", "cloud_burst"}:
                hp_maint = await haproxy_driver.set_server_state(vm_id, "maint")
                vm.haproxy_state = "maint"
                steps_log.append(
                    {
                        "step": "haproxy_drain",
                        "status": "ok" if hp_maint.success else "failed",
                        "detail": f"{hp_maint.command} -> {hp_maint.response}",
                    }
                )
                _audit(
                    db,
                    "haproxy_maint",
                    vm_id,
                    hp_maint.command,
                    hp_maint.response,
                    "success" if hp_maint.success else "failed",
                    hp_maint.duration_ms,
                    actor,
                )

            # Step 5 & 6: Execute configured VM recovery operation
            if strategy == "service_restart":
                res = await vmware_driver.restart_service_in_guest(vm_id, vm.vmx_path, listen_port=vm.listen_port)
                if res.pid:
                    vm.pid = res.pid
                if res.listen_port:
                    vm.listen_port = res.listen_port
                steps_log.append(
                    {
                        "step": "guest_service_restart",
                        "status": "ok" if res.success else "failed",
                        "detail": f"{res.command} -> {res.output}",
                    }
                )
                _audit(
                    db,
                    "vm_service_restart",
                    vm_id,
                    res.command,
                    res.output,
                    "success" if res.success else "failed",
                    res.duration_ms,
                    actor,
                )
            else:
                stop_res = await vmware_driver.stop_vm(vm_id, vm.vmx_path, hard=True)
                vm.pid = None
                steps_log.append(
                    {
                        "step": "vm_stop_hard",
                        "status": "ok" if stop_res.success else "failed",
                        "detail": stop_res.output,
                    }
                )
                _audit(
                    db,
                    "vm_stop_hard",
                    vm_id,
                    stop_res.command,
                    stop_res.output,
                    "success" if stop_res.success else "failed",
                    stop_res.duration_ms,
                    actor,
                )

                if vm.role == "app_server" and vm.clone_type == "linked_cow":
                    del_res = await vmware_driver.delete_vm(vm_id, vm.vmx_path)
                    clone_res = await vmware_driver.create_linked_clone(vm_id)
                    if clone_res.listen_port:
                        vm.listen_port = clone_res.listen_port
                    steps_log.append(
                        {
                            "step": "cow_linked_clone_recreate",
                            "status": "ok" if (del_res.success and clone_res.success) else "failed",
                            "detail": clone_res.output,
                        }
                    )
                    _audit(
                        db,
                        "vm_linked_clone_rebuild",
                        vm_id,
                        clone_res.command,
                        clone_res.output,
                        "success" if clone_res.success else "failed",
                        clone_res.duration_ms,
                        actor,
                    )

                start_res = await vmware_driver.start_vm(vm_id, vm.vmx_path, listen_port=vm.listen_port)
                if start_res.pid:
                    vm.pid = start_res.pid
                if start_res.listen_port:
                    vm.listen_port = start_res.listen_port
                if start_res.guest_ip:
                    vm.ip_address = start_res.guest_ip
                steps_log.append(
                    {
                        "step": "vm_start_headless",
                        "status": "ok" if start_res.success else "failed",
                        "detail": start_res.output,
                    }
                )
                _audit(
                    db,
                    "vm_start",
                    vm_id,
                    start_res.command,
                    start_res.output,
                    "success" if start_res.success else "failed",
                    start_res.duration_ms,
                    actor,
                )

            # Clear injected fault if simulated
            if vm.fault_injected != "persistent_fail":
                vm.fault_injected = None

            # Step 7: Check application health endpoint (Stage 5 Health Verification)
            sim_healthy = vm.fault_injected is None
            hc = await health_verifier.check_instance_health(
                vm.ip_address,
                vm.port,
                simulated_healthy=sim_healthy,
                listen_port=vm.listen_port,
            )
            steps_log.append(
                {
                    "step": "post_action_health_check",
                    "status": "ok" if hc.healthy else "failed",
                    "detail": hc.detail,
                }
            )
            _audit(
                db,
                "health_verification",
                vm_id,
                f"GET http://{vm.ip_address}:{vm.port}/health",
                hc.detail,
                "success" if hc.healthy else "failed",
                hc.latency_ms,
                actor,
            )

            # Step 8, 9, 10: Restore to HAProxy pool if healthy, else generate failure alert
            if hc.healthy:
                vm.state = "running"
                vm.is_healthy = True
                vm.latency_ms = hc.latency_ms
                vm.cpu_percent = min(vm.cpu_percent, 32.0)
                vm.recovery_attempts = 0
                vm.last_health_check_at = datetime.now(timezone.utc)

                if vm.role in {"app_server", "cloud_burst"}:
                    await haproxy_driver.register_server(
                        vm_id, vm.ip_address, vm.port, vm.haproxy_weight or 100, listen_port=vm.listen_port
                    )
                    hp_ready = await haproxy_driver.set_server_state(vm_id, "ready")
                    vm.haproxy_state = "ready"
                    steps_log.append(
                        {
                            "step": "haproxy_restore_ready",
                            "status": "ok" if hp_ready.success else "failed",
                            "detail": hp_ready.response,
                        }
                    )
                    _audit(
                        db,
                        "haproxy_ready",
                        vm_id,
                        hp_ready.command,
                        hp_ready.response,
                        "success" if hp_ready.success else "failed",
                        hp_ready.duration_ms,
                        actor,
                    )

                # Resolve open alerts for this VM
                open_alerts = (
                    db.query(Alert)
                    .filter(Alert.vm_id == vm_id, Alert.status == "firing")
                    .all()
                )
                for al in open_alerts:
                    al.status = "resolved"
                    al.handled = True
                    al.action_taken = f"Self-healed via {strategy}"
                    al.resolved_at = datetime.now(timezone.utc)

                event.health_verified = True
                event.status = "recovered"
            else:
                vm.state = "failed"
                vm.is_healthy = False
                event.health_verified = False
                event.status = "failed"
                db.add(
                    Alert(
                        fingerprint=f"heal-fail-{vm_id}-{int(time.time())}",
                        alertname="RecoveryVerificationFailed",
                        vm_id=vm_id,
                        instance=f"{vm.ip_address}:{vm.port}",
                        severity="critical",
                        status="firing",
                        summary=f"Health verification failed after recovery attempt #{attempt} for {vm_id}",
                        handled=False,
                    )
                )

            mttr = round(time.perf_counter() - t_start, 2)
            event.mttr_seconds = mttr
            event.steps_log_json = json.dumps(steps_log)
            event.completed_at = datetime.now(timezone.utc)
            db.commit()
            db.refresh(event)
            return event
        finally:
            self._active_recoveries.discard(vm_id)


self_healing_engine = SelfHealingEngine()
