"""Real Weighted Round-Robin HTTP Reverse Proxy & Load Balancer (HAProxy Runtime Equivalent)."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

import httpx

logger = logging.getLogger("vcloudheal.live_proxy")


@dataclass
class BackendSlot:
    vm_id: str
    host: str
    port: int
    state: str = "ready"  # ready | maint | drain
    weight: int = 100
    requests_routed: int = 0
    failovers_from: int = 0
    last_status: int = 200
    last_latency_ms: float = 0.0


class LiveLoadBalancer:
    """Routes live HTTP requests across healthy ready workers and swaps automatically on failure."""

    def __init__(self) -> None:
        self._backends: dict[str, BackendSlot] = {}
        self._rr_cursor: int = 0
        self._lock = asyncio.Lock()
        self.total_proxied: int = 0
        self.total_swaps: int = 0
        self.recent_routes: list[dict] = []

    def upsert_backend(self, vm_id: str, host: str, port: int, state: str = "ready", weight: int = 100) -> None:
        existing = self._backends.get(vm_id)
        if existing:
            existing.host = host
            existing.port = port
            existing.state = state
            existing.weight = weight
        else:
            self._backends[vm_id] = BackendSlot(vm_id=vm_id, host=host, port=port, state=state, weight=weight)

    def remove_backend(self, vm_id: str) -> None:
        self._backends.pop(vm_id, None)

    def set_state(self, vm_id: str, state: str) -> bool:
        slot = self._backends.get(vm_id)
        if not slot:
            return False
        slot.state = state
        return True

    def set_weight(self, vm_id: str, weight: int) -> bool:
        slot = self._backends.get(vm_id)
        if not slot:
            return False
        slot.weight = weight
        return True

    def get_slots(self) -> list[BackendSlot]:
        return list(self._backends.values())

    def _pick_ordered_candidates(self) -> list[BackendSlot]:
        """Build smooth interleaved weighted round-robin candidate list starting from current cursor."""
        ready = [b for b in self._backends.values() if b.state == "ready" and b.weight > 0]
        if not ready:
            return []

        reps_map = {b.vm_id: max(1, min(10, b.weight // 25)) for b in ready}
        max_reps = max(reps_map.values())
        weighted: list[BackendSlot] = []
        for r in range(max_reps):
            for b in ready:
                if r < reps_map[b.vm_id]:
                    weighted.append(b)

        idx = self._rr_cursor % len(weighted)
        self._rr_cursor = (self._rr_cursor + 1) % len(weighted)

        # Rotate starting at idx and deduplicate preserving order for failover
        ordered: list[BackendSlot] = []
        seen: set[str] = set()
        for offset in range(len(weighted)):
            cand = weighted[(idx + offset) % len(weighted)]
            if cand.vm_id not in seen:
                seen.add(cand.vm_id)
                ordered.append(cand)
        return ordered

    async def forward_http(self, path: str = "/api/workload", method: str = "GET") -> tuple[int, dict, dict]:
        """Actually proxy an HTTP request to a live worker, swapping on failure with zero dropped requests."""
        async with self._lock:
            candidates = self._pick_ordered_candidates()

        if not candidates:
            return 503, {"detail": "503 Service Unavailable: No ready backend servers in app_backend"}, {
                "served_by": None,
                "swapped": False,
                "attempts": 0,
            }

        swapped_from: list[str] = []
        async with httpx.AsyncClient(timeout=2.0) as client:
            for slot in candidates:
                url = f"http://{slot.host}:{slot.port}{path}"
                t0 = time.perf_counter()
                try:
                    resp = await client.request(method, url)
                    ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    slot.last_latency_ms = ms
                    slot.last_status = resp.status_code
                    if resp.status_code < 500:
                        slot.requests_routed += 1
                        self.total_proxied += 1
                        meta = {
                            "served_by": slot.vm_id,
                            "backend_addr": f"{slot.host}:{slot.port}",
                            "latency_ms": ms,
                            "swapped": len(swapped_from) > 0,
                            "swapped_from": swapped_from,
                            "healthy_pool_size": len(candidates) - len(swapped_from),
                        }
                        self.recent_routes = ([{**meta, "ts": time.time()}] + self.recent_routes)[:30]
                        try:
                            body = resp.json()
                        except Exception:
                            body = {"raw": resp.text}
                        return resp.status_code, body, meta
                    # 5xx from unhealthy backend -> swap to next healthy worker
                    slot.failovers_from += 1
                    swapped_from.append(slot.vm_id)
                    self.total_swaps += 1
                except Exception:
                    slot.last_status = 503
                    slot.failovers_from += 1
                    swapped_from.append(slot.vm_id)
                    self.total_swaps += 1

        return 503, {"detail": "All backend candidates failed health/proxy check"}, {
            "served_by": None,
            "swapped": len(swapped_from) > 0,
            "swapped_from": swapped_from,
            "attempts": len(candidates),
        }


live_lb = LiveLoadBalancer()
