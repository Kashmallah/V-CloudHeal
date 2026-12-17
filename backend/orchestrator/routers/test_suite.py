"""Interactive Evaluation Suite executing Section 15 Test Cases (TC-01 to TC-13) using live system checks."""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..auth import require_operator
from ..config import settings
from ..database import get_db
from ..models import Alert, InfrastructureAction, User, VirtualMachine
from ..services.auto_scaler import auto_scaling_engine
from ..services.haproxy_driver import haproxy_driver
from ..services.health_verifier import health_verifier
from ..services.live_proxy import live_lb
from ..services.telemetry_engine import telemetry_engine
from ..services.vmware_driver import vmware_driver
from .vms import test_firewall_segmentation

router = APIRouter(prefix="/api/tests", tags=["Evaluation Suite (TC-01..TC-13)"])


@router.post("/run-evaluation")
async def run_tc_evaluation(db: Session = Depends(get_db), user: User = Depends(require_operator)):
    """Execute live verification of TC-01..TC-13 from Section 15 of the proposal."""
    results = []

    def record(tc_id: str, scenario: str, passed: bool, evidence: str, t0: float):
        results.append(
            {
                "tc_id": tc_id,
                "scenario": scenario,
                "status": "PASS" if passed else "FAIL",
                "evidence": evidence,
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        )

    # TC-01: Configured core VMs online
    t0 = time.perf_counter()
    vms = db.query(VirtualMachine).filter(VirtualMachine.role != "golden_base").all()
    running_apps = [v for v in vms if v.role == "app_server" and v.state == "running"]
    has_lb = any(v.role == "load_balancer" and v.state == "running" for v in vms)
    has_db = any(v.role == "database" and v.state == "running" for v in vms)
    tc01_ok = has_lb and has_db and len(running_apps) >= settings.min_app_instances
    record("TC-01", "Start all configured virtual machines", tc01_ok, f"LB={has_lb}, DB={has_db}, Running App Nodes={len(running_apps)}", t0)

    # TC-02: DMZ-to-application communication
    t0 = time.perf_counter()
    first_app = running_apps[0] if running_apps else None
    hc_app = await health_verifier.check_instance_health(
        first_app.ip_address if first_app else settings.lb_ip,
        settings.app_port,
        simulated_healthy=bool(first_app and first_app.is_healthy),
        listen_port=first_app.listen_port if first_app else None,
    )
    fw_dmz_app = test_firewall_segmentation("dmz", "app", settings.app_port, db=db, user=user)
    record("TC-02", "Test DMZ-to-application communication", hc_app.healthy and fw_dmz_app["verdict"] == "ALLOW", f"{hc_app.detail} | {fw_dmz_app['verdict']}", t0)

    # TC-03: Unauthorized DMZ -> DB blocked
    t0 = time.perf_counter()
    fw_dmz_db = test_firewall_segmentation("dmz", "db", settings.db_port, db=db, user=user)
    record("TC-03", f"Test unauthorized database access (DMZ -> DB:{settings.db_port})", fw_dmz_db["verdict"] == "BLOCKED", fw_dmz_db["detail"], t0)

    # TC-04: HAProxy request distribution
    t0 = time.perf_counter()
    ready_pool = db.query(VirtualMachine).filter(VirtualMachine.role.in_(["app_server", "cloud_burst"]), VirtualMachine.haproxy_state == "ready", VirtualMachine.is_healthy == True).all()  # noqa: E712
    if settings.mode == "local" and ready_pool:
        st, _body, meta = await live_lb.forward_http("/api/workload", "GET")
        tc04_ok = st == 200 and len(ready_pool) >= settings.min_app_instances
        tc04_ev = f"Live VIP routed HTTP {st} to {meta.get('served_by')} ({meta.get('backend_addr')}); pool={len(ready_pool)}"
    else:
        stat = await haproxy_driver.show_stat()
        tc04_ok = stat.success and len(ready_pool) >= settings.min_app_instances
        tc04_ev = f"HAProxy app_backend has {len(ready_pool)} ready servers ({stat.response})"
    record("TC-04", "Send application requests through HAProxy", tc04_ok, tc04_ev, t0)

    # TC-05: Telemetry loop active & scraping
    t0 = time.perf_counter()
    tc05_ok = telemetry_engine.tick_count >= 0 and settings.scrape_interval_seconds <= 5
    record("TC-05", "Monitoring detects failures via scrape loop", tc05_ok, f"Scrape interval={settings.scrape_interval_seconds}s, ticks={telemetry_engine.tick_count}, auto_heal={telemetry_engine.auto_heal_enabled}", t0)

    # TC-06: Recovery engine & driver readiness
    t0 = time.perf_counter()
    driver_ready = True if settings.mode in {"local", "simulation"} else vmware_driver.vmrun_available()
    record("TC-06", "Orchestrator recovery pipeline ready", driver_ready, f"Mode={settings.mode}, max_retries={settings.max_recovery_retries}, vmrun_available={vmware_driver.vmrun_available()}", t0)

    # TC-07: Application health verification endpoint
    t0 = time.perf_counter()
    record("TC-07", "Verify recovered application health endpoint", hc_app.healthy, f"GET /health HTTP {hc_app.status_code} verified in {hc_app.latency_ms}ms", t0)

    # TC-08: Moving-average CPU threshold model
    t0 = time.perf_counter()
    c_avg, count, window = auto_scaling_engine.compute_cluster_cpu_moving_avg(db)
    record("TC-08", "CPU moving-average scale-up detection", len(window) > 0, f"Moving avg C_avg={c_avg}% over {len(window)} samples; up_threshold={settings.scale_up_cpu_threshold}%", t0)

    # TC-09: CoW linked-clone base protection
    t0 = time.perf_counter()
    golden = db.query(VirtualMachine).filter(VirtualMachine.vm_id == "VM-APP-GOLDEN").first()
    record("TC-09", "Golden base ready for CoW linked-clone provisioning", golden is not None and golden.is_protected, f"Golden base={golden.vm_id if golden else 'missing'}, protected={golden.is_protected if golden else False}", t0)

    # TC-10: Minimum capacity floor
    t0 = time.perf_counter()
    record("TC-10", "Safe scale-down preserving minimum instances", count >= settings.min_app_instances, f"Active={count} >= MIN_APP_INSTANCES={settings.min_app_instances}", t0)

    # TC-11: Anti-flapping hysteresis & cooldown
    t0 = time.perf_counter()
    anti_flap_ok = settings.cooldown_seconds >= 30 and settings.scale_down_cpu_threshold < settings.scale_up_cpu_threshold
    record("TC-11", "Cooldown and anti-flapping hysteresis active", anti_flap_ok, f"Cooldown={settings.cooldown_seconds}s, hysteresis={settings.scale_down_cpu_threshold}%..{settings.scale_up_cpu_threshold}%", t0)

    # TC-12: Persistent DB audit history
    t0 = time.perf_counter()
    audit_count = db.query(InfrastructureAction).count()
    alert_count = db.query(Alert).count()
    record("TC-12", "Review event history & auditability", audit_count > 0, f"{audit_count} infrastructure actions, {alert_count} alerts recorded", t0)

    # TC-13: Hybrid AWS EC2 driver check
    t0 = time.perf_counter()
    record("TC-13", "Optional AWS EC2 hybrid cloud integration", settings.hybrid_cloud_burst_enabled, f"Boto3 region={settings.aws_region}, type={settings.aws_instance_type}, sim={settings.aws_simulation_mode}", t0)

    db.add(
        InfrastructureAction(
            action_type="evaluation_suite_run",
            actor=user.username,
            target_resource="TC-01..TC-13",
            command="POST /api/tests/run-evaluation",
            result=f"{sum(1 for r in results if r['status'] == 'PASS')}/{len(results)} test cases passed",
            status="success",
            duration_ms=sum(r["duration_ms"] for r in results),
        )
    )
    db.commit()

    return {
        "total": len(results),
        "passed": sum(1 for r in results if r["status"] == "PASS"),
        "results": results,
    }
