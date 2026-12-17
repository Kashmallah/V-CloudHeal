"""Stage 5 Health Verification service (real HTTP /health probing & readiness checks)."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

import httpx

from ..config import local_route_ip, settings


@dataclass
class HealthCheckResult:
    healthy: bool
    status_code: int
    latency_ms: float
    detail: str


class HealthVerifier:
    """Verifies application health endpoint after self-healing or auto-scaling."""

    async def check_instance_health(
        self,
        ip_address: str,
        port: int = 8000,
        simulated_healthy: bool = True,
        retries: int | None = None,
        listen_port: int | None = None,
    ) -> HealthCheckResult:
        # A freshly cloned VMware guest needs time to boot and start its service; probe far longer
        # there than for an already-running local worker process.
        if retries is None:
            retries = 40 if settings.mode == "vmware" else 3
        # In local mode, probe the real OS worker process on this VM's own loopback IP
        if settings.mode == "local" and listen_port:
            url = f"http://{local_route_ip(ip_address)}:{listen_port}/health"
            last_err = "no response"
            async with httpx.AsyncClient(timeout=2.0) as client:
                for attempt in range(1, retries + 1):
                    t0 = time.perf_counter()
                    try:
                        resp = await client.get(url)
                        ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        if resp.status_code == 200:
                            data = resp.json()
                            return HealthCheckResult(
                                True,
                                200,
                                ms,
                                f"GET {url} -> 200 OK (PID {data.get('pid')}, attempt {attempt})",
                            )
                        last_err = f"HTTP {resp.status_code}"
                    except Exception as exc:
                        last_err = str(exc)
                    await asyncio.sleep(0.3)
            return HealthCheckResult(False, 503, 0.0, f"Health probe failed on {url}: {last_err}")

        url = f"http://{ip_address}:{port}/health"
        if settings.mode == "vmware":
            last_err = "timeout"
            async with httpx.AsyncClient(timeout=3.0) as client:
                for attempt in range(1, retries + 1):
                    t0 = time.perf_counter()
                    try:
                        resp = await client.get(url)
                        ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        if resp.status_code == 200:
                            return HealthCheckResult(True, 200, ms, f"GET {url} -> 200 OK (attempt {attempt})")
                        last_err = f"HTTP {resp.status_code}"
                    except Exception as exc:
                        last_err = str(exc)
                    await asyncio.sleep(settings.health_check_interval_seconds)
            return HealthCheckResult(False, 503, 0.0, f"Health probe failed on {url}: {last_err}")

        # Simulation mode
        t0 = time.perf_counter()
        await asyncio.sleep(0.03)
        ms = round((time.perf_counter() - t0) * 1000.0 + 7.5, 2)
        if simulated_healthy:
            return HealthCheckResult(True, 200, ms, f"GET {url} -> 200 OK (db=connected, haproxy_ready=true)")
        return HealthCheckResult(False, 503, ms, f"GET {url} -> 503 Service Unavailable (fault active)")


health_verifier = HealthVerifier()
