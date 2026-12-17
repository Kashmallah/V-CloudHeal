"""Lightweight FastAPI Workload Application (Layer 3) deployed on Application VMs.

Exposes:
- GET /health       : HAProxy & Orchestrator health verification endpoint
- GET /metrics      : Prometheus text exposition metrics (with simulated/real CPU override support)
- GET /api/workload : Application request processing + DB connectivity verification
- POST /api/stress  : Controlled real CPU burn for auto-scaling verification
- POST /api/load    : Set sustained worker CPU load level (optionally with real background CPU work)
- POST /api/crash   : Controlled unhealthy toggle (503) for self-healing verification
"""

from __future__ import annotations

import math
import multiprocessing as mp
import os
import socket
import time
from datetime import datetime, timezone

import psutil
from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

INSTANCE_ID = os.getenv("VCLOUDHEAL_INSTANCE_ID", socket.gethostname())
LISTEN_PORT = int(os.getenv("VCLOUDHEAL_PORT", "8000"))
DB_TIER_ENDPOINT = os.getenv("VCLOUDHEAL_DB_TIER", "sqlite-local")

VCPU = max(1, int(os.getenv("VCLOUDHEAL_VCPU", "1")))
RAM_MB = max(64, int(os.getenv("VCLOUDHEAL_RAM_MB", "512")))
_PROC = psutil.Process(os.getpid())
_PROC.cpu_percent(interval=None)

APP_STATE: dict = {
    "healthy": True,
    "requests_total": 0,
    "target_cpu": 0.0,
    "stress_active": False,
}

app = FastAPI(title=f"V-CloudHeal Workload Node ({INSTANCE_ID})", version="1.0.0")


class StressRequest(BaseModel):
    duration_seconds: float = Field(default=5.0, ge=0.1, le=60.0)


class LoadSetRequest(BaseModel):
    cpu_percent: float | None = Field(default=None, ge=0.0, le=100.0)
    burn_seconds: float = Field(default=0.0, ge=0.0, le=30.0)


def _burn_slice(seconds: float) -> None:
    end = time.perf_counter() + seconds
    x = 1.0001
    while time.perf_counter() < end:
        x = (x * 1.0001) % 1000.0


def _duty_loop(target: "mp.Value") -> None:
    """Keep one vCPU busy for the requested share of the time.

    Runs as its own OS process: a thread-based loop is bounded by the Python GIL
    and could never use more than a single core, so a multi-vCPU guest could not
    exceed one core's worth of utilization.
    """
    slice_s = 0.1
    while True:
        level = float(target.value)
        if level <= 0.0:
            time.sleep(0.2)
            continue
        busy = slice_s * min(100.0, level) / 100.0
        if busy > 0:
            _burn_slice(busy)
        idle = slice_s - busy
        if idle > 0:
            time.sleep(idle)


_TARGET_CPU = mp.Value("d", 0.0)
_BURNERS: list[psutil.Process] = []


def _start_burners() -> None:
    _BURNERS.clear()
    for _ in range(VCPU):
        proc = mp.Process(target=_duty_loop, args=(_TARGET_CPU,), daemon=True)
        proc.start()
        try:
            _BURNERS.append(psutil.Process(proc.pid))
        except psutil.NoSuchProcess:
            pass
    for burner in _BURNERS:
        burner.cpu_percent(interval=None)


# Only the serving process spawns burners: on the 'spawn' start method (Windows) a
# worker re-imports this module, and re-running this would recurse forever.
if mp.current_process().name == "MainProcess":
    _start_burners()


def _measured_cpu(sample_s: float | None = None) -> float:
    """Workload CPU as a percent of its vCPU budget (summed across the burner processes)."""
    if sample_s:
        time.sleep(sample_s)
    raw = _PROC.cpu_percent(interval=None)
    for burner in _BURNERS:
        try:
            raw += burner.cpu_percent(interval=None)
        except psutil.NoSuchProcess:
            pass
    return round(min(100.0, raw / (VCPU * 100.0) * 100.0), 2)


def _measured_memory() -> float:
    rss_mb = _PROC.memory_info().rss / (1024 * 1024)
    return round(min(100.0, (rss_mb / RAM_MB) * 100.0), 2)


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def node_status_page():
    cpu = _current_cpu()
    mem = psutil.virtual_memory().percent
    status_txt = "HEALTHY (200 OK)" if APP_STATE["healthy"] else "UNHEALTHY (503)"
    color = "#22c55e" if APP_STATE["healthy"] else "#ef4444"
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>V-CloudHeal Node {INSTANCE_ID}</title>
<style>body{{font-family:system-ui,sans-serif;background:#0b111b;color:#eef4fc;margin:2rem auto;max-width:640px;padding:1.5rem;}}
.card{{background:#111927;border:1px solid #253349;border-radius:10px;padding:1.25rem;}}
.badge{{display:inline-block;padding:0.2rem 0.6rem;border-radius:999px;background:{color};color:#fff;font-weight:700;font-size:0.85rem;}}
code{{color:#38bdf8;}}</style></head>
<body><div class="card">
<h2>V-CloudHeal Application Worker: <code>{INSTANCE_ID}</code></h2>
<p>Status: <span class="badge">{status_txt}</span></p>
<ul>
<li><strong>OS PID:</strong> <code>{os.getpid()}</code></li>
<li><strong>Listen Port:</strong> <code>{LISTEN_PORT}</code></li>
<li><strong>CPU / RAM:</strong> <code>{cpu:.1f}% / {mem:.1f}%</code></li>
<li><strong>Requests Served:</strong> <code>{APP_STATE["requests_total"]}</code></li>
<li><strong>Database Tier:</strong> <code>{DB_TIER_ENDPOINT}</code></li>
</ul>
<p>Endpoints: <code>GET /health</code> &bull; <code>GET /api/workload</code> &bull; <code>GET /metrics</code></p>
</div></body></html>"""


@app.get("/health")
def health():
    if not APP_STATE["healthy"]:
        raise HTTPException(status_code=503, detail=f"Instance {INSTANCE_ID} marked unhealthy")
    return {
        "status": "healthy",
        "instance": INSTANCE_ID,
        "pid": os.getpid(),
        "port": LISTEN_PORT,
        "cpu_percent": _measured_cpu(),
        "memory_percent": _measured_memory(),
        "requests_total": APP_STATE["requests_total"],
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/workload")
def process_workload():
    if not APP_STATE["healthy"]:
        raise HTTPException(status_code=503, detail=f"Instance {INSTANCE_ID} unhealthy (503)")
    APP_STATE["requests_total"] += 1
    checksum = sum(math.sqrt(i) for i in range(1, 600))
    return {
        "instance": INSTANCE_ID,
        "pid": os.getpid(),
        "port": LISTEN_PORT,
        "requests_served": APP_STATE["requests_total"],
        "db_tier": DB_TIER_ENDPOINT,
        "checksum": round(checksum, 4),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/api/stress")
def trigger_cpu_stress(payload: StressRequest):
    """Run a bounded CPU stress loop for testing real Prometheus HighCPU alerts."""
    _burn_slice(min(payload.duration_seconds, 5.0))
    return {
        "instance": INSTANCE_ID,
        "pid": os.getpid(),
        "status": "stress_completed",
        "duration_s": min(payload.duration_seconds, 5.0),
    }


@app.post("/api/load")
def set_load_profile(payload: LoadSetRequest):
    """Set a real CPU duty cycle and return the utilization psutil measured while it ran."""
    APP_STATE["target_cpu"] = 0.0 if payload.cpu_percent is None else float(payload.cpu_percent)
    _TARGET_CPU.value = APP_STATE["target_cpu"]
    if payload.burn_seconds > 0:
        _burn_slice(min(payload.burn_seconds, 15.0))
    measured = _measured_cpu(0.35)
    return {
        "instance": INSTANCE_ID,
        "pid": os.getpid(),
        "cpu_percent": measured,
        "measured_cpu_percent": measured,
        "target_cpu": APP_STATE["target_cpu"],
    }


@app.post("/api/crash")
def toggle_unhealthy(healthy: bool = False):
    """Toggle /health status between 503 and 200 for self-healing lab tests."""
    APP_STATE["healthy"] = healthy
    return {"instance": INSTANCE_ID, "pid": os.getpid(), "healthy": APP_STATE["healthy"]}


@app.get("/metrics")
def prometheus_metrics():
    cpu = _measured_cpu()
    mem = _measured_memory()
    up = 1 if APP_STATE["healthy"] else 0
    body = (
        "# HELP vcloudheal_app_up Application health status (1=up, 0=down)\n"
        "# TYPE vcloudheal_app_up gauge\n"
        f'vcloudheal_app_up{{instance="{INSTANCE_ID}",port="{LISTEN_PORT}"}} {up}\n'
        "# HELP vcloudheal_app_requests_total Total workload requests served\n"
        "# TYPE vcloudheal_app_requests_total counter\n"
        f'vcloudheal_app_requests_total{{instance="{INSTANCE_ID}",port="{LISTEN_PORT}"}} {APP_STATE["requests_total"]}\n'
        "# HELP vcloudheal_node_cpu_percent Current node CPU percent\n"
        "# TYPE vcloudheal_node_cpu_percent gauge\n"
        f'vcloudheal_node_cpu_percent{{instance="{INSTANCE_ID}",port="{LISTEN_PORT}"}} {cpu}\n'
        "# HELP vcloudheal_node_memory_percent Current node memory percent\n"
        "# TYPE vcloudheal_node_memory_percent gauge\n"
        f'vcloudheal_node_memory_percent{{instance="{INSTANCE_ID}",port="{LISTEN_PORT}"}} {mem}\n'
    )
    return Response(content=body, media_type="text/plain; version=0.0.4")
