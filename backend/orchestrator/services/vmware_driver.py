"""VMware Workstation Pro / vmrun lifecycle, discovery, snapshot inspection & Local Process CoW driver."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from ..config import settings
from .local_runtime import local_runtime

logger = logging.getLogger("vcloudheal.vmware")


def _clone_octet(vm_id: str) -> int:
    """Derive the designed host octet from a replica id (VM-APP-03 -> start_octet + 3)."""
    suffix = vm_id.rsplit("-", 1)[-1]
    if suffix.isdigit():
        return settings.app_ip_start_octet + int(suffix)
    return settings.app_ip_start_octet


def _set_vmx_keys(path: Path, updates: dict[str, str]) -> None:
    """Merge key/value pairs into a .vmx file, matching existing keys case-insensitively."""
    values: dict[str, str] = {}
    written: dict[str, str] = {}
    order: list[str] = []

    def _put(key: str, value: str) -> None:
        low = key.lower()
        if low not in values:
            order.append(low)
        values[low] = value
        written[low] = key

    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                key, raw = line.split("=", 1)
                raw = raw.strip()
                while len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {'"', "'"}:
                    raw = raw[1:-1]
                _put(key.strip(), raw)
    for key, value in updates.items():
        _put(key, value)
    path.write_text("\n".join(f'{written[k]} = "{values[k]}"' for k in order) + "\n", encoding="utf-8")


def _assign_clone_identity(vmx_path: str, vm_id: str) -> None:
    """Give a fresh linked clone its own unique static MAC address.

    VMware linked clones inherit the golden guest's NIC verbatim, so without this every replica
    would reuse the golden MAC/IP and collide. The MAC's last octet encodes the replica's designed
    host octet; the guest's MAC-derived netid unit turns it into the final three-tier address at boot.
    """
    octet = _clone_octet(vm_id)
    mac = f"00:50:56:3f:00:{octet:02x}"
    _set_vmx_keys(
        Path(vmx_path),
        {
            "displayName": vm_id,
            "ethernet0.present": "TRUE",
            "ethernet0.addressType": "static",
            "ethernet0.address": mac,
            "ethernet0.connectionType": os.getenv("VM_NET_TYPE", "nat"),
            "ethernet0.startConnected": "TRUE",
            "ide1:0.startConnected": "FALSE",
        },
    )



@dataclass
class DriverResult:
    success: bool
    command: str
    output: str
    duration_ms: float
    vmx_path: str | None = None
    disk_used_gb: float | None = None
    pid: int | None = None
    listen_port: int | None = None
    guest_ip: str | None = None


class VMwareDriver:
    """Executes VM lifecycle via VMware vmrun, real local OS processes (local mode), or fast simulation."""

    @property
    def vmrun(self) -> str:
        return settings.vmrun_path

    def vmrun_available(self) -> bool:
        return bool(self.vmrun and Path(self.vmrun).exists())

    def _is_vmware_live(self) -> bool:
        return settings.mode == "vmware" and self.vmrun_available()

    def _is_local_runtime(self) -> bool:
        return settings.mode == "local"

    def _run_vmrun(self, args: list[str], timeout: int = 60) -> tuple[bool, str, str, float]:
        cmd_list = [self.vmrun, "-T", "ws", *args]
        cmd_str = " ".join(cmd_list)
        t0 = time.perf_counter()
        try:
            proc = subprocess.run(
                cmd_list,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            elapsed = (time.perf_counter() - t0) * 1000.0
            output = (proc.stdout or "") + (proc.stderr or "")
            return proc.returncode == 0, cmd_str, output.strip() or "OK", round(elapsed, 2)
        except Exception as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            return False, cmd_str, f"vmrun execution error: {exc}", round(elapsed, 2)

    @staticmethod
    def _tune_cloned_vmx(vmx_path: str, display_name: str, ram_mb: int) -> None:
        """Adjust memsize and displayName on a linked clone so multiple VMs fit safely within host RAM."""
        p = Path(vmx_path)
        lines = p.read_text(encoding="windows-1252", errors="replace").splitlines()
        updated: list[str] = []
        seen_mem = False
        seen_name = False
        for line in lines:
            if line.strip().startswith("memsize"):
                updated.append(f'memsize = "{ram_mb}"')
                seen_mem = True
            elif line.strip().startswith("displayName"):
                updated.append(f'displayName = "{display_name}"')
                seen_name = True
            else:
                updated.append(line)
        if not seen_mem:
            updated.append(f'memsize = "{ram_mb}"')
        if not seen_name:
            updated.append(f'displayName = "{display_name}"')
        p.write_text("\n".join(updated) + "\n", encoding="windows-1252", errors="replace")

    @staticmethod
    def _measure_vm_disk_gb(vmx_path: str) -> float:
        vm_dir = Path(vmx_path).parent
        if not vm_dir.exists():
            return 0.0
        total_bytes = sum(p.stat().st_size for p in vm_dir.glob("*.vmdk") if p.is_file())
        return round(total_bytes / (1024 * 1024 * 1024), 4)

    async def list_running_vmx(self) -> list[str]:
        if not self.vmrun_available():
            return []
        ok, _cmd, out, _ms = await asyncio.to_thread(self._run_vmrun, ["list"], 15)
        if not ok:
            return []
        return [line.strip() for line in out.splitlines() if line.strip().lower().endswith(".vmx")]

    async def list_snapshots(self, vmx_path: str) -> list[str]:
        if not self.vmrun_available() or not Path(vmx_path).exists():
            return []
        ok, _cmd, out, _ms = await asyncio.to_thread(self._run_vmrun, ["listSnapshots", vmx_path], 15)
        if not ok:
            return []
        lines = [line.strip() for line in out.splitlines() if line.strip()]
        return [l for l in lines if not l.lower().startswith("total snapshots")]

    async def create_snapshot(self, vmx_path: str, snapshot_name: str) -> DriverResult:
        if not self.vmrun_available():
            return DriverResult(False, "vmrun snapshot", "vmrun.exe not found on host", 0.0, vmx_path)
        ok, cmd_str, out, ms = await asyncio.to_thread(self._run_vmrun, ["snapshot", vmx_path, snapshot_name], 60)
        return DriverResult(ok, cmd_str, out, ms, vmx_path)

    async def get_guest_ip(self, vmx_path: str, wait: bool = False) -> str | None:
        if not self.vmrun_available() or not vmx_path or not Path(vmx_path).exists():
            return None
        args = ["getGuestIPAddress", vmx_path]
        if wait:
            args.append("-wait")
        ok, _cmd, out, _ms = await asyncio.to_thread(self._run_vmrun, args, 25 if wait else 8)
        if not ok or not out:
            return None
        ip = out.splitlines()[-1].strip()
        if ip.count(".") == 3 and not ip.lower().startswith("error"):
            return ip
        return None

    async def deploy_agent_to_guest(
        self,
        vmx_path: str,
        vm_id: str,
        guest_user: str,
        guest_password: str,
        app_port: int = 8000,
    ) -> DriverResult:
        """Push backend/app_server/main.py into a running Ubuntu VMware VM and launch uvicorn via vmrun."""
        from ..config import BASE_DIR

        if not self.vmrun_available():
            return DriverResult(False, "vmrun", "vmrun.exe not available", 0.0, vmx_path)
        if not guest_user or not guest_password:
            return DriverResult(False, "vmrun", "Guest username and password are required", 0.0, vmx_path)

        local_app = str(BASE_DIR / "backend" / "app_server" / "main.py")
        guest_dir = "/opt/vcloudheal"
        t0 = time.perf_counter()

        # 1. Create /opt/vcloudheal and copy main.py
        ok1, _, out1, _ = await asyncio.to_thread(
            self._run_vmrun,
            ["-gu", guest_user, "-gp", guest_password, "runProgramInGuest", vmx_path, "/bin/bash", "-c", f"mkdir -p {guest_dir}"],
            20,
        )
        ok2, _, out2, _ = await asyncio.to_thread(
            self._run_vmrun,
            ["-gu", guest_user, "-gp", guest_password, "copyFileFromHostToGuest", vmx_path, local_app, f"{guest_dir}/app.py"],
            20,
        )
        if not ok2:
            return DriverResult(False, "copyFileFromHostToGuest", f"{out1} | {out2}", round((time.perf_counter() - t0) * 1000.0, 2), vmx_path)

        # 2. Ensure dependencies (fastapi, uvicorn, psutil) and launch background worker
        launch_cmd = (
            f"cd {guest_dir} && "
            f"(python3 -m uvicorn app:app --version >/dev/null 2>&1 || pip3 install --break-system-packages fastapi uvicorn psutil || pip3 install fastapi uvicorn psutil) && "
            f"pkill -f 'uvicorn app:app' || true; "
            f"VCLOUDHEAL_INSTANCE_ID='{vm_id}' VCLOUDHEAL_PORT='{app_port}' "
            f"nohup python3 -m uvicorn app:app --host 0.0.0.0 --port {app_port} >/tmp/vcloudheal_app.log 2>&1 &"
        )
        ok3, cmd3, out3, _ = await asyncio.to_thread(
            self._run_vmrun,
            ["-gu", guest_user, "-gp", guest_password, "runProgramInGuest", vmx_path, "/bin/bash", "-c", launch_cmd],
            90,
        )
        guest_ip = await self.get_guest_ip(vmx_path, wait=False)
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        return DriverResult(
            ok3,
            cmd3,
            out3 or f"Deployed workload agent on {vm_id} ({guest_ip or 'IP pending'}:{app_port})",
            elapsed,
            vmx_path,
            guest_ip=guest_ip,
        )

    async def discover_local_vmx_files(self) -> list[dict]:
        """Scan configured vmware_base_dir and user's VMware Virtual Machines folder for real .vmx files."""
        search_roots = {Path(settings.vmware_base_dir), Path.home() / "Documents" / "Virtual Machines"}
        running = {p.lower() for p in await self.list_running_vmx()}
        found: list[dict] = []
        seen: set[str] = set()

        for root in search_roots:
            if not root.exists():
                continue
            for vmx in sorted(root.rglob("*.vmx")):
                resolved = str(vmx.resolve())
                if resolved.lower() in seen:
                    continue
                seen.add(resolved.lower())
                snaps = await self.list_snapshots(resolved)
                meta = self.read_vmx_metadata(resolved)
                found.append(
                    {
                        "name": vmx.stem,
                        "vmx_path": resolved,
                        "running": resolved.lower() in running,
                        "snapshots": snaps,
                        "disk_used_gb": self._measure_vm_disk_gb(resolved),
                        "guest_os": meta.get("guest_os", "ubuntu-64"),
                        "ram_mb": meta.get("memsize_mb", 0),
                        "vcpu": meta.get("numvcpus", 1),
                        "iso_path": meta.get("iso_path", ""),
                    }
                )
        return found

    @staticmethod
    def read_vmx_metadata(vmx_path: str) -> dict:
        """Read guestOS, memsize, numvcpus, and attached ISO (ide1:0.fileName) from a real .vmx file."""
        p = Path(vmx_path)
        if not p.exists():
            return {}
        info: dict = {}
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" not in line:
                continue
            k, v = [x.strip() for x in line.split("=", 1)]
            val = v.strip('"')
            if k == "guestOS":
                info["guest_os"] = val
            elif k == "memsize" and val.isdigit():
                info["memsize_mb"] = int(val)
            elif k == "numvcpus" and val.isdigit():
                info["numvcpus"] = int(val)
            elif k in {"ide1:0.fileName", "sata0:1.fileName"} and val.lower().endswith(".iso"):
                info["iso_path"] = val
        return info

    @staticmethod
    def discover_local_isos() -> list[dict]:
        """Discover real .iso images on the host (project vms/, Downloads, Documents)."""
        roots = [
            Path(settings.vmware_base_dir),
            Path.home() / "Downloads",
            Path.home() / "Documents" / "Virtual Machines",
        ]
        found: list[dict] = []
        seen: set[str] = set()
        for r in roots:
            if not r.exists():
                continue
            for iso in sorted(r.rglob("*.iso")):
                res = str(iso.resolve())
                if res.lower() in seen:
                    continue
                seen.add(res.lower())
                found.append(
                    {
                        "name": iso.name,
                        "path": res,
                        "size_gb": round(iso.stat().st_size / (1024 * 1024 * 1024), 4),
                    }
                )
        return found

    @staticmethod
    def attach_iso_to_vmx(vmx_path: str, iso_path: str) -> tuple[bool, str]:
        """Attach an .iso image to ide1:0 CD-ROM device of a .vmx file."""
        p = Path(vmx_path)
        iso = Path(iso_path)
        if not p.exists():
            return False, f".vmx not found: {vmx_path}"
        if not iso.exists():
            return False, f".iso not found: {iso_path}"
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        updates = {
            "ide1:0.present": '"TRUE"',
            "ide1:0.deviceType": '"cdrom-image"',
            "ide1:0.fileName": f'"{iso.resolve()}"',
            "ide1:0.startConnected": '"TRUE"',
        }
        remaining = dict(updates)
        out: list[str] = []
        for line in lines:
            key = line.split("=", 1)[0].strip() if "=" in line else ""
            if key in remaining:
                out.append(f"{key} = {remaining.pop(key)}")
            else:
                out.append(line)
        for k, v in remaining.items():
            out.append(f"{k} = {v}")
        p.write_text("\n".join(out) + "\n", encoding="utf-8")
        return True, f"Attached {iso.name} to {p.name}"

    async def create_vm_from_iso(
        self,
        vm_id: str,
        iso_path: str,
        ram_mb: int = 1536,
        disk_gb: int = 20,
        vcpu: int = 2,
    ) -> DriverResult:
        """Create a brand-new VMware Workstation Pro VM (.vmx + virtual .vmdk) with a bootable .iso attached."""
        iso = Path(iso_path)
        if not iso.exists():
            return DriverResult(False, "create_vm_from_iso", f"ISO file not found: {iso_path}", 0.0)

        vm_dir = Path(settings.vmware_base_dir) / vm_id
        vm_dir.mkdir(parents=True, exist_ok=True)
        vmx_path = vm_dir / f"{vm_id}.vmx"
        vmdk_path = vm_dir / f"{vm_id}.vmdk"

        t0 = time.perf_counter()
        vdisk_mgr = str(Path(self.vmrun).parent / "vmware-vdiskmanager.exe") if self.vmrun else ""
        if vdisk_mgr and Path(vdisk_mgr).exists() and not vmdk_path.exists():
            proc = await asyncio.to_thread(
                subprocess.run,
                [vdisk_mgr, "-c", "-s", f"{disk_gb}GB", "-a", "lsilogic", "-t", "0", str(vmdk_path)],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if proc.returncode != 0:
                ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return DriverResult(False, f"vmware-vdiskmanager -c {vmdk_path}", proc.stderr or proc.stdout, ms)
        elif not vmdk_path.exists():
            vmdk_path.write_text(f"# Virtual disk descriptor placeholder for {vm_id} ({disk_gb}GB)\n", encoding="utf-8")

        vmx_content = "\n".join(
            [
                '.encoding = "UTF-8"',
                'config.version = "8"',
                'virtualHW.version = "21"',
                f'displayName = "{vm_id}"',
                'guestOS = "ubuntu-64"',
                f'numvcpus = "{vcpu}"',
                f'memsize = "{ram_mb}"',
                'scsi0.present = "TRUE"',
                'scsi0.virtualDev = "lsilogic"',
                'scsi0:0.present = "TRUE"',
                f'scsi0:0.fileName = "{vmdk_path.name}"',
                'ide1:0.present = "TRUE"',
                'ide1:0.deviceType = "cdrom-image"',
                f'ide1:0.fileName = "{iso.resolve()}"',
                'ide1:0.startConnected = "TRUE"',
                'ethernet0.present = "TRUE"',
                'ethernet0.connectionType = "nat"',
                'ethernet0.virtualDev = "e1000"',
                'ethernet0.addressType = "generated"',
                'powerType.powerOff = "soft"',
                'powerType.powerOn = "soft"',
                'powerType.reset = "soft"',
                'msg.autoAnswer = "TRUE"',
                "",
            ]
        )
        vmx_path.write_text(vmx_content, encoding="utf-8")
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return DriverResult(
            True,
            f"create_vm_from_iso({vm_id}, iso={iso.name})",
            f"Created VMware VM {vmx_path} with {disk_gb}GB VMDK and bootable ISO {iso.name}",
            ms,
            str(vmx_path),
            disk_used_gb=self._measure_vm_disk_gb(str(vmx_path)),
        )

    async def get_readiness_status(self) -> dict:
        """Inspect real VMware Workstation Pro readiness without assuming static paths."""
        vmrun_ok = self.vmrun_available()
        golden_exists = bool(settings.golden_vmx_path and Path(settings.golden_vmx_path).exists())
        golden_snaps = await self.list_snapshots(settings.golden_vmx_path) if golden_exists else []
        snap_exists = settings.golden_snapshot_name in golden_snaps
        running_vms = await self.list_running_vmx() if vmrun_ok else []
        return {
            "mode": settings.mode,
            "vmrun_installed": vmrun_ok,
            "vmrun_path": settings.vmrun_path,
            "vmware_base_dir": settings.vmware_base_dir,
            "golden_vmx_path": settings.golden_vmx_path,
            "golden_vmx_exists": golden_exists,
            "golden_snapshot_name": settings.golden_snapshot_name,
            "golden_snapshot_exists": snap_exists,
            "available_snapshots": golden_snaps,
            "running_vmware_vms": running_vms,
            "vmware_ready_for_live": vmrun_ok and golden_exists and snap_exists,
        }

    def vmware_gui_exe(self) -> Path | None:
        """Locate the VMware Workstation GUI binary (vmware.exe / vmware) alongside vmrun."""
        candidates: list[Path] = []
        if self.vmrun:
            vmrun_dir = Path(self.vmrun).parent
            candidates.extend([vmrun_dir / "vmware.exe", vmrun_dir / "vmware"])
        for c in candidates:
            if c.exists():
                return c
        return None

    async def open_gui(self, vm_id: str, vmx_path: str | None = None) -> DriverResult:
        """Open or attach a visible VMware Workstation Pro console window for a running or stopped VM."""
        target_vmx = vmx_path or str(Path(settings.vmware_base_dir) / vm_id / f"{vm_id}.vmx")
        vmx_file = Path(target_vmx)
        if not vmx_file.exists():
            return DriverResult(False, f'open_gui "{target_vmx}"', f"VMX file not found: {target_vmx}", 0.0, target_vmx)

        t0 = time.perf_counter()
        resolved_vmx = str(vmx_file.resolve())
        running = {p.lower() for p in await self.list_running_vmx()}
        already_running = resolved_vmx.lower() in running
        cmd_parts: list[str] = []
        out_parts: list[str] = []

        if not already_running and self.vmrun_available():
            ok, cmd_str, out, _ms = await asyncio.to_thread(self._run_vmrun, ["start", resolved_vmx, "gui"], 60)
            cmd_parts.append(cmd_str)
            out_parts.append(out)
            if not ok:
                elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
                return DriverResult(False, " ; ".join(cmd_parts), " ; ".join(out_parts), elapsed, resolved_vmx)

        gui_exe = self.vmware_gui_exe()
        if gui_exe is None:
            elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
            if not already_running and cmd_parts:
                return DriverResult(True, " ; ".join(cmd_parts), "Started VM via vmrun gui", elapsed, resolved_vmx)
            return DriverResult(False, f'open_gui "{resolved_vmx}"', "VMware Workstation GUI executable (vmware.exe) not found next to vmrun.exe", elapsed, resolved_vmx)

        try:
            subprocess.Popen(
                [str(gui_exe), resolved_vmx],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            cmd_parts.append(f'"{gui_exe}" "{resolved_vmx}"')
            out_parts.append(f"Attached VMware Workstation GUI tab for {vm_id}" if already_running else f"Started & opened VMware Workstation GUI for {vm_id}")
            elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
            return DriverResult(True, " ; ".join(cmd_parts), " | ".join(p for p in out_parts if p), elapsed, resolved_vmx)
        except Exception as exc:
            elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
            return DriverResult(False, f'"{gui_exe}" "{resolved_vmx}"', f"Failed to launch VMware GUI: {exc}", elapsed, resolved_vmx)

    async def start_vm(
        self, vm_id: str, vmx_path: str | None = None, listen_port: int | None = None, gui: bool = False
    ) -> DriverResult:
        target_vmx = vmx_path or str(Path(settings.vmware_base_dir) / vm_id / f"{vm_id}.vmx")
        ui_flag = "gui" if gui else "nogui"
        cmd_preview = f'vmrun -T ws start "{target_vmx}" {ui_flag}'
        if self._is_vmware_live():
            ok, cmd_str, out, ms = await asyncio.to_thread(self._run_vmrun, ["start", target_vmx, ui_flag])
            if ok and gui:
                gui_exe = self.vmware_gui_exe()
                if gui_exe is not None:
                    try:
                        subprocess.Popen(
                            [str(gui_exe), str(Path(target_vmx).resolve())],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    except Exception:
                        pass
            guest_ip = await self.get_guest_ip(target_vmx, wait=True) if ok else None
            return DriverResult(ok, cmd_str, out, ms, target_vmx, guest_ip=guest_ip)
        if self._is_local_runtime() and vm_id.startswith(("VM-APP", "AWS-BURST")):
            ok, pid, port, msg, ms = await local_runtime.spawn_worker(vm_id, port=listen_port)
            return DriverResult(
                ok,
                f"uvicorn backend.app_server.main:app --port {port}",
                msg,
                ms,
                target_vmx,
                pid=pid,
                listen_port=port,
            )
        t0 = time.perf_counter()
        await asyncio.sleep(0.05)
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return DriverResult(True, cmd_preview, f"Started {vm_id} (simulation mode)", ms, target_vmx)

    async def stop_vm(self, vm_id: str, vmx_path: str | None = None, hard: bool = False) -> DriverResult:
        target_vmx = vmx_path or str(Path(settings.vmware_base_dir) / vm_id / f"{vm_id}.vmx")
        stop_mode = "hard" if hard else "soft"
        cmd_preview = f'vmrun -T ws stop "{target_vmx}" {stop_mode}'
        if self._is_vmware_live():
            ok, cmd_str, out, ms = await asyncio.to_thread(self._run_vmrun, ["stop", target_vmx, stop_mode])
            return DriverResult(ok, cmd_str, out, ms, target_vmx)
        if self._is_local_runtime() and vm_id.startswith(("VM-APP", "AWS-BURST")):
            ok, msg, ms = await local_runtime.stop_worker(vm_id, hard=hard)
            return DriverResult(ok, f"stop_process({vm_id}, {stop_mode})", msg, ms, target_vmx)
        t0 = time.perf_counter()
        await asyncio.sleep(0.03)
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return DriverResult(True, cmd_preview, f"Stopped {vm_id} ({stop_mode}, simulation mode)", ms, target_vmx)

    async def restart_service_in_guest(
        self, vm_id: str, vmx_path: str | None = None, listen_port: int | None = None
    ) -> DriverResult:
        target_vmx = vmx_path or str(Path(settings.vmware_base_dir) / vm_id / f"{vm_id}.vmx")
        cmd_preview = f'vmrun -T ws reset "{target_vmx}" hard'
        if self._is_vmware_live():
            # Credential-free in-place power cycle. The guest's systemd unit is enabled with
            # Restart=always, so bouncing the VM cleanly restores the workload without the
            # orchestrator ever holding guest credentials.
            ok, cmd_str, out, ms = await asyncio.to_thread(self._run_vmrun, ["reset", target_vmx, "hard"], 90)
            if not ok:
                _stop_ok, s_cmd, s_out, s_ms = await asyncio.to_thread(
                    self._run_vmrun, ["stop", target_vmx, "hard"], 120
                )
                start_ok, st_cmd, st_out, st_ms = await asyncio.to_thread(
                    self._run_vmrun, ["start", target_vmx, "nogui"], 120
                )
                cmd_str = f"{s_cmd} ; {st_cmd}"
                out = f"{s_out} ; {st_out}"
                ok = start_ok
                ms = round(s_ms + st_ms, 2)
            return DriverResult(ok, cmd_str, out, ms, target_vmx)

        if self._is_local_runtime() and vm_id.startswith(("VM-APP", "AWS-BURST")):
            port = listen_port or local_runtime.get_port(vm_id)
            host = local_runtime.node_host(vm_id)
            t0 = time.perf_counter()
            if port and local_runtime.is_alive(vm_id):
                try:
                    async with httpx.AsyncClient(timeout=2.0) as client:
                        r = await client.post(f"http://{host}:{port}/api/crash?healthy=true")
                        if r.status_code == 200:
                            ms = round((time.perf_counter() - t0) * 1000.0, 2)
                            return DriverResult(
                                True,
                                f"POST http://{host}:{port}/api/crash?healthy=true",
                                f"Restarted & restored health on live worker {vm_id} ({host}:{port})",
                                ms,
                                target_vmx,
                                pid=local_runtime.get_pid(vm_id),
                                listen_port=port,
                            )
                except Exception:
                    pass
            ok, pid, new_port, msg, ms = await local_runtime.spawn_worker(vm_id, port=port)
            return DriverResult(ok, f"respawn_worker({vm_id}, port={new_port})", msg, ms, target_vmx, pid=pid, listen_port=new_port)

        t0 = time.perf_counter()
        await asyncio.sleep(0.03)
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return DriverResult(True, cmd_preview, f"Restarted service inside {vm_id} (simulation mode)", ms, target_vmx)

    async def create_linked_clone(self, clone_vm_id: str, source_vmx: str | None = None, snapshot_name: str | None = None) -> DriverResult:
        """Create a Copy-on-Write linked clone from the protected golden base snapshot."""
        dest_vmx = str(Path(settings.vmware_base_dir) / clone_vm_id / f"{clone_vm_id}.vmx")
        golden_vmx = source_vmx or settings.golden_vmx_path
        snap = snapshot_name or settings.golden_snapshot_name
        cmd_preview = (
            f'vmrun -T ws clone "{golden_vmx}" "{dest_vmx}" linked '
            f'-snapshot="{snap}" -cloneName="{clone_vm_id}"'
        )
        if self._is_vmware_live():
            Path(dest_vmx).parent.mkdir(parents=True, exist_ok=True)
            ok, cmd_str, out, ms = await asyncio.to_thread(
                self._run_vmrun,
                ["clone", golden_vmx, dest_vmx, "linked", f"-snapshot={snap}", f"-cloneName={clone_vm_id}"],
                90,
            )
            if ok and Path(dest_vmx).exists():
                await asyncio.to_thread(_assign_clone_identity, dest_vmx, clone_vm_id)
                self._tune_cloned_vmx(dest_vmx, clone_vm_id, settings.clone_ram_mb)
            measured_gb = self._measure_vm_disk_gb(dest_vmx) if ok else 0.0
            return DriverResult(ok, cmd_str, out, ms, dest_vmx, disk_used_gb=measured_gb)

        if self._is_local_runtime():
            t0 = time.perf_counter()
            inst_dir, delta_gb = await asyncio.to_thread(local_runtime.clone_workspace, clone_vm_id)
            port = local_runtime.get_port(clone_vm_id)
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return DriverResult(
                True,
                f"cow_hardlink_clone({clone_vm_id} -> {inst_dir})",
                f"Created real CoW workspace {inst_dir} (port :{port}, {delta_gb} GB)",
                ms,
                str(inst_dir / "instance.json"),
                disk_used_gb=delta_gb,
                listen_port=port,
            )

        t0 = time.perf_counter()
        await asyncio.sleep(0.05)
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return DriverResult(
            True,
            cmd_preview,
            f"CoW linked clone {clone_vm_id} created from {snap} (simulation mode)",
            ms,
            dest_vmx,
            disk_used_gb=0.0,
        )

    async def delete_vm(self, vm_id: str, vmx_path: str | None = None) -> DriverResult:
        target_vmx = vmx_path or str(Path(settings.vmware_base_dir) / vm_id / f"{vm_id}.vmx")
        cmd_preview = f'vmrun -T ws deleteVM "{target_vmx}"'
        if self._is_vmware_live():
            ok, cmd_str, out, ms = await asyncio.to_thread(self._run_vmrun, ["deleteVM", target_vmx])
            return DriverResult(ok, cmd_str, out, ms, target_vmx)
        if self._is_local_runtime() and vm_id.startswith(("VM-APP", "AWS-BURST")):
            ok, msg, ms = await local_runtime.delete_workspace(vm_id)
            return DriverResult(ok, f"delete_workspace({vm_id})", msg, ms, target_vmx)
        t0 = time.perf_counter()
        await asyncio.sleep(0.03)
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return DriverResult(True, cmd_preview, f"Deleted {vm_id} (simulation mode)", ms, target_vmx)


vmware_driver = VMwareDriver()
