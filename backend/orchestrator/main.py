"""V-CloudHeal Control Plane Orchestrator FastAPI Entrypoint."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import BASE_DIR, settings
from .database import SessionLocal, init_db
from .models import VirtualMachine
from .routers import (
    alerts,
    audit,
    auth,
    dashboard,
    haproxy,
    hybrid_cloud,
    recovery,
    scaling,
    test_suite,
    vms,
    vmware,
)
from .services.haproxy_driver import haproxy_driver
from .services.live_proxy import live_lb
from .services.local_runtime import local_runtime
from .services.state_seed import reconcile_live_inventory, seed_initial_state
from .services.telemetry_engine import telemetry_engine
from .services.vmware_driver import vmware_driver

logger = logging.getLogger("vcloudheal.main")
FRONTEND_DIR = BASE_DIR / "frontend"

# Standalone VIP Reverse Proxy App (binds to 127.0.0.1:8000 in local mode)
vip_app = FastAPI(title="V-CloudHeal HAProxy VIP Edge", version="1.0.0")


@vip_app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def vip_forward(path: str, request: Request):
    target_path = f"/{path}" if path else "/api/workload"
    if target_path == "/":
        target_path = "/api/workload"
    status_code, body, meta = await live_lb.forward_http(target_path, request.method)
    return JSONResponse(
        status_code=status_code,
        content={"vip": f"{settings.lb_ip}:{settings.vip_port}", "vip_endpoint": f"{settings.host}:{settings.vip_port}", "proxy_meta": meta, "upstream": body},
    )


async def _boot_local_workers() -> None:
    """In local mode, boot real OS uvicorn processes for running app VMs and bind them to live_lb."""
    live_lb._backends.clear()
    with SessionLocal() as db:
        apps = (
            db.query(VirtualMachine)
            .filter(VirtualMachine.role.in_(["app_server", "cloud_burst"]), VirtualMachine.state == "running")
            .order_by(VirtualMachine.id.asc())
            .all()
        )
        for vm in apps:
            port = vm.listen_port or local_runtime.allocate_port(vm.vm_id)
            local_runtime.clone_workspace(vm.vm_id)
            ok, pid, actual_port, _msg, _ms = await local_runtime.spawn_worker(vm.vm_id, port=port)
            vm.listen_port = actual_port
            vm.pid = pid if ok else None
            vm.is_healthy = ok
            await haproxy_driver.register_server(
                vm.vm_id,
                vm.ip_address,
                vm.port,
                vm.haproxy_weight or 100,
                listen_port=actual_port,
            )
            if vm.haproxy_state != "ready":
                await haproxy_driver.set_server_state(vm.vm_id, vm.haproxy_state)
        db.commit()


async def _attach_vmware_backends() -> None:
    """In vmware mode, bind the real guest IPs into the live LB (startup) so VIP routing + failover work.

    The app tier already runs inside real VMware Workstation Pro guests (VM-APP-01/02, auto-scaled
    linked clones); this simply registers each running guest as a backend of the in-process HAProxy
    Runtime-equivalent load balancer, using the guest's real three-tier address.
    """
    live_lb._backends.clear()
    with SessionLocal() as db:
        apps = (
            db.query(VirtualMachine)
            .filter(VirtualMachine.role.in_(["app_server", "cloud_burst"]), VirtualMachine.state == "running")
            .order_by(VirtualMachine.id.asc())
            .all()
        )
        for vm in apps:
            if vm.vmx_path and Path(vm.vmx_path).exists():
                guest_ip = await vmware_driver.get_guest_ip(vm.vmx_path, wait=False)
                if guest_ip:
                    vm.ip_address = guest_ip
            port = vm.listen_port or vm.port
            await haproxy_driver.register_server(
                vm.vm_id,
                vm.ip_address,
                vm.port,
                vm.haproxy_weight or 100,
                listen_port=port,
            )
            # Verify health and ensure healthy nodes default to ready on startup
            from .services.health_verifier import health_verifier
            hc = await health_verifier.check_instance_health(vm.ip_address, vm.port, retries=1)
            if hc.healthy:
                vm.is_healthy = True
                vm.haproxy_state = "ready"
                await haproxy_driver.set_server_state(vm.vm_id, "ready")
            elif vm.haproxy_state != "ready":
                await haproxy_driver.set_server_state(vm.vm_id, vm.haproxy_state)
        db.commit()
    logger.info("Attached %s real VMware guest backend(s) to the live load balancer", len(live_lb.get_slots()))


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    with SessionLocal() as db:
        seed_initial_state(db)
        reconcile_live_inventory(db)

    vip_server: uvicorn.Server | None = None
    vip_task: asyncio.Task | None = None

    if settings.mode == "local":
        await _boot_local_workers()
    elif settings.mode == "vmware":
        await _attach_vmware_backends()
        logger.info(
            "VMware mode: routing VIP traffic to real guests on %s* (VIP %s:%s)",
            settings.app_ip_prefix,
            settings.lb_ip,
            settings.vip_port,
        )

    if settings.mode in {"local", "vmware"} and local_runtime._is_port_free(settings.vip_port):
        cfg = uvicorn.Config(vip_app, host=settings.host, port=settings.vip_port, log_level="warning")
        vip_server = uvicorn.Server(cfg)
        vip_task = asyncio.create_task(vip_server.serve())
        logger.info(
            "Live HAProxy VIP Edge listening on %s:%s (fronting designed VIP %s:%s)",
            settings.host,
            settings.vip_port,
            settings.lb_ip,
            settings.vip_port,
        )

    await telemetry_engine.start()
    try:
        yield
    finally:
        await telemetry_engine.stop()
        if vip_server is not None:
            vip_server.should_exit = True
        if vip_task is not None:
            try:
                await asyncio.wait_for(vip_task, timeout=3.0)
            except Exception:
                vip_task.cancel()
        if settings.mode == "local":
            await local_runtime.shutdown_all()
        live_lb._backends.clear()


app = FastAPI(
    title="V-CloudHeal Control Plane Orchestrator",
    description="Automated Self-Healing & Auto-Scaling Private Cloud Infrastructure with Hybrid Cloud Bursting",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def disable_frontend_asset_cache(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.startswith("/css/") or path.startswith("/js/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response

# Register API routers
app.include_router(auth.router)
app.include_router(dashboard.router)
app.include_router(vms.router)
app.include_router(alerts.router)
app.include_router(scaling.router)
app.include_router(recovery.router)
app.include_router(haproxy.router)
app.include_router(hybrid_cloud.router)
app.include_router(audit.router)
app.include_router(test_suite.router)
app.include_router(vmware.router)


@app.api_route("/vip/{path:path}", methods=["GET", "POST", "PUT", "DELETE"], tags=["HAProxy VIP Proxy"])
async def orchestrator_vip_proxy(path: str, request: Request):
    """Route live HTTP traffic through the active Load Balancer pool directly from :8080/vip/..."""
    target_path = f"/{path}" if path else "/api/workload"
    status_code, body, meta = await live_lb.forward_http(target_path, request.method)
    return JSONResponse(status_code=status_code, content={"proxy_meta": meta, "upstream": body})


@app.get("/health", tags=["System"])
def orchestrator_health():
    return {
        "status": "healthy",
        "service": "vcloudheal-orchestrator",
        "mode": settings.mode,
        "tick_count": telemetry_engine.tick_count,
        "last_stage": telemetry_engine.last_stage,
        "live_workers": {
            s.vm_id: {"address": f"{s.host}:{s.port}", "state": s.state, "hits": s.requests_routed}
            for s in live_lb.get_slots()
        },
    }


@app.websocket("/ws/telemetry")
async def telemetry_ws(websocket: WebSocket):
    await websocket.accept()
    telemetry_engine.register_ws(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        telemetry_engine.unregister_ws(websocket)
    except Exception:
        telemetry_engine.unregister_ws(websocket)


# Serve static frontend assets
if (FRONTEND_DIR / "css").exists():
    app.mount("/css", StaticFiles(directory=FRONTEND_DIR / "css"), name="css")
if (FRONTEND_DIR / "js").exists():
    app.mount("/js", StaticFiles(directory=FRONTEND_DIR / "js"), name="js")


@app.get("/", include_in_schema=False)
def serve_dashboard():
    index_path = FRONTEND_DIR / "index.html"
    if Path(index_path).exists():
        return FileResponse(index_path)
    return {"message": "V-CloudHeal Orchestrator API is running. Open /docs for OpenAPI UI."}
