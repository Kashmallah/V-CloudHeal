"""Closed-Loop Telemetry Engine (2s scrape interval, real HTTP metrics scraping, Alert eval, Auto-heal & Auto-scale)."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

from ..config import local_route_ip, settings
from ..database import session_scope
from ..models import Alert, SystemMetric, VirtualMachine
from .auto_scaler import auto_scaling_engine
from .live_proxy import live_lb
from .local_runtime import local_runtime
from .self_healer import self_healing_engine
from .vmware_driver import vmware_driver
from .vmware_driver import vmware_driver

logger = logging.getLogger("vcloudheal.telemetry")

_METRIC_RE = re.compile(r"^([a-zA-Z0-9_]+)(?:\{[^}]*\})?\s+([0-9eE.+\-]+)$")


def _parse_prometheus_text(text: str) -> dict[str, float]:
    values: dict[str, float] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _METRIC_RE.match(line)
        if m:
            try:
                values[m.group(1)] = float(m.group(2))
            except ValueError:
                pass
    return values


class TelemetryEngine:
    """Runs the 5-stage closed-loop orchestration cycle every 2 seconds."""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._running = False
        self._ws_clients: set = set()
        self.last_stage: str = "5. Health Verification"
        self.last_tick_at: datetime | None = None
        self.tick_count: int = 0
        self.auto_heal_enabled: bool = True
        self.auto_scale_enabled: bool = True
        self._unhealthy_since: dict[str, float] = {}
        self._unhealthy_streak: dict[str, int] = {}
        self._prometheus_down_until: float = 0.0

    def _note_unhealthy(self, vm: VirtualMachine, unhealthy_targets: list[str]) -> None:
        """Flag a node unhealthy for monitoring immediately, but only escalate to self-healing
        once it has missed `settings.unhealthy_threshold` consecutive scrapes."""
        vm.is_healthy = False
        self._unhealthy_since.setdefault(vm.vm_id, time.monotonic())
        streak = self._unhealthy_streak.get(vm.vm_id, 0) + 1
        self._unhealthy_streak[vm.vm_id] = streak
        if streak >= settings.unhealthy_threshold:
            unhealthy_targets.append(vm.vm_id)

    def _note_healthy(self, vm: VirtualMachine) -> None:
        self._unhealthy_since.pop(vm.vm_id, None)
        self._unhealthy_streak.pop(vm.vm_id, None)
        vm.is_healthy = True
        vm.state = "running"

    def register_ws(self, ws) -> None:
        self._ws_clients.add(ws)

    def unregister_ws(self, ws) -> None:
        self._ws_clients.discard(ws)

    async def broadcast(self, payload: dict) -> None:
        dead = []
        for ws in list(self._ws_clients):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._ws_clients.discard(ws)

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while self._running:
            try:
                await self.run_single_tick()
            except Exception as exc:
                logger.exception("Telemetry loop tick error: %s", exc)
            await asyncio.sleep(settings.scrape_interval_seconds)

    async def _probe_prometheus_cpu(self, instance_ip: str) -> float | None:
        if settings.mode != "vmware":
            return None
        # If Prometheus is not deployed in this lab, connecting would hang until the HTTP timeout
        # on every tick and stretch the 2s loop. Back off for a while after a failed probe.
        if time.monotonic() < self._prometheus_down_until:
            return None
        query = f'100 - (avg by(instance)(rate(node_cpu_seconds_total{{mode="idle",instance=~"{instance_ip}:.*"}}[20s])) * 100)'
        try:
            async with httpx.AsyncClient(timeout=0.6) as client:
                r = await client.get(f"{settings.prometheus_url}/api/v1/query", params={"query": query})
                if r.status_code == 200:
                    data = r.json().get("data", {}).get("result", [])
                    if data:
                        return round(float(data[0]["value"][1]), 2)
        except Exception:
            self._prometheus_down_until = time.monotonic() + 60.0
        return None

    async def _scrape_http_metrics(self, host: str, port: int, vm: VirtualMachine) -> tuple[bool, float, float, float, int]:
        """Scrape a real node's Prometheus /metrics over HTTP (local process or VMware guest)."""
        url = f"http://{host}:{port}/metrics"
        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=1.5) as client:
                resp = await client.get(url)
                ms = round((time.perf_counter() - t0) * 1000.0, 2)
                if resp.status_code != 200:
                    return False, vm.cpu_percent, vm.memory_percent, ms, vm.active_connections
                parsed = _parse_prometheus_text(resp.text)
                is_up = parsed.get("vcloudheal_app_up", 1.0) >= 1.0
                cpu = round(parsed.get("vcloudheal_node_cpu_percent", vm.cpu_percent), 2)
                mem = round(parsed.get("vcloudheal_node_memory_percent", vm.memory_percent), 2)
                reqs = int(parsed.get("vcloudheal_app_requests_total", vm.active_connections))
                return is_up, cpu, mem, ms, reqs
        except Exception:
            return False, 0.0, vm.memory_percent, 0.0, vm.active_connections

    async def _scrape_local_worker(self, vm: VirtualMachine) -> tuple[bool, float, float, float, int]:
        """Scrape a live local FastAPI worker process bound to its own loopback alias."""
        if not vm.listen_port:
            return vm.is_healthy, vm.cpu_percent, vm.memory_percent, vm.latency_ms, vm.active_connections
        return await self._scrape_http_metrics(local_route_ip(vm.ip_address), vm.listen_port, vm)

    async def run_single_tick(self) -> dict:
        """Execute one 5-stage closed-loop orchestration tick."""
        self.tick_count += 1
        self.last_tick_at = datetime.now(timezone.utc)
        summary = {"tick": self.tick_count, "healed": [], "scaled": None}

        with session_scope() as db:
            # Stage 1: Telemetry Collection
            self.last_stage = "1. Telemetry Collection"
            vms = db.query(VirtualMachine).filter(VirtualMachine.role != "golden_base").all()
            unhealthy_targets: list[str] = []
            # Fetched lazily: the running-VMX list is only needed to tell a powered-off guest
            # apart from a crashed service when a scrape actually fails, so skip it when healthy.
            running_vmx: set[str] | None = None

            for vm in vms:
                if vm.state == "stopped":
                    continue

                if vm.role == "load_balancer" and settings.mode in {"local", "vmware"}:
                    import psutil
                    vm.cpu_percent = round(psutil.cpu_percent(interval=None), 2)
                    vm.memory_percent = round(psutil.virtual_memory().percent, 2)
                    vm.active_connections = live_lb.total_proxied
                    vm.is_healthy = True
                elif vm.role == "database" and settings.mode in {"local", "vmware"}:
                    import psutil
                    vm.cpu_percent = round(psutil.cpu_percent(interval=None) * 0.6, 2)
                    vm.memory_percent = round(psutil.virtual_memory().percent, 2)
                    vm.is_healthy = True
                elif settings.mode == "local" and vm.role in {"app_server", "cloud_burst"} and vm.listen_port:
                    vm.pid = local_runtime.get_pid(vm.vm_id)
                    up, cpu, mem, ms, reqs = await self._scrape_local_worker(vm)
                    vm.cpu_percent = cpu
                    vm.memory_percent = mem
                    if ms > 0:
                        vm.latency_ms = ms
                    vm.active_connections = reqs
                    if not up:
                        if not local_runtime.is_alive(vm.vm_id):
                            vm.state = "failed"
                            vm.fault_injected = vm.fault_injected or "vm_down"
                        else:
                            vm.fault_injected = vm.fault_injected or "service_crash"
                        self._note_unhealthy(vm, unhealthy_targets)
                    else:
                        self._note_healthy(vm)
                elif settings.mode == "vmware" and vm.role in {"app_server", "cloud_burst"}:
                    # Real VMware guest: resolve guest IP if missing/changed and scrape HTTP /metrics
                    if vm.vmx_path and vm.ip_address.startswith(settings.app_ip_prefix):
                        guest_ip = await vmware_driver.get_guest_ip(vm.vmx_path, wait=False)
                        if guest_ip and guest_ip != vm.ip_address:
                            vm.ip_address = guest_ip
                            live_lb.upsert_backend(
                                vm.vm_id, guest_ip, vm.port, state=vm.haproxy_state, weight=vm.haproxy_weight or 100
                            )
                    port = vm.listen_port or vm.port
                    up, cpu, mem, ms, reqs = await self._scrape_http_metrics(vm.ip_address, port, vm)
                    vm.cpu_percent = cpu
                    vm.memory_percent = mem
                    if ms > 0:
                        vm.latency_ms = ms
                    vm.active_connections = reqs
                    if not up:
                        prom_cpu = await self._probe_prometheus_cpu(vm.ip_address)
                        if prom_cpu is not None:
                            vm.cpu_percent = prom_cpu
                        if running_vmx is None:
                            running_vmx = {p.lower() for p in await vmware_driver.list_running_vmx()}
                        vm_off = (
                            bool(vm.vmx_path)
                            and Path(vm.vmx_path).exists()
                            and vm.vmx_path.lower() not in running_vmx
                        )
                        if vm_off:
                            vm.state = "failed"
                            vm.fault_injected = vm.fault_injected or "vm_down"
                        else:
                            vm.fault_injected = vm.fault_injected or "service_crash"
                        self._note_unhealthy(vm, unhealthy_targets)
                    else:
                        self._note_healthy(vm)
                elif vm.fault_injected in {"service_crash", "vm_down"}:
                    if vm.fault_injected == "vm_down":
                        vm.state = "failed"
                        vm.cpu_percent = 0.0
                    self._note_unhealthy(vm, unhealthy_targets)
                else:
                    self._unhealthy_since.pop(vm.vm_id, None)
                    self._unhealthy_streak.pop(vm.vm_id, None)
                    prom_cpu = await self._probe_prometheus_cpu(vm.ip_address)
                    if prom_cpu is not None:
                        vm.cpu_percent = prom_cpu

                # Sync live proxy request counts into DB for visibility
                for slot in live_lb.get_slots():
                    if slot.vm_id == vm.vm_id and slot.requests_routed > vm.active_connections:
                        vm.active_connections = slot.requests_routed

                db.add(
                    SystemMetric(
                        vm_id=vm.vm_id,
                        cpu_percent=vm.cpu_percent,
                        memory_percent=vm.memory_percent,
                        disk_percent=vm.disk_percent,
                        request_rate=round(vm.active_connections * 1.6, 1),
                        error_rate=100.0 if not vm.is_healthy else 0.0,
                        latency_ms=vm.latency_ms,
                        is_healthy=vm.is_healthy,
                    )
                )

            # Prune old metrics beyond 1,800 rows
            total_metrics = db.query(SystemMetric).count()
            if total_metrics > 1800:
                cutoff = db.query(SystemMetric.id).order_by(SystemMetric.id.desc()).offset(1200).first()
                if cutoff:
                    db.query(SystemMetric).filter(SystemMetric.id < cutoff[0]).delete()

            db.commit()

            # Stage 2 & 3: Alert Evaluation & Self-Healing Orchestration
            self.last_stage = "2. Alert Evaluation"
            if self.auto_heal_enabled:
                for vm_id in unhealthy_targets:
                    if not self_healing_engine.is_recovering(vm_id):
                        vm = db.query(VirtualMachine).filter(VirtualMachine.vm_id == vm_id).first()
                        if vm and vm.recovery_attempts < settings.max_recovery_retries:
                            existing_alert = (
                                db.query(Alert)
                                .filter(Alert.vm_id == vm_id, Alert.status == "firing")
                                .first()
                            )
                            if not existing_alert:
                                db.add(
                                    Alert(
                                        fingerprint=f"auto-{vm_id}-{int(time.time())}",
                                        alertname="InstanceDown" if vm.fault_injected == "vm_down" else "AppUnhealthy",
                                        vm_id=vm_id,
                                        instance=f"{vm.ip_address}:{vm.port}",
                                        severity="critical",
                                        status="firing",
                                        summary=f"Node {vm_id} failed 2s HTTP /metrics probe ({vm.fault_injected})",
                                        handled=False,
                                    )
                                )
                                db.commit()
                            self.last_stage = "3. Orchestration Decision -> 4. Infrastructure Action"
                            first_seen = self._unhealthy_since.pop(vm_id, None)
                            measured_mttd = round(max(0.1, time.monotonic() - first_seen), 2) if first_seen else float(settings.scrape_interval_seconds)
                            await self_healing_engine.heal_instance(
                                db,
                                vm_id,
                                trigger_alert="InstanceDown" if vm.fault_injected == "vm_down" else "AppUnhealthy",
                                mttd_seconds=measured_mttd,
                            )
                            summary["healed"].append(vm_id)

            # Stage 3 & 4: Auto-Scaling Evaluation
            if self.auto_scale_enabled:
                ev = await auto_scaling_engine.evaluate_and_scale(db)
                if ev:
                    summary["scaled"] = {"action": ev.action, "target": ev.target_vm_id, "status": ev.status}

            self.last_stage = "5. Health Verification"

        await self.broadcast({"type": "tick", "data": summary, "ts": self.last_tick_at.isoformat()})
        return summary


telemetry_engine = TelemetryEngine()
