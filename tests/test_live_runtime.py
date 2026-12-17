"""Real Multi-Process Local Runtime Test: spawns real OS uvicorn workers, tests live VIP traffic swapping, OS process kill/respawn self-healing, and CoW scaling."""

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
from backend.orchestrator.services.auto_scaler import auto_scaling_engine  # noqa: E402


class TestLiveLocalRuntime(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._prev_mode = settings.mode
        settings.mode = "local"
        # Reset DB cleanly so prior test modules do not leak scaled VMs into live runtime verification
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

    def test_live_workers_round_robin_swapping_and_self_healing(self) -> None:
        # 1. Verify two real OS worker processes booted with real PIDs and listen_ports
        vms = self.client.get("/api/vms", headers=self.headers).json()
        app_vms = [v for v in vms if v["role"] == "app_server" and v["state"] == "running"]
        self.assertGreaterEqual(len(app_vms), 2)
        for v in app_vms:
            self.assertIsNotNone(v["pid"])
            self.assertIsNotNone(v["listen_port"])

        # 2. Fire 6 live HTTP requests through /vip/api/workload -> verify round-robin across VM-APP-01 & VM-APP-02
        served_set = set()
        for _ in range(6):
            r = self.client.get("/vip/api/workload")
            self.assertEqual(r.status_code, 200)
            served_set.add(r.json()["proxy_meta"]["served_by"])
        self.assertIn("VM-APP-01", served_set)
        self.assertIn("VM-APP-02", served_set)

        # 3. Put VM-APP-02 into maint -> verify 100% of live VIP traffic immediately swaps to VM-APP-01
        self.client.post(
            "/api/haproxy/backend/state",
            json={"vm_id": "VM-APP-02", "state": "maint"},
            headers=self.headers,
        )
        for _ in range(4):
            r = self.client.get("/vip/api/workload")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["proxy_meta"]["served_by"], "VM-APP-01")

        # Restore VM-APP-02 to ready
        self.client.post(
            "/api/haproxy/backend/state",
            json={"vm_id": "VM-APP-02", "state": "ready"},
            headers=self.headers,
        )

        # 4. Kill real OS process of VM-APP-02 -> verify zero-drop VIP swap + self-healer respawns new PID!
        old_pid = next(v["pid"] for v in app_vms if v["vm_id"] == "VM-APP-02")
        self.client.post("/api/vms/VM-APP-02/inject-fault", json={"fault_type": "vm_down"}, headers=self.headers)

        # Even while VM-APP-02 OS process is dead, VIP swaps seamlessly to VM-APP-01!
        burst = self.client.post("/api/haproxy/burst-test?count=4", headers=self.headers).json()
        self.assertEqual(burst["succeeded"], 4)
        self.assertEqual(burst["errors"], 0)

        # Trigger recovery (or wait for the 2s TelemetryEngine auto-recovery if already active)
        import time

        heal_resp = self.client.post("/api/recovery/heal/VM-APP-02", headers=self.headers)
        if heal_resp.status_code == 200:
            heal = heal_resp.json()
            self.assertEqual(heal["status"], "recovered")
            self.assertTrue(heal["health_verified"])
        else:
            # 409 means background 2s telemetry engine already started auto-healing!
            self.assertEqual(heal_resp.status_code, 409)
            recovered = False
            for _ in range(25):
                evs = self.client.get("/api/recovery/events", headers=self.headers).json()
                if any(e["vm_id"] == "VM-APP-02" and e["status"] == "recovered" and e["health_verified"] for e in evs):
                    recovered = True
                    break
                time.sleep(0.3)
            self.assertTrue(recovered, "Background auto-healer did not finish recovering VM-APP-02 in time")

        vms_after = self.client.get("/api/vms", headers=self.headers).json()
        new_pid = next(v["pid"] for v in vms_after if v["vm_id"] == "VM-APP-02")
        self.assertIsNotNone(new_pid)
        self.assertNotEqual(old_pid, new_pid)

        # 5. Spike cluster load > 80% -> scale up spawns real VM-APP-03 OS process and distributes burst traffic to 3 workers!
        auto_scaling_engine._last_scale_ts = 0.0
        self.client.post("/api/vms/cluster/load", json={"cpu_percent": 90.0}, headers=self.headers)
        sc = self.client.post("/api/scaling/evaluate?bypass_cooldown=true", headers=self.headers).json()
        self.assertTrue(sc["action_taken"])
        self.assertEqual(sc["event"]["target_vm_id"], "VM-APP-03")

        burst3 = self.client.post("/api/haproxy/burst-test?count=9", headers=self.headers).json()
        self.assertEqual(burst3["succeeded"], 9)
        self.assertIn("VM-APP-03", burst3["distribution"])


if __name__ == "__main__":
    unittest.main()
