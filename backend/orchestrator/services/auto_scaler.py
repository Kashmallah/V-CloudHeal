"""Auto-Scaling Engine implementing CPU Moving Average (Section 11.1), Anti-Flapping (11.2), CoW Clones (6.8), and AWS EC2 Bursting (6.10)."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

import httpx
from sqlalchemy.orm import Session

from ..config import local_route_ip, settings
from ..models import CloudInstance, InfrastructureAction, ScalingEvent, SystemMetric, VirtualMachine
from .aws_burst_driver import aws_burst_driver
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
    actor: str = "auto_scaler",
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


class AutoScalingEngine:
    """Evaluates C_avg(t) = (1/N) * sum(C(t-i)), enforces anti-flapping cooldown, and scales CoW clones or AWS EC2."""

    def __init__(self) -> None:
        self._last_scale_ts: float = 0.0
        self._lock = asyncio.Lock()

    def cooldown_remaining(self) -> float:
        elapsed = time.monotonic() - self._last_scale_ts
        if self._last_scale_ts == 0.0:
            return 0.0
        return max(0.0, round(settings.cooldown_seconds - elapsed, 1))

    def compute_cluster_cpu_moving_avg(self, db: Session) -> tuple[float, int, list[float]]:
        """Compute C_avg(t) across healthy running app servers over the 20s observation window (N=10 samples)."""
        active_apps = (
            db.query(VirtualMachine)
            .filter(
                VirtualMachine.role.in_(["app_server", "cloud_burst"]),
                VirtualMachine.state == "running",
                VirtualMachine.is_healthy == True,  # noqa: E712
            )
            .all()
        )
        if not active_apps:
            return 0.0, 0, []

        vm_ids = [v.vm_id for v in active_apps]
        n_samples = settings.observation_sample_count
        per_vm_averages: list[float] = []
        series_points: list[float] = []

        for vm_id in vm_ids:
            recent = (
                db.query(SystemMetric)
                .filter(SystemMetric.vm_id == vm_id)
                .order_by(SystemMetric.recorded_at.desc())
                .limit(n_samples)
                .all()
            )
            if recent:
                vals = [m.cpu_percent for m in recent]
                per_vm_averages.append(sum(vals) / len(vals))
                if not series_points:
                    series_points = list(reversed(vals))
            else:
                vm = next(v for v in active_apps if v.vm_id == vm_id)
                per_vm_averages.append(vm.cpu_percent)

        cluster_avg = round(sum(per_vm_averages) / len(per_vm_averages), 2)
        return cluster_avg, len(active_apps), series_points

    def _next_local_clone_slot(self, db: Session) -> tuple[str, str]:
        existing = {
            v.vm_id
            for v in db.query(VirtualMachine).filter(VirtualMachine.role == "app_server").all()
        }
        idx = 3
        while f"VM-APP-{idx:02d}" in existing:
            idx += 1
        return f"VM-APP-{idx:02d}", f"{settings.app_ip_prefix}{settings.app_ip_start_octet + idx}"

    async def evaluate_and_scale(
        self,
        db: Session,
        force_bypass_cooldown: bool = False,
        actor: str = "auto_scaler",
    ) -> ScalingEvent | None:
        """Run one evaluation step of the Section 11.4 Auto-Scaling Algorithm."""
        async with self._lock:
            c_avg, total_active, _ = self.compute_cluster_cpu_moving_avg(db)
            if total_active == 0:
                return None

            local_apps = (
                db.query(VirtualMachine)
                .filter(VirtualMachine.role == "app_server", VirtualMachine.state == "running")
                .order_by(VirtualMachine.created_at.asc())
                .all()
            )
            cloud_apps = (
                db.query(VirtualMachine)
                .filter(VirtualMachine.role == "cloud_burst", VirtualMachine.state == "running")
                .order_by(VirtualMachine.created_at.desc())
                .all()
            )

            cooldown_rem = self.cooldown_remaining()
            if cooldown_rem > 0 and not force_bypass_cooldown:
                return None

            # Scale-Up Check: C_avg > 80%
            if c_avg > settings.scale_up_cpu_threshold:
                if len(local_apps) < settings.max_local_app_instances:
                    return await self._scale_up_local(db, c_avg, total_active, actor)
                if settings.hybrid_cloud_burst_enabled and len(cloud_apps) < settings.aws_max_burst_instances:
                    return await self._scale_up_aws_burst(db, c_avg, total_active, actor)
                return None

            # Scale-Down Check: C_avg < 25%
            if c_avg < settings.scale_down_cpu_threshold:
                # Prefer terminating AWS EC2 burst nodes first to avoid cloud billing (Fig 7 Step 5)
                if cloud_apps:
                    return await self._scale_down_aws_burst(db, cloud_apps[0], c_avg, total_active, actor)
                if len(local_apps) > settings.min_app_instances:
                    # Never remove primary VM-APP-01 or go below MIN_APP_INSTANCES
                    removable = [v for v in reversed(local_apps) if v.vm_id != "VM-APP-01"]
                    if removable:
                        return await self._scale_down_local(db, removable[0], c_avg, total_active, actor)
            return None

    async def _scale_up_local(
        self,
        db: Session,
        c_avg: float,
        instances_before: int,
        actor: str,
    ) -> ScalingEvent:
        t0 = time.perf_counter()
        new_vm_id, new_ip = self._next_local_clone_slot(db)

        clone_res = await vmware_driver.create_linked_clone(new_vm_id)
        _audit(
            db,
            "cow_linked_clone",
            new_vm_id,
            clone_res.command,
            clone_res.output,
            "success" if clone_res.success else "failed",
            clone_res.duration_ms,
            actor,
        )
        if not clone_res.success:
            ev = ScalingEvent(
                action="scale_up",
                target_vm_id=new_vm_id,
                trigger_cpu_avg=c_avg,
                threshold_cpu=settings.scale_up_cpu_threshold,
                instances_before=instances_before,
                instances_after=instances_before,
                provisioning_time_ms=clone_res.duration_ms,
                status="failed",
                reason=f"Linked clone creation failed: {clone_res.output}",
            )
            db.add(ev)
            db.commit()
            db.refresh(ev)
            return ev

        start_res = await vmware_driver.start_vm(new_vm_id, clone_res.vmx_path, listen_port=clone_res.listen_port)
        if start_res.guest_ip:
            new_ip = start_res.guest_ip
        _audit(
            db,
            "vm_start",
            new_vm_id,
            start_res.command,
            start_res.output,
            "success" if start_res.success else "failed",
            start_res.duration_ms,
            actor,
        )

        target_listen_port = start_res.listen_port or clone_res.listen_port

        # Health verification before joining HAProxy pool (Section 16.6 Safe Automation)
        hc = await health_verifier.check_instance_health(
            new_ip, settings.app_port, simulated_healthy=True, listen_port=target_listen_port
        )
        _audit(
            db,
            "health_verification",
            new_vm_id,
            f"GET http://{local_route_ip(new_ip)}:{target_listen_port or settings.app_port}/health",
            hc.detail,
            "success" if hc.healthy else "failed",
            hc.latency_ms,
            actor,
        )
        if not hc.healthy:
            ev = ScalingEvent(
                action="scale_up",
                target_vm_id=new_vm_id,
                trigger_cpu_avg=c_avg,
                threshold_cpu=settings.scale_up_cpu_threshold,
                instances_before=instances_before,
                instances_after=instances_before,
                provisioning_time_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                status="failed",
                reason="New clone failed pre-pool health verification",
            )
            db.add(ev)
            db.commit()
            db.refresh(ev)
            return ev

        # Redistribute CPU load across the larger pool (and update live workers' /api/load)
        running_apps = (
            db.query(VirtualMachine)
            .filter(VirtualMachine.role.in_(["app_server", "cloud_burst"]), VirtualMachine.state == "running")
            .all()
        )
        new_count = instances_before + 1
        redistribution_factor = instances_before / new_count
        for app in running_apps:
            app.cpu_percent = round(max(18.0, app.cpu_percent * redistribution_factor), 2)
            if settings.mode == "local" and app.listen_port:
                try:
                    async with httpx.AsyncClient(timeout=1.5) as client:
                        await client.post(
                            f"http://{local_route_ip(app.ip_address)}:{app.listen_port}/api/load",
                            json={"cpu_percent": app.cpu_percent, "burn_seconds": 0.0},
                        )
                except Exception:
                    pass

        new_cpu = round(max(22.0, c_avg * redistribution_factor), 2)
        if settings.mode == "local" and target_listen_port:
            try:
                async with httpx.AsyncClient(timeout=1.5) as client:
                    await client.post(
                        f"http://{local_route_ip(new_ip)}:{target_listen_port}/api/load",
                        json={"cpu_percent": new_cpu, "burn_seconds": 0.0},
                    )
            except Exception:
                pass

        new_vm = VirtualMachine(
            vm_id=new_vm_id,
            name=f"Auto-Scaled App Instance ({new_vm_id})",
            ip_address=new_ip,
            port=settings.app_port,
            listen_port=target_listen_port,
            pid=start_res.pid,
            network_tier="Application",
            subnet=settings.app_subnet,
            role="app_server",
            state="running",
            haproxy_state="ready",
            haproxy_weight=100,
            vcpu=2,
            ram_mb=2048,
            disk_gb=20.0,
            disk_used_gb=clone_res.disk_used_gb if clone_res.disk_used_gb is not None else 0.0,
            clone_type="linked_cow",
            parent_vm="VM-APP-GOLDEN",
            vmx_path=clone_res.vmx_path,
            is_protected=False,
            is_healthy=True,
            cpu_percent=new_cpu,
            memory_percent=36.0,
            disk_percent=8.0,
            latency_ms=hc.latency_ms,
            active_connections=0,
            last_health_check_at=datetime.now(timezone.utc),
        )
        db.add(new_vm)

        hp_res = await haproxy_driver.register_server(
            new_vm_id, new_ip, settings.app_port, 100, listen_port=target_listen_port
        )
        _audit(
            db,
            "haproxy_register",
            new_vm_id,
            hp_res.command,
            hp_res.response,
            "success" if hp_res.success else "failed",
            hp_res.duration_ms,
            actor,
        )

        # Record metrics so moving average reflects new lower load immediately
        db.add(
            SystemMetric(
                vm_id=new_vm_id,
                cpu_percent=new_vm.cpu_percent,
                memory_percent=new_vm.memory_percent,
                disk_percent=new_vm.disk_percent,
                request_rate=18.0,
                error_rate=0.0,
                latency_ms=new_vm.latency_ms,
                is_healthy=True,
            )
        )

        total_ms = round(clone_res.duration_ms + start_res.duration_ms + hc.latency_ms + hp_res.duration_ms, 2)
        self._last_scale_ts = time.monotonic()

        ev = ScalingEvent(
            action="scale_up",
            target_vm_id=new_vm_id,
            trigger_cpu_avg=c_avg,
            threshold_cpu=settings.scale_up_cpu_threshold,
            instances_before=instances_before,
            instances_after=new_count,
            provisioning_time_ms=total_ms,
            status="success",
            reason=f"20s moving avg CPU {c_avg}% > {settings.scale_up_cpu_threshold}%. Provisioned CoW linked clone from GoldenBase.",
        )
        db.add(ev)
        db.commit()
        db.refresh(ev)
        return ev

    async def _scale_down_local(
        self,
        db: Session,
        target_vm: VirtualMachine,
        c_avg: float,
        instances_before: int,
        actor: str,
    ) -> ScalingEvent:
        vm_id = target_vm.vm_id
        target_vm.state = "draining"
        db.commit()

        # Drain via HAProxy Runtime API first
        hp_drain = await haproxy_driver.set_server_state(vm_id, "drain")
        target_vm.haproxy_state = "drain"
        _audit(
            db,
            "haproxy_drain",
            vm_id,
            hp_drain.command,
            hp_drain.response,
            "success" if hp_drain.success else "failed",
            hp_drain.duration_ms,
            actor,
        )

        # Short async drain period (capped for responsive API/demo)
        await asyncio.sleep(min(0.4, settings.drain_period_seconds * 0.1))

        hp_maint = await haproxy_driver.remove_server(vm_id)
        stop_res = await vmware_driver.stop_vm(vm_id, target_vm.vmx_path, hard=False)
        del_res = await vmware_driver.delete_vm(vm_id, target_vm.vmx_path)
        _audit(
            db,
            "vm_scale_down_remove",
            vm_id,
            f"{stop_res.command} && {del_res.command}",
            f"{hp_maint.response}; {stop_res.output}; {del_res.output}",
            "success" if (stop_res.success and del_res.success) else "failed",
            round(stop_res.duration_ms + del_res.duration_ms, 2),
            actor,
        )

        db.delete(target_vm)
        self._last_scale_ts = time.monotonic()

        ev = ScalingEvent(
            action="scale_down",
            target_vm_id=vm_id,
            trigger_cpu_avg=c_avg,
            threshold_cpu=settings.scale_down_cpu_threshold,
            instances_before=instances_before,
            instances_after=instances_before - 1,
            provisioning_time_ms=round(stop_res.duration_ms + del_res.duration_ms, 2),
            status="success",
            reason=f"20s moving avg CPU {c_avg}% < {settings.scale_down_cpu_threshold}%. Drained & removed excess VM while preserving min={settings.min_app_instances}.",
        )
        db.add(ev)
        db.commit()
        db.refresh(ev)
        return ev

    async def _scale_up_aws_burst(
        self,
        db: Session,
        c_avg: float,
        instances_before: int,
        actor: str,
    ) -> ScalingEvent:
        existing_cloud = db.query(CloudInstance).filter(CloudInstance.state == "running").count()
        slot_idx = existing_cloud + 1
        alias = f"AWS-BURST-{slot_idx:02d}"

        res = await aws_burst_driver.launch_burst_instance(alias, slot_index=slot_idx)
        _audit(
            db,
            "aws_ec2_burst_launch",
            alias,
            res.command,
            res.message,
            "success" if res.success else "failed",
            res.duration_ms,
            actor,
        )
        if not res.success:
            ev = ScalingEvent(
                action="cloud_burst",
                target_vm_id=alias,
                trigger_cpu_avg=c_avg,
                threshold_cpu=settings.scale_up_cpu_threshold,
                instances_before=instances_before,
                instances_after=instances_before,
                provisioning_time_ms=res.duration_ms,
                status="failed",
                reason=res.message,
            )
            db.add(ev)
            db.commit()
            db.refresh(ev)
            return ev

        target_ip = res.public_ip or res.private_ip or "54.210.101.41"
        burst_listen_port: int | None = None
        burst_pid: int | None = None
        if settings.mode == "local":
            spawn_res = await vmware_driver.start_vm(alias)
            burst_listen_port = spawn_res.listen_port
            burst_pid = spawn_res.pid

        hc = await health_verifier.check_instance_health(
            target_ip, 8000, simulated_healthy=True, listen_port=burst_listen_port
        )
        hp_res = await haproxy_driver.register_server(
            alias, target_ip, 8000, 80, listen_port=burst_listen_port
        )
        _audit(
            db,
            "haproxy_bind_ec2",
            alias,
            hp_res.command,
            hp_res.response,
            "success" if hp_res.success else "failed",
            hp_res.duration_ms,
            actor,
        )

        cloud_rec = CloudInstance(
            instance_id=res.instance_id,
            vm_alias=alias,
            region=settings.aws_region,
            instance_type=settings.aws_instance_type,
            ami_id=settings.aws_ami_id,
            public_ip=res.public_ip,
            private_ip=res.private_ip,
            state="running",
            haproxy_bound=hp_res.success and hc.healthy,
            mode=res.mode,
        )
        db.add(cloud_rec)

        vm_rec = VirtualMachine(
            vm_id=alias,
            name=f"AWS EC2 Hybrid Burst ({res.instance_id})",
            ip_address=target_ip,
            port=8000,
            listen_port=burst_listen_port,
            pid=burst_pid,
            network_tier="Hybrid",
            subnet="AWS VPC (us-east-1)",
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
            cpu_percent=round(max(28.0, c_avg * 0.65), 2),
            memory_percent=35.0,
            disk_percent=26.0,
            latency_ms=32.5,
            active_connections=8,
            last_health_check_at=datetime.now(timezone.utc),
        )
        db.add(vm_rec)

        # Relieve local app CPU load after burst
        for app in db.query(VirtualMachine).filter(VirtualMachine.role == "app_server", VirtualMachine.state == "running").all():
            app.cpu_percent = round(max(24.0, app.cpu_percent * 0.72), 2)

        self._last_scale_ts = time.monotonic()
        ev = ScalingEvent(
            action="cloud_burst",
            target_vm_id=alias,
            trigger_cpu_avg=c_avg,
            threshold_cpu=settings.scale_up_cpu_threshold,
            instances_before=instances_before,
            instances_after=instances_before + 1,
            provisioning_time_ms=res.duration_ms,
            status="success",
            reason=f"Local capacity ceiling ({settings.max_local_app_instances} VMs) reached at {c_avg}% CPU. Bursting to AWS EC2 {res.instance_id}.",
        )
        db.add(ev)
        db.commit()
        db.refresh(ev)
        return ev

    async def _scale_down_aws_burst(
        self,
        db: Session,
        burst_vm: VirtualMachine,
        c_avg: float,
        instances_before: int,
        actor: str,
    ) -> ScalingEvent:
        alias = burst_vm.vm_id
        cloud_rec = db.query(CloudInstance).filter(CloudInstance.vm_alias == alias, CloudInstance.state == "running").first()
        instance_id = cloud_rec.instance_id if cloud_rec else alias

        await haproxy_driver.set_server_state(alias, "drain")
        await haproxy_driver.remove_server(alias)
        if settings.mode == "local":
            await vmware_driver.delete_vm(alias)
        ok, cmd, msg, ms = await aws_burst_driver.terminate_burst_instance(
            instance_id, mode=cloud_rec.mode if cloud_rec else "simulated"
        )
        _audit(db, "aws_ec2_terminate", alias, cmd, msg, "success" if ok else "failed", ms, actor)

        if cloud_rec:
            cloud_rec.state = "terminated"
            cloud_rec.haproxy_bound = False
            cloud_rec.terminated_at = datetime.now(timezone.utc)
        db.delete(burst_vm)
        self._last_scale_ts = time.monotonic()

        ev = ScalingEvent(
            action="cloud_terminate",
            target_vm_id=alias,
            trigger_cpu_avg=c_avg,
            threshold_cpu=settings.scale_down_cpu_threshold,
            instances_before=instances_before,
            instances_after=instances_before - 1,
            provisioning_time_ms=ms,
            status="success" if ok else "failed",
            reason=f"Load subsided ({c_avg}% < {settings.scale_down_cpu_threshold}%). Gracefully drained and terminated AWS EC2 {instance_id}.",
        )
        db.add(ev)
        db.commit()
        db.refresh(ev)
        return ev


auto_scaling_engine = AutoScalingEngine()
