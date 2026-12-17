"""Real Local Process & CoW Workspace Supervisor for Layer 3 FastAPI Worker Nodes."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from ..config import BASE_DIR, local_route_ip, settings

logger = logging.getLogger("vcloudheal.local_runtime")


@dataclass
class ManagedProcess:
    vm_id: str
    host: str
    port: int
    proc: subprocess.Popen
    workspace_dir: Path
    log_file: object


class LocalRuntimeManager:
    """Manages real OS uvicorn worker processes (one per VM IP) and on-disk CoW workspaces."""

    def __init__(self) -> None:
        self.root = Path(settings.runtime_dir)
        self.golden_dir = self.root / "golden_base"
        self.instances_dir = self.root / "instances"
        self._procs: dict[str, ManagedProcess] = {}

    def node_host(self, vm_id: str) -> str:
        """Dedicated loopback VM address for a node, so each VM owns its own IP."""
        if vm_id.startswith("VM-APP") and vm_id != "VM-APP-GOLDEN":
            suffix = vm_id.rsplit("-", 1)[-1]
            if suffix.isdigit():
                return f"127.0.0.{settings.app_ip_start_octet + int(suffix)}"
        if vm_id.startswith("AWS-BURST"):
            suffix = vm_id.rsplit("-", 1)[-1]
            if suffix.isdigit():
                return f"127.0.0.{90 + int(suffix)}"
        if vm_id == "VM-LB":
            return local_route_ip(settings.lb_ip)
        if vm_id == "VM-DB":
            return local_route_ip(settings.db_ip)
        return "127.0.0.1"

    def node_endpoint(self, vm_id: str, port: int | None = None) -> str:
        return f"{self.node_host(vm_id)}:{port or settings.app_port}"

    def ensure_golden_base(self) -> None:
        self.golden_dir.mkdir(parents=True, exist_ok=True)
        self.instances_dir.mkdir(parents=True, exist_ok=True)
        manifest = self.golden_dir / "golden_manifest.json"
        if not manifest.exists():
            manifest.write_text(
                json.dumps(
                    {
                        "image_id": "VM-APP-GOLDEN",
                        "snapshot": settings.golden_snapshot_name,
                        "app_entrypoint": "backend.app_server.main:app",
                        "read_only": True,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        app_ref = self.golden_dir / "app_template.py"
        src_app = BASE_DIR / "backend" / "app_server" / "main.py"
        if not app_ref.exists() and src_app.exists():
            shutil.copy2(src_app, app_ref)

    @staticmethod
    def _is_port_free(port: int, host: str = "127.0.0.1") -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            return s.connect_ex((host, port)) != 0

    def allocate_port(self, vm_id: str) -> int:
        """Every application node serves the workload on the standard app port of its own VM IP."""
        return settings.app_port

    def get_port(self, vm_id: str) -> int | None:
        mp = self._procs.get(vm_id)
        return mp.port if mp else settings.app_port

    def get_pid(self, vm_id: str) -> int | None:
        mp = self._procs.get(vm_id)
        if mp and mp.proc.poll() is None:
            return mp.proc.pid
        return None

    def is_alive(self, vm_id: str) -> bool:
        mp = self._procs.get(vm_id)
        return bool(mp and mp.proc.poll() is None)

    def clone_workspace(self, vm_id: str) -> tuple[Path, float]:
        """Create an on-disk instance directory hardlinked/cloned from golden_base."""
        self.ensure_golden_base()
        inst_dir = self.instances_dir / vm_id
        inst_dir.mkdir(parents=True, exist_ok=True)
        dst_app = inst_dir / "app_template.py"
        src_app = self.golden_dir / "app_template.py"
        if src_app.exists() and not dst_app.exists():
            try:
                os.link(src_app, dst_app)  # True zero-copy hardlink when supported
            except OSError:
                shutil.copy2(src_app, dst_app)

        port = self.allocate_port(vm_id)
        meta = inst_dir / "instance.json"
        meta.write_text(
            json.dumps(
                {
                    "vm_id": vm_id,
                    "listen_port": port,
                    "parent_snapshot": settings.golden_snapshot_name,
                    "clone_type": "linked_cow",
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        total_bytes = sum(p.stat().st_size for p in inst_dir.rglob("*") if p.is_file())
        # Measure real workspace size in GB (minimum 0.001 GB display granularity)
        return inst_dir, round(max(0.001, total_bytes / (1024 * 1024 * 1024)), 4)

    async def spawn_worker(self, vm_id: str, port: int | None = None) -> tuple[bool, int | None, int, str, float]:
        """Start a real OS uvicorn worker process on this node's dedicated VM IP and wait for /health 200."""
        t0 = time.perf_counter()
        self.ensure_golden_base()
        target_port = port or settings.app_port
        host = self.node_host(vm_id)

        existing = self._procs.get(vm_id)
        if existing and existing.proc.poll() is None:
            # Verify it actually responds
            try:
                async with httpx.AsyncClient(timeout=1.5) as client:
                    r = await client.get(f"http://{host}:{target_port}/health")
                    if r.status_code == 200:
                        ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        return True, existing.proc.pid, target_port, f"Worker {vm_id} already running on PID {existing.proc.pid} ({host}:{target_port})", ms
            except Exception:
                pass
            await self.stop_worker(vm_id, hard=True)

        inst_dir = self.instances_dir / vm_id
        inst_dir.mkdir(parents=True, exist_ok=True)
        log_path = inst_dir / "worker.log"
        log_fh = open(log_path, "a", encoding="utf-8")

        env = os.environ.copy()
        env["VCLOUDHEAL_INSTANCE_ID"] = vm_id
        env["VCLOUDHEAL_PORT"] = str(target_port)
        env["VCLOUDHEAL_BIND_HOST"] = host
        env["VCLOUDHEAL_DB_TIER"] = (
            "local-sqlite" if settings.database_url.startswith("sqlite") else f"{settings.db_ip}:{settings.db_port}"
        )
        env["VCLOUDHEAL_VCPU"] = "1"
        env["VCLOUDHEAL_RAM_MB"] = "512"

        cmd = [
            sys.executable,
            "-m",
            "uvicorn",
            "backend.app_server.main:app",
            "--host",
            host,
            "--port",
            str(target_port),
            "--log-level",
            "warning",
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=str(BASE_DIR),
            env=env,
            stdout=log_fh,
            stderr=log_fh,
        )
        self._procs[vm_id] = ManagedProcess(
            vm_id=vm_id, host=host, port=target_port, proc=proc, workspace_dir=inst_dir, log_file=log_fh
        )

        # Wait up to 8 seconds for worker /health -> 200 OK
        ready = False
        async with httpx.AsyncClient(timeout=1.0) as client:
            for _ in range(40):
                if proc.poll() is not None:
                    break
                try:
                    resp = await client.get(f"http://{host}:{target_port}/health")
                    if resp.status_code == 200:
                        ready = True
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.2)

        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if ready:
            return True, proc.pid, target_port, f"Spawned live FastAPI worker {vm_id} (PID {proc.pid}) on {host}:{target_port}", ms
        return False, proc.pid, target_port, f"Worker {vm_id} failed readiness probe on {host}:{target_port}", ms

    async def stop_worker(self, vm_id: str, hard: bool = False) -> tuple[bool, str, float]:
        t0 = time.perf_counter()
        mp = self._procs.pop(vm_id, None)
        if not mp:
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return True, f"No active OS process for {vm_id}", ms

        pid = mp.proc.pid
        try:
            if mp.proc.poll() is None:
                if hard:
                    mp.proc.kill()
                else:
                    mp.proc.terminate()
                try:
                    await asyncio.to_thread(mp.proc.wait, 1.5)
                except subprocess.TimeoutExpired:
                    mp.proc.kill()
                    await asyncio.to_thread(mp.proc.wait, 2.0)
        except Exception:
            try:
                mp.proc.kill()
            except Exception:
                pass
        finally:
            try:
                mp.log_file.close()
            except Exception:
                pass

        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return True, f"Stopped OS process PID {pid} ({vm_id}, {'hard' if hard else 'graceful'})", ms

    async def delete_workspace(self, vm_id: str) -> tuple[bool, str, float]:
        t0 = time.perf_counter()
        await self.stop_worker(vm_id, hard=True)
        inst_dir = self.instances_dir / vm_id
        if inst_dir.exists():
            shutil.rmtree(inst_dir, ignore_errors=True)
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return True, f"Removed worker process and workspace {inst_dir}", ms

    def _walk_bytes(self, path: Path, skip_inodes: set[tuple[int, int]] | None = None) -> tuple[int, set[tuple[int, int]]]:
        total = 0
        inodes: set[tuple[int, int]] = set()
        if not path.exists():
            return 0, inodes
        for entry in path.rglob("*"):
            if not entry.is_file():
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            key = (getattr(st, "st_dev", 0), getattr(st, "st_ino", 0))
            inodes.add(key)
            if skip_inodes and key in skip_inodes and key[1] != 0:
                continue
            total += st.st_size
        return total, inodes

    def measure_template_gb(self) -> float:
        self.ensure_golden_base()
        total, _ = self._walk_bytes(self.golden_dir)
        return round(total / (1024 ** 3), 6)

    def measure_instance_disk(self, vm_id: str) -> tuple[float, float]:
        """Return (full-template GB, extra unique GB) using file sizes and hardlink identity."""
        self.ensure_golden_base()
        golden_bytes, golden_inodes = self._walk_bytes(self.golden_dir)
        extra, _ = self._walk_bytes(self.instances_dir / vm_id, skip_inodes=golden_inodes)
        gb = 1024 ** 3
        return round(golden_bytes / gb, 6), round(extra / gb, 6)

    async def shutdown_all(self) -> None:
        for vm_id in list(self._procs.keys()):
            await self.stop_worker(vm_id, hard=False)


local_runtime = LocalRuntimeManager()
