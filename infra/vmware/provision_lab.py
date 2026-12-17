#!/usr/bin/env python3
"""Provision the real VMware Workstation Pro lab for V-CloudHeal (Layer 7).

This tool turns the imported Ubuntu 22.04 cloud appliance in ``vms/VM-APP-GOLDEN``
into the protected Golden Base Image (``golden-base-v1``) and materialises the
real Application-tier guests (VM-APP-01 / VM-APP-02 / auto-scaled replicas) as
Copy-on-Write linked clones driven by ``vmrun``.

Guest identity is derived from the VMware static MAC address: the last octet of
the *designed* three-tier address (``APP_IP_PREFIX`` + octet) is encoded into the
NIC, and a tiny systemd unit inside the guest turns that octet back into a real
static IP + instance id on every boot.  That keeps every runtime linked clone
uniquely addressable without hardcoding per-VM images or handing the orchestrator
any guest credentials it does not need.

Subcommands:
  seed     Build the cloud-init NoCloud seed ISO (cidata) from the real repo code
  golden   Boot VM-APP-GOLDEN, wait for the workload app, snapshot golden-base-v1
  clones   (Re)create the linked clones VM-APP-01 / VM-APP-02 and power them on
  status   Report vmrun readiness, running VMs and snapshots
  up       seed + golden + clones  (full pipeline)
"""

from __future__ import annotations

import argparse
import base64
import io
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

VMS_DIR = Path(os.getenv("VMWARE_BASE_DIR", str(REPO_ROOT / "vms")))
GOLDEN_ID = "VM-APP-GOLDEN"
GOLDEN_DIR = VMS_DIR / GOLDEN_ID
GOLDEN_VMX = Path(os.getenv("GOLDEN_VMX_PATH", str(GOLDEN_DIR / f"{GOLDEN_ID}.vmx")))
SEED_ISO = GOLDEN_DIR / "vcloudheal-seed.iso"

SNAPSHOT_NAME = os.getenv("GOLDEN_SNAPSHOT_NAME", "golden-base-v1")
GUEST_USER = os.getenv("VM_GUEST_USER", "ubuntu")
GUEST_PASSWORD = os.getenv("VM_GUEST_PASSWORD", "ubuntu")

APP_PORT = int(os.getenv("APP_PORT", "8000"))
APP_IP_PREFIX = os.getenv("APP_IP_PREFIX", "")
APP_IP_START_OCTET = int(os.getenv("APP_IP_START_OCTET", "20"))
DB_IP = os.getenv("DB_IP", "")
DB_PORT = int(os.getenv("DB_PORT", "5432"))

APP_FILES = [
    ("backend/__init__.py", REPO_ROOT / "backend" / "__init__.py"),
    ("backend/app_server/__init__.py", REPO_ROOT / "backend" / "app_server" / "__init__.py"),
    ("backend/app_server/main.py", REPO_ROOT / "backend" / "app_server" / "main.py"),
]

VMNET_ALIAS = "VMware Network Adapter VMnet8"


# --------------------------------------------------------------------------- #
# Host helpers
# --------------------------------------------------------------------------- #
def _powershell(script: str) -> str:
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        check=False,
    )
    return (proc.stdout or "").strip()


def vmrun_path() -> str:
    env_path = os.getenv("VMRUN_PATH", "").strip()
    if env_path and Path(env_path).exists():
        return env_path
    for cand in (
        Path(r"C:\Program Files (x86)\VMware\VMware Workstation\vmrun.exe"),
        Path(r"C:\Program Files\VMware\VMware Workstation\vmrun.exe"),
    ):
        if cand.exists():
            return str(cand)
    found = _powershell("(Get-Command vmrun -ErrorAction SilentlyContinue).Source")
    if found:
        return found.splitlines()[0].strip()
    raise SystemExit("vmrun.exe not found. Install VMware Workstation Pro or set VMRUN_PATH.")


def detect_prefix() -> str:
    """Detect the real host-only/NAT VMware subnet used to reach the guests."""
    if APP_IP_PREFIX:
        return APP_IP_PREFIX
    raw = _powershell(
        f"(Get-NetIPAddress -AddressFamily IPv4 -InterfaceAlias '{VMNET_ALIAS}' "
        "-ErrorAction SilentlyContinue).IPAddress"
    )
    for line in raw.splitlines():
        line = line.strip()
        if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", line):
            return line.rsplit(".", 1)[0] + "."
    raw = _powershell(
        "(Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.InterfaceAlias -like '*VMnet*' } "
        "| Select-Object -First 1).IPAddress"
    )
    for line in raw.splitlines():
        line = line.strip()
        if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", line):
            return line.rsplit(".", 1)[0] + "."
    raise SystemExit("Could not detect a VMware VMnet subnet; set APP_IP_PREFIX explicitly.")


def run_vmrun(args: list[str], timeout: int = 120, vmrun: str | None = None) -> tuple[bool, str]:
    exe = vmrun or vmrun_path()
    cmd = [exe, "-T", "ws", *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return False, f"timeout after {timeout}s: {' '.join(cmd)}"
    out = ((proc.stdout or "") + (proc.stderr or "")).strip() or "OK"
    return proc.returncode == 0, out


def running_vmx(vmrun: str | None = None) -> set[str]:
    ok, out = run_vmrun(["list"], timeout=20, vmrun=vmrun)
    if not ok:
        return set()
    return {ln.strip().lower() for ln in out.splitlines() if ln.strip().lower().endswith(".vmx")}


def http_get(url: str, timeout: float = 2.0) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 - lab tool
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except Exception:
        return 0, ""


# --------------------------------------------------------------------------- #
# Guest bootstrap payload (executed by cloud-init on the Golden Base first boot)
# --------------------------------------------------------------------------- #
NETID_SCRIPT = """#!/bin/sh
# Derive this VM's deterministic three-tier identity from its VMware static MAC.
# The last MAC octet carries the designed host octet (e.g. 00:50:56:3f:00:15 -> .21).
set -eu
NET_PREFIX="__NET_PREFIX__"
DB_TIER="__DB_TIER__"

IFACE=$(ip -o link show | awk -F': ' '$3 ~ /00:50:56/ {print $2; exit}')
[ -n "${IFACE:-}" ] || exit 0
MAC=$(cat "/sys/class/net/${IFACE}/address")
LAST=$(printf '%d' "0x$(echo "${MAC}" | awk -F: '{print $NF}')")

ip link set "${IFACE}" up
ip addr replace "${NET_PREFIX}.${LAST}/24" dev "${IFACE}"

install -d -m 0755 /etc/vcloudheal
cat > /etc/vcloudheal/app.env <<ENV
VCLOUDHEAL_INSTANCE_ID=VM-APP-$(printf '%02d' "${LAST}")
VCLOUDHEAL_PORT=__APP_PORT__
VCLOUDHEAL_DB_TIER=${DB_TIER}
VCLOUDHEAL_VCPU=2
VCLOUDHEAL_RAM_MB=1024
ENV

hostnamectl set-hostname "vcloudheal-${LAST}" 2>/dev/null || hostname "vcloudheal-${LAST}" || true
"""

NETID_UNIT = """[Unit]
Description=V-CloudHeal node identity (MAC-derived static IP + instance id)
After=network.target
Before=vcloudheal-app.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/vcloudheal-netid

[Install]
WantedBy=multi-user.target
"""

APP_UNIT = """[Unit]
Description=V-CloudHeal FastAPI Application Node (Layer 3)
After=network.target vcloudheal-netid.service
Wants=vcloudheal-netid.service

[Service]
WorkingDirectory=/opt/vcloudheal
EnvironmentFile=-/etc/vcloudheal/app.env
ExecStart=/opt/vcloudheal/venv/bin/uvicorn backend.app_server.main:app --host 0.0.0.0 --port __APP_PORT__
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
"""

BOOTSTRAP_SCRIPT = """#!/bin/bash
# Golden Base Image bootstrap - runs once, on the first boot of VM-APP-GOLDEN.
set -euxo pipefail

python3 -m venv /opt/vcloudheal/venv
/opt/vcloudheal/venv/bin/pip install --no-cache-dir --upgrade pip
/opt/vcloudheal/venv/bin/pip install --no-cache-dir fastapi uvicorn psutil

install -d -m 0755 /opt/vcloudheal/backend/app_server
touch /opt/vcloudheal/backend/__init__.py /opt/vcloudheal/backend/app_server/__init__.py

systemctl daemon-reload
systemctl enable vcloudheal-netid.service vcloudheal-app.service
echo "V-CloudHeal golden base bootstrap complete" > /var/log/vcloudheal-bootstrap.done
"""


def _user_data(prefix: str) -> str:
    db_tier = f"postgres-{DB_IP}:{DB_PORT}" if DB_IP else "sqlite-local"
    netid = (
        NETID_SCRIPT.replace("__NET_PREFIX__", prefix.rstrip("."))
        .replace("__APP_PORT__", str(APP_PORT))
        .replace("__DB_TIER__", db_tier)
    )

    def b64(text: str) -> str:
        return base64.b64encode(text.encode("utf-8")).decode("ascii")

    lines = [
        "#cloud-config",
        "hostname: vcloudheal-golden",
        "manage_etc_hosts: true",
        f"password: '{GUEST_PASSWORD}'",
        "chpasswd:",
        "  expire: false",
        "ssh_pwauth: true",
        "package_update: true",
        "packages:",
        "  - python3-venv",
        "  - python3-pip",
        "  - curl",
        "  - open-vm-tools",
        "write_files:",
        "  - path: /usr/local/sbin/vcloudheal-netid",
        "    permissions: '0755'",
        "    encoding: b64",
        f"    content: {b64(netid)}",
        "  - path: /etc/systemd/system/vcloudheal-netid.service",
        "    permissions: '0644'",
        "    encoding: b64",
        f"    content: {b64(NETID_UNIT)}",
        "  - path: /etc/systemd/system/vcloudheal-app.service",
        "    permissions: '0644'",
        "    encoding: b64",
        f"    content: {b64(APP_UNIT.replace('__APP_PORT__', str(APP_PORT)))}",
        "  - path: /usr/local/sbin/vcloudheal-bootstrap",
        "    permissions: '0755'",
        "    encoding: b64",
        f"    content: {b64(BOOTSTRAP_SCRIPT)}",
    ]

    for rel, src in APP_FILES:
        if not src.exists():
            raise SystemExit(f"Missing application source file: {src}")
        lines += [
            f"  - path: /opt/vcloudheal/{rel}",
            "    permissions: '0644'",
            "    encoding: b64",
            f"    content: {b64(src.read_text(encoding='utf-8'))}",
        ]

    lines += [
        "runcmd:",
        "  - [ systemctl, daemon-reload ]",
        "  - [ /usr/local/sbin/vcloudheal-bootstrap ]",
        "  - [ systemctl, enable, --now, vcloudheal-netid.service ]",
        "  - [ systemctl, enable, --now, vcloudheal-app.service ]",
        "",
    ]
    return "\n".join(lines)


META_DATA = "instance-id: vcloudheal-golden-001\nlocal-hostname: vcloudheal-golden\n"


def build_seed_iso(prefix: str) -> Path:
    """Write a NoCloud 'cidata' ISO1540 volume with user-data/meta-data."""
    try:
        import pycdlib
    except ImportError as exc:  # pragma: no cover
        raise SystemExit("pycdlib is required to build the seed ISO: pip install pycdlib") from exc

    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    if SEED_ISO.exists():
        SEED_ISO.unlink()

    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, joliet=3, vol_ident="cidata", sys_ident="LINUX", app_ident_str="VCLOUDHEAL")
    for name, iso_name, joliet_name, payload in (
        ("user-data", "/USER_DAT.;1", "/user-data", _user_data(prefix)),
        ("meta-data", "/META_DAT.;1", "/meta-data", META_DATA),
    ):
        data = payload.encode("utf-8")
        iso.add_fp(io.BytesIO(data), len(data), iso_path=iso_name, joliet_path=joliet_name)
        del name
    iso.write(str(SEED_ISO))
    iso.close()
    return SEED_ISO


# --------------------------------------------------------------------------- #
# VMX patching
# --------------------------------------------------------------------------- #
def _unquote(raw: str) -> str:
    raw = raw.strip()
    while len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {'"', "'"}:
        raw = raw[1:-1]
    return raw


def _set_vmx(path: Path, updates: dict[str, str], remove: tuple[str, ...] = ()) -> None:
    """Merge key/value pairs into a .vmx file, matching keys case-insensitively.

    ovftool writes lowercase keys (``displayname``, ``guestos``) while VMware's
    canonical spelling is ``displayName``/``guestOS``; collapsing on the lowercase
    form keeps the resulting configuration free of duplicate entries.
    """
    values: dict[str, str] = {}
    written_key: dict[str, str] = {}
    order: list[str] = []

    def _put(key: str, value: str) -> None:
        low = key.lower()
        if low not in values:
            order.append(low)
        values[low] = value
        written_key[low] = key

    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            key, raw = line.split("=", 1)
            _put(key.strip(), _unquote(raw))
    for key, value in updates.items():
        _put(key, value)
    for key in remove:
        low = key.lower()
        values.pop(low, None)
        written_key.pop(low, None)
        order = [k for k in order if k != low]

    # VMware expects the encoding declaration on the first line.
    ordered = sorted(
        order,
        key=lambda k: (k != ".encoding", k != "displayname", k != "guestos", order.index(k)),
    )
    path.write_text(
        "\n".join(f'{written_key[k]} = "{values[k]}"' for k in ordered) + "\n",
        encoding="utf-8",
    )


def mac_for_octet(octet: int, fourth: str = "3f") -> str:
    return f"00:50:56:{fourth}:00:{octet:02x}"


def patch_vmx(path: Path, vm_id: str, octet: int, seed_iso: Path | None, connect_seed: bool = False) -> None:
    """Apply the deterministic V-CloudHeal VM identity (NAT NIC + static MAC + identity octet)."""
    updates = {
        "displayName": vm_id,
        "guestOS": "ubuntu-64",
        "memsize": os.getenv("VM_MEM_MB", "1024"),
        "numvcpus": os.getenv("VM_VCPU", "2"),
        "ethernet0.present": "TRUE",
        "ethernet0.virtualDev": "vmxnet3",
        "ethernet0.connectionType": os.getenv("VM_NET_TYPE", "nat"),
        "ethernet0.startConnected": "TRUE",
        "ethernet0.addressType": "static",
        "ethernet0.address": mac_for_octet(octet),
        "ethernet0.wakeonpcktrcv": "true",
        "msg.autoAnswer": "TRUE",
        "nvram": f"{vm_id}.nvram",
    }
    if seed_iso is not None:
        updates |= {
            "ide1:0.present": "TRUE",
            "ide1:0.deviceType": "cdrom-image",
            "ide1:0.fileName": str(seed_iso),
            "ide1:0.startConnected": "TRUE" if connect_seed else "FALSE",
            "ide1:0.autodetect": "FALSE",
            "ide1:0.exclusive": "FALSE",
        }
    _set_vmx(
        path,
        updates,
        remove=("ide1:0.clientDevice", "ide1:0.allowguestconnectioncontrol"),
    )


def prepare_golden(prefix: str, seed_iso: Path) -> None:
    if not GOLDEN_VMX.exists():
        raise SystemExit(f"Golden appliance not found: {GOLDEN_VMX}")
    patch_vmx(GOLDEN_VMX, GOLDEN_ID, APP_IP_START_OCTET, seed_iso, connect_seed=True)
    print(f"[golden] patched {GOLDEN_VMX} (NAT, static MAC -> {prefix}{APP_IP_START_OCTET})")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_seed(args) -> int:
    prefix = detect_prefix()
    iso = build_seed_iso(prefix)
    print(f"[seed] wrote {iso} (cidata) for subnet {prefix}0/24")
    return 0


def cmd_status(args) -> int:
    vmrun = vmrun_path()
    print(f"vmrun         : {vmrun}")
    print(f"vms dir       : {VMS_DIR}")
    print(f"golden vmx    : {GOLDEN_VMX} exists={GOLDEN_VMX.exists()}")
    print(f"seed iso      : {SEED_ISO} exists={SEED_ISO.exists()}")
    ok, snaps = run_vmrun(["listSnapshots", str(GOLDEN_VMX)], timeout=30, vmrun=vmrun) if GOLDEN_VMX.exists() else (False, "")
    print(f"snapshots     : {snaps if ok else 'n/a'}")
    print(f"running VMs   : {sorted(running_vmx(vmrun)) or 'none'}")
    for vm_id, octet in (("VM-APP-01", APP_IP_START_OCTET + 1), ("VM-APP-02", APP_IP_START_OCTET + 2)):
        vmx = VMS_DIR / vm_id / f"{vm_id}.vmx"
        url = f"http://{detect_prefix()}{octet}:{APP_PORT}/health"
        code, body = http_get(url)
        print(f"{vm_id:<11} : vmx={vmx.exists()} health={code} {body[:60]}")
    return 0


def _wait_running(vmx: Path, vmrun: str, timeout_s: int = 60) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if str(vmx).lower() in running_vmx(vmrun):
            return True
        time.sleep(2)
    return False


def _wait_health(url: str, timeout_s: int, vmrun: str, vmx: Path, label: str) -> bool:
    deadline = time.time() + timeout_s
    last = ""
    while time.time() < deadline:
        code, body = http_get(url)
        if code == 200:
            print(f"[{label}] healthy at {url} after {int(timeout_s - (deadline - time.time()))}s -> {body[:80]}")
            return True
        last = f"HTTP {code}"
        time.sleep(5)
    ok, diag = run_vmrun(
        ["-gu", GUEST_USER, "-gp", GUEST_PASSWORD, "runProgramInGuest", str(vmx),
         "/bin/systemctl", "is-active", "vcloudheal-app"],
        timeout=40, vmrun=vmrun,
    )
    print(f"[{label}] not healthy ({last}). guest vcloudheal-app is-active -> {diag}")
    return False


def cmd_golden(args) -> int:
    vmrun = vmrun_path()
    prefix = detect_prefix()
    iso = build_seed_iso(prefix) if args.rebuild_seed or not SEED_ISO.exists() else SEED_ISO
    prepare_golden(prefix, iso)

    if str(GOLDEN_VMX).lower() in running_vmx(vmrun):
        print("[golden] already running; stopping to take a clean snapshot")
        run_vmrun(["stop", str(GOLDEN_VMX), "hard"], timeout=90, vmrun=vmrun)
        time.sleep(3)

    print(f"[golden] starting {GOLDEN_VMX} (headless, cloud-init provisioning)")
    ok, out = run_vmrun(["start", str(GOLDEN_VMX), "nogui"], timeout=120, vmrun=vmrun)
    print(f"[golden] start -> {out}")
    if not ok:
        return 1
    if not _wait_running(GOLDEN_VMX, vmrun, 60):
        print("[golden] vmrun does not report the VM as running")
        return 1

    url = f"http://{prefix}{APP_IP_START_OCTET}:{APP_PORT}/health"
    if not _wait_health(url, args.boot_timeout, vmrun, GOLDEN_VMX, "golden"):
        print("[golden] bootstrapping did not complete; inspect the guest with runProgramInGuest")
        return 1

    run_vmrun(["-gu", GUEST_USER, "-gp", GUEST_PASSWORD, "runProgramInGuest", str(GOLDEN_VMX),
               "/usr/bin/systemctl", "stop", "vcloudheal-app"], timeout=60, vmrun=vmrun)
    print("[golden] powering off to freeze the base image")
    run_vmrun(["stop", str(GOLDEN_VMX), "hard"], timeout=120, vmrun=vmrun)
    time.sleep(5)

    ok, snaps = run_vmrun(["listSnapshots", str(GOLDEN_VMX)], timeout=30, vmrun=vmrun)
    if ok and SNAPSHOT_NAME in snaps:
        run_vmrun(["deleteSnapshot", str(GOLDEN_VMX), SNAPSHOT_NAME], timeout=60, vmrun=vmrun)
    ok, out = run_vmrun(["snapshot", str(GOLDEN_VMX), SNAPSHOT_NAME], timeout=180, vmrun=vmrun)
    print(f"[golden] snapshot {SNAPSHOT_NAME} -> {out}")
    return 0 if ok else 1


def cmd_clones(args) -> int:
    vmrun = vmrun_path()
    prefix = detect_prefix()
    ok, snaps = run_vmrun(["listSnapshots", str(GOLDEN_VMX)], timeout=30, vmrun=vmrun)
    if not ok or SNAPSHOT_NAME not in snaps:
        raise SystemExit(f"Golden snapshot '{SNAPSHOT_NAME}' missing. Run: provision_lab.py golden")

    if str(GOLDEN_VMX).lower() in running_vmx(vmrun):
        run_vmrun(["stop", str(GOLDEN_VMX), "hard"], timeout=120, vmrun=vmrun)
        time.sleep(3)

    for vm_id, octet in (("VM-APP-01", APP_IP_START_OCTET + 1), ("VM-APP-02", APP_IP_START_OCTET + 2)):
        dest_dir = VMS_DIR / vm_id
        dest_vmx = dest_dir / f"{vm_id}.vmx"
        if dest_vmx.exists():
            if str(dest_vmx).lower() in running_vmx(vmrun):
                print(f"[clones] {vm_id} already running - skipping")
                continue
            if not args.force:
                patch_vmx(dest_vmx, vm_id, octet, SEED_ISO)
                run_vmrun(["start", str(dest_vmx), "nogui"], timeout=120, vmrun=vmrun)
                print(f"[clones] {vm_id} exists; started")
                continue
            run_vmrun(["deleteVM", str(dest_vmx)], timeout=120, vmrun=vmrun)
            time.sleep(2)

        dest_dir.mkdir(parents=True, exist_ok=True)
        ok, out = run_vmrun(
            ["clone", str(GOLDEN_VMX), str(dest_vmx), "linked",
             f"-snapshot={SNAPSHOT_NAME}", f"-cloneName={vm_id}"],
            timeout=300, vmrun=vmrun,
        )
        print(f"[clones] linked clone {vm_id} -> {out}")
        if not ok or not dest_vmx.exists():
            print(f"[clones] clone failed for {vm_id}")
            continue

        patch_vmx(dest_vmx, vm_id, octet, SEED_ISO)
        run_vmrun(["start", str(dest_vmx), "nogui"], timeout=180, vmrun=vmrun)

    for vm_id, octet in (("VM-APP-01", APP_IP_START_OCTET + 1), ("VM-APP-02", APP_IP_START_OCTET + 2)):
        vmx = VMS_DIR / vm_id / f"{vm_id}.vmx"
        _wait_health(f"http://{prefix}{octet}:{APP_PORT}/health", 240, vmrun, vmx, vm_id)
    return 0


def cmd_up(args) -> int:
    rc = cmd_seed(args)
    if rc:
        return rc
    args.rebuild_seed = False
    rc = cmd_golden(args)
    if rc:
        return rc
    return cmd_clones(args)


def main() -> int:
    parser = argparse.ArgumentParser(description="V-CloudHeal real VMware Workstation Pro lab provisioner")
    sub = parser.add_subparsers(dest="command", required=True)

    p_seed = sub.add_parser("seed", help="build the cloud-init NoCloud seed ISO")
    p_seed.set_defaults(func=cmd_seed)

    p_golden = sub.add_parser("golden", help="boot the golden appliance, verify the app, snapshot it")
    p_golden.add_argument("--boot-timeout", type=int, default=1200, help="seconds to wait for cloud-init + app")
    p_golden.add_argument("--rebuild-seed", action="store_true")
    p_golden.set_defaults(func=cmd_golden)

    p_clones = sub.add_parser("clones", help="create/start the linked clones VM-APP-01/02")
    p_clones.add_argument("--force", action="store_true", help="delete and recreate existing clones")
    p_clones.set_defaults(func=cmd_clones)

    p_status = sub.add_parser("status", help="report lab readiness")
    p_status.set_defaults(func=cmd_status)

    p_up = sub.add_parser("up", help="seed + golden + clones")
    p_up.add_argument("--boot-timeout", type=int, default=1200)
    p_up.add_argument("--force", action="store_true")
    p_up.set_defaults(func=cmd_up)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
