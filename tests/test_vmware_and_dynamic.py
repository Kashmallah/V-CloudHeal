"""Tests for real VMware discovery/readiness API, VMX RAM tuning, VMDK disk measurement, and dynamic VM registration."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

_TMP_DB = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_TMP_DB.close()
if "DATABASE_URL" not in os.environ:
    os.environ["DATABASE_URL"] = f"sqlite:///{Path(_TMP_DB.name).as_posix()}"

from backend.orchestrator.config import settings  # noqa: E402
from backend.orchestrator.database import Base, engine  # noqa: E402
from backend.orchestrator.main import app  # noqa: E402
from backend.orchestrator.services.account_secrets import resolve_account_passwords  # noqa: E402
from backend.orchestrator.services.vmware_driver import VMwareDriver  # noqa: E402


class TestVMwareAndDynamic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._prev_mode = settings.mode
        settings.mode = "simulation"
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        cls.cm = TestClient(app)
        cls.client = cls.cm.__enter__()

        passwords = resolve_account_passwords()
        resp = cls.client.post("/api/auth/login", json={"username": "admin", "password": passwords["admin"]})
        assert resp.status_code == 200, resp.text
        cls.headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.cm.__exit__(None, None, None)
        settings.mode = cls._prev_mode
        try:
            os.unlink(_TMP_DB.name)
        except OSError:
            pass

    def test_vmware_readiness_and_discovery(self) -> None:
        st = self.client.get("/api/vmware/status", headers=self.headers)
        self.assertEqual(st.status_code, 200)
        body = st.json()
        self.assertIn("vmrun_installed", body)
        self.assertIn("network", body)

        disc = self.client.get("/api/vmware/discover", headers=self.headers)
        self.assertEqual(disc.status_code, 200)
        self.assertIn("vmx_files", disc.json())
        if body["vmrun_installed"]:
            self.assertGreaterEqual(disc.json()["count"], 0)

    def test_tune_cloned_vmx_and_measure_vmdk_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vmx_file = Path(tmpdir) / "VM-APP-99.vmx"
            vmx_file.write_text('displayName = "OldBase"\nmemsize = "4096"\nguestOS = "ubuntu-64"\n', encoding="windows-1252")
            vmdk_file = Path(tmpdir) / "disk1.vmdk"
            vmdk_file.write_bytes(b"0" * (1024 * 1024))  # 1 MiB

            VMwareDriver._tune_cloned_vmx(str(vmx_file), "VM-APP-99", 1536)
            updated = vmx_file.read_text(encoding="windows-1252")
            self.assertIn('memsize = "1536"', updated)
            self.assertIn('displayName = "VM-APP-99"', updated)

            gb = VMwareDriver._measure_vm_disk_gb(str(vmx_file))
            self.assertAlmostEqual(gb, round(1 / 1024, 4), places=4)

    def test_bind_missing_vmx_returns_404(self) -> None:
        r = self.client.post(
            "/api/vmware/bind",
            json={"vm_id": "VM-APP-01", "vmx_path": "Z:/does_not_exist/fake.vmx"},
            headers=self.headers,
        )
        self.assertEqual(r.status_code, 404)

    def test_dynamic_vm_registration_and_deletion(self) -> None:
        create_resp = self.client.post(
            "/api/vms",
            json={
                "vm_id": "VM-APP-09",
                "name": "Dynamic Custom Node",
                "ip_address": "192.168.20.99",
                "network_tier": "Application",
                "role": "app_server",
            },
            headers=self.headers,
        )
        self.assertEqual(create_resp.status_code, 201)
        self.assertEqual(create_resp.json()["vm_id"], "VM-APP-09")

        del_resp = self.client.delete("/api/vms/VM-APP-09", headers=self.headers)
        self.assertEqual(del_resp.status_code, 200)
        self.assertEqual(del_resp.json()["deleted"], "VM-APP-09")

    def test_inspect_vm_and_iso_discovery(self) -> None:
        insp = self.client.get("/api/vms/VM-APP-01/inspect", headers=self.headers)
        self.assertEqual(insp.status_code, 200)
        self.assertIn("purpose", insp.json())
        isos = self.client.get("/api/vmware/isos", headers=self.headers)
        self.assertEqual(isos.status_code, 200)
        self.assertIn("isos", isos.json())

        # Verify 3D visualizer & recent_routes & removal of guide button
        html = self.client.get("/").text
        self.assertNotIn("Button &amp; Faculty Demo Guide", html)
        self.assertIn("cluster-3d-canvas", html)
        self.assertIn("/js/scene3d.js", html)

        pool = self.client.get("/api/haproxy/pool", headers=self.headers).json()
        self.assertIn("recent_routes", pool["frontend"])

    def test_create_vm_from_iso_writes_valid_vmx(self) -> None:
        import asyncio
        prev_dir = settings.vmware_base_dir
        with tempfile.TemporaryDirectory() as tmpdir:
            settings.vmware_base_dir = tmpdir
            iso_file = Path(tmpdir) / "test-ubuntu.iso"
            iso_file.write_bytes(b"ISO9660")
            res = asyncio.run(VMwareDriver().create_vm_from_iso("VM-ISO-TEST", str(iso_file), ram_mb=1024, disk_gb=10))
            self.assertTrue(res.success)
            vmx_text = Path(res.vmx_path).read_text(encoding="utf-8")
            self.assertIn('ide1:0.startConnected = "TRUE"', vmx_text)
            self.assertIn("test-ubuntu.iso", vmx_text)
        settings.vmware_base_dir = prev_dir

    def test_overview_has_dynamic_tiers_and_null_metrics_before_events(self) -> None:
        ov = self.client.get("/api/dashboard/overview", headers=self.headers).json()
        self.assertEqual(len(ov["network_tiers"]), 4)
        self.assertIsNone(ov["performance_benchmarks"]["mttr_seconds"])
        self.assertIsNone(ov["performance_benchmarks"]["mttd_seconds"])

    def test_open_gui_attaches_vmware_exe_when_running_headless(self) -> None:
        import asyncio
        from unittest.mock import patch

        drv = VMwareDriver()
        with tempfile.TemporaryDirectory() as tmpdir:
            vmx_file = Path(tmpdir) / "VM-APP-01.vmx"
            vmx_file.write_text('displayName = "VM-APP-01"\n', encoding="utf-8")
            fake_gui = Path(tmpdir) / "vmware.exe"
            fake_gui.write_bytes(b"MZ")

            async def _fake_running():
                return [str(vmx_file.resolve())]

            with patch.object(drv, "list_running_vmx", side_effect=_fake_running), \
                 patch.object(drv, "vmware_gui_exe", return_value=fake_gui), \
                 patch("backend.orchestrator.services.vmware_driver.subprocess.Popen") as popen_mock:
                res = asyncio.run(drv.open_gui("VM-APP-01", str(vmx_file)))
                self.assertTrue(res.success)
                self.assertIn("Attached VMware Workstation GUI tab", res.output)
                popen_mock.assert_called_once()
                self.assertEqual(popen_mock.call_args[0][0], [str(fake_gui), str(vmx_file.resolve())])

            missing = asyncio.run(drv.open_gui("VM-APP-404", str(Path(tmpdir) / "missing.vmx")))
            self.assertFalse(missing.success)


if __name__ == "__main__":
    unittest.main()
