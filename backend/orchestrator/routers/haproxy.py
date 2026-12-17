"""HAProxy dynamic backend pool & Live Reverse Proxy Traffic Swapping endpoints (/api/haproxy)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from ..auth import get_current_user, require_operator
from ..config import settings
from ..database import get_db
from ..models import InfrastructureAction, User, VirtualMachine
from ..schemas import HAProxyBackendAction
from ..services.haproxy_driver import haproxy_driver
from ..services.live_proxy import live_lb
from ..services.local_runtime import local_runtime

router = APIRouter(prefix="/api/haproxy", tags=["HAProxy Runtime API"])


@router.get("/pool")
def get_backend_pool(db: Session = Depends(get_db), _user: User = Depends(get_current_user)):
    backends = (
        db.query(VirtualMachine)
        .filter(VirtualMachine.role.in_(["app_server", "cloud_burst"]))
        .order_by(VirtualMachine.id.asc())
        .all()
    )
    slot_map = {s.vm_id: s for s in live_lb.get_slots()}
    return {
        "frontend": {
            "vip": f"{settings.lb_ip}:80" if settings.mode != "local" else f"{settings.lb_ip}:{settings.vip_port}",
            "vip_local_endpoint": f"http://{settings.host}:{settings.vip_port}" if settings.mode == "local" else None,
            "orchestrator_vip_path": f"http://{settings.host}:{settings.port}/vip/api/workload",
            "mode": "http",
            "algorithm": "weighted-roundrobin",
            "total_proxied": live_lb.total_proxied,
            "total_swaps": live_lb.total_swaps,
            "recent_routes": live_lb.recent_routes[:15],
        },
        "backend_pool": "app_backend",
        "servers": [
            {
                "vm_id": b.vm_id,
                "address": f"{local_runtime.node_host(b.vm_id)}:{b.listen_port or settings.app_port}" if settings.mode == "local" else f"{b.ip_address}:{b.port}",
                "virtual_ip": f"{b.ip_address}:{b.port}",
                "pid": b.pid,
                "role": b.role,
                "vm_state": b.state,
                "haproxy_state": b.haproxy_state,
                "weight": b.haproxy_weight,
                "is_healthy": b.is_healthy,
                "latency_ms": slot_map[b.vm_id].last_latency_ms if b.vm_id in slot_map and slot_map[b.vm_id].last_latency_ms > 0 else b.latency_ms,
                "active_connections": slot_map[b.vm_id].requests_routed if b.vm_id in slot_map else b.active_connections,
                "failovers_from": slot_map[b.vm_id].failovers_from if b.vm_id in slot_map else 0,
            }
            for b in backends
        ],
    }


@router.post("/backend/state")
async def update_backend_state(
    payload: HAProxyBackendAction,
    db: Session = Depends(get_db),
    user: User = Depends(require_operator),
):
    vm = db.query(VirtualMachine).filter(VirtualMachine.vm_id == payload.vm_id).first()
    if not vm or vm.role not in {"app_server", "cloud_burst"}:
        raise HTTPException(status_code=404, detail="Backend application server not found")

    if payload.state in {"maint", "drain"}:
        ready_count = (
            db.query(VirtualMachine)
            .filter(
                VirtualMachine.role.in_(["app_server", "cloud_burst"]),
                VirtualMachine.haproxy_state == "ready",
                VirtualMachine.vm_id != payload.vm_id,
            )
            .count()
        )
        if ready_count == 0:
            raise HTTPException(
                status_code=400,
                detail="Safety guard: cannot remove the final ready backend server from HAProxy pool",
            )

    res = await haproxy_driver.set_server_state(payload.vm_id, payload.state)
    vm.haproxy_state = payload.state
    commands = [res.command]
    responses = [res.response]
    total_ms = res.duration_ms

    if payload.weight is not None:
        w_res = await haproxy_driver.set_server_weight(payload.vm_id, payload.weight)
        vm.haproxy_weight = payload.weight
        commands.append(w_res.command)
        responses.append(w_res.response)
        total_ms += w_res.duration_ms

    db.add(
        InfrastructureAction(
            action_type="haproxy_runtime_api",
            actor=user.username,
            target_resource=payload.vm_id,
            command="; ".join(commands),
            result="; ".join(responses),
            status="success" if res.success else "failed",
            duration_ms=round(total_ms, 2),
        )
    )
    db.commit()
    return {"vm_id": vm.vm_id, "haproxy_state": vm.haproxy_state, "weight": vm.haproxy_weight, "response": "; ".join(responses)}


@router.post("/test-route")
async def route_live_haproxy_request(db: Session = Depends(get_db), _user: User = Depends(get_current_user)):
    """Forward a real HTTP request through the Load Balancer VIP to healthy backend workers (with live failover swap)."""
    if settings.mode in {"local", "vmware"}:
        status_code, body, meta = await live_lb.forward_http("/api/workload", "GET")
        if status_code >= 500 or not meta.get("served_by"):
            raise HTTPException(status_code=503, detail=body.get("detail", "No healthy backends in app_backend pool"))
        vm = db.query(VirtualMachine).filter(VirtualMachine.vm_id == meta["served_by"]).first()
        if vm:
            vm.active_connections = body.get("requests_served", vm.active_connections + 1)
            vm.latency_ms = meta["latency_ms"]
            db.commit()
        return {
            "status_code": status_code,
            "served_by": meta["served_by"],
            "backend_addr": meta["backend_addr"],
            "worker_pid": body.get("pid"),
            "requests_served": body.get("requests_served"),
            "swapped": meta["swapped"],
            "swapped_from": meta["swapped_from"],
            "healthy_pool_size": meta["healthy_pool_size"],
            "latency_ms": meta["latency_ms"],
        }

    ready_backends = (
        db.query(VirtualMachine)
        .filter(
            VirtualMachine.role.in_(["app_server", "cloud_burst"]),
            VirtualMachine.state == "running",
            VirtualMachine.is_healthy == True,  # noqa: E712
            VirtualMachine.haproxy_state == "ready",
        )
        .all()
    )
    if not ready_backends:
        raise HTTPException(status_code=503, detail="503 Service Unavailable: No healthy backends in app_backend pool")

    chosen = min(ready_backends, key=lambda v: v.active_connections)
    chosen.active_connections += 1
    db.commit()
    return {
        "status_code": 200,
        "served_by": chosen.vm_id,
        "backend_addr": f"{chosen.ip_address}:{chosen.port}",
        "swapped": False,
        "swapped_from": [],
        "healthy_pool_size": len(ready_backends),
        "latency_ms": chosen.latency_ms,
    }


@router.post("/burst-test")
async def run_load_balancer_burst(
    count: int = Query(default=10, ge=2, le=50),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
):
    """Send multiple live HTTP requests through the Load Balancer to verify live round-robin swapping & distribution."""
    distribution: dict[str, int] = {}
    swaps = 0
    errors = 0
    latencies: list[float] = []

    for _ in range(count):
        if settings.mode in {"local", "vmware"}:
            status_code, _body, meta = await live_lb.forward_http("/api/workload", "GET")
            if status_code == 200 and meta.get("served_by"):
                srv = meta["served_by"]
                distribution[srv] = distribution.get(srv, 0) + 1
                latencies.append(meta["latency_ms"])
                if meta.get("swapped"):
                    swaps += 1
            else:
                errors += 1
        else:
            res = await route_live_haproxy_request(db=db, _user=_user)
            srv = res["served_by"]
            distribution[srv] = distribution.get(srv, 0) + 1
            latencies.append(res["latency_ms"])

    return {
        "total_requests": count,
        "succeeded": count - errors,
        "errors": errors,
        "failover_swaps": swaps,
        "avg_latency_ms": round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
        "distribution": distribution,
    }
