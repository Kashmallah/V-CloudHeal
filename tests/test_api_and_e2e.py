"""Full End-to-End Integration Tests covering FR-01..FR-15 and TC-01..TC-13."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

# Point database to an isolated temporary file BEFORE importing orchestrator modules
_TMP_DB = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_TMP_DB.close()
os.environ["DATABASE_URL"] = f"sqlite:///{Path(_TMP_DB.name).as_posix()}"
os.environ["VCLOUDHEAL_MODE"] = "simulation"

from backend.orchestrator.config import settings  # noqa: E402
from backend.orchestrator.database import Base, engine  # noqa: E402
from backend.orchestrator.main import app  # noqa: E402
from backend.orchestrator.services.account_secrets import resolve_account_passwords  # noqa: E402
from backend.orchestrator.services.auto_scaler import auto_scaling_engine  # noqa: E402


class TestOrchestratorE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._prev_mode = settings.mode
        settings.mode = "simulation"
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        cls.cm = TestClient(app)
        cls.client = cls.cm.__enter__()

        # Authenticate as admin and viewer using the same source the app seeds from
        passwords = resolve_account_passwords()
        resp = cls.client.post("/api/auth/login", json={"username": "admin", "password": passwords["admin"]})
        assert resp.status_code == 200, resp.text
        cls.admin_headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}

        vresp = cls.client.post("/api/auth/login", json={"username": "viewer", "password": passwords["viewer"]})
        assert vresp.status_code == 200, vresp.text
        cls.viewer_headers = {"Authorization": f"Bearer {vresp.json()['access_token']}"}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.cm.__exit__(None, None, None)
        settings.mode = cls._prev_mode
        try:
            os.unlink(_TMP_DB.name)
        except OSError:
            pass

    def test_01_dashboard_and_auth_rbac(self) -> None:
        # Unauthenticated dashboard access blocked
        self.assertEqual(self.client.get("/api/dashboard/overview").status_code, 401)
        # Viewer can read overview
        ov = self.client.get("/api/dashboard/overview", headers=self.viewer_headers)
        self.assertEqual(ov.status_code, 200)
        self.assertEqual(ov.json()["kpis"]["active_app_instances"], 2)
        # Viewer cannot inject faults (RBAC 403)
        forbidden = self.client.post(
            "/api/vms/VM-APP-02/inject-fault",
            json={"fault_type": "service_crash"},
            headers=self.viewer_headers,
        )
        self.assertEqual(forbidden.status_code, 403)

    def test_02_micro_segmentation_firewall_and_haproxy(self) -> None:
        # TC-02: DMZ -> App allowed
        r_ok = self.client.post("/api/vms/network/test-firewall?source=dmz&destination=app&port=8000", headers=self.admin_headers)
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json()["verdict"], "ALLOW")

        # TC-03: DMZ -> DB blocked
        r_blk = self.client.post("/api/vms/network/test-firewall?source=dmz&destination=db&port=5432", headers=self.admin_headers)
        self.assertEqual(r_blk.status_code, 200)
        self.assertEqual(r_blk.json()["verdict"], "BLOCKED")

        # TC-04: HAProxy route distribution
        r_hp = self.client.post("/api/haproxy/test-route", headers=self.admin_headers)
        self.assertEqual(r_hp.status_code, 200)
        self.assertEqual(r_hp.json()["status_code"], 200)

    def test_03_alertmanager_webhook_triggers_self_healing(self) -> None:
        # TC-05, TC-06, TC-07: Alertmanager webhook -> drain -> heal -> verify -> ready
        webhook_payload = {
            "receiver": "vcloudheal-orchestrator",
            "status": "firing",
            "alerts": [
                {
                    "status": "firing",
                    "labels": {"alertname": "AppUnhealthy", "vm_id": "VM-APP-02", "instance": "192.168.20.22:8000", "severity": "critical"},
                    "annotations": {"summary": "Unit test simulated /health failure"},
                }
            ],
        }
        r = self.client.post("/api/alerts/webhook", json=webhook_payload)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["processed_count"], 1)
        self.assertEqual(body["results"][0]["action"], "self_heal:recovered")

        rec = self.client.get("/api/recovery/events", headers=self.admin_headers).json()
        self.assertTrue(any(e["vm_id"] == "VM-APP-02" and e["health_verified"] for e in rec))

    def test_04_autoscaling_cow_clone_aws_burst_and_scaledown(self) -> None:
        # Reset cooldown for deterministic test
        auto_scaling_engine._last_scale_ts = 0.0

        # TC-08 & TC-09: Spike CPU > 80% -> provision CoW linked clone VM-APP-03
        self.client.post("/api/vms/cluster/load", json={"cpu_percent": 90.0}, headers=self.admin_headers)
        sc1 = self.client.post("/api/scaling/evaluate?bypass_cooldown=true", headers=self.admin_headers)
        self.assertEqual(sc1.status_code, 200)
        self.assertTrue(sc1.json()["action_taken"])
        self.assertEqual(sc1.json()["event"]["action"], "scale_up")

        # Scale up again to reach max_local=4 (VM-APP-04)
        self.client.post("/api/vms/cluster/load", json={"cpu_percent": 92.0}, headers=self.admin_headers)
        sc2 = self.client.post("/api/scaling/evaluate?bypass_cooldown=true", headers=self.admin_headers)
        self.assertTrue(sc2.json()["action_taken"])

        # TC-13: Now at max_local=4; next high-CPU evaluation triggers AWS EC2 hybrid cloud burst
        self.client.post("/api/vms/cluster/load", json={"cpu_percent": 95.0}, headers=self.admin_headers)
        sc3 = self.client.post("/api/scaling/evaluate?bypass_cooldown=true", headers=self.admin_headers)
        self.assertEqual(sc3.status_code, 200)
        self.assertTrue(sc3.json()["action_taken"])
        self.assertEqual(sc3.json()["event"]["action"], "cloud_burst")

        # TC-10: Drop load < 25% -> scale down terminates AWS burst first, then excess local clones
        self.client.post("/api/vms/cluster/load", json={"cpu_percent": 12.0}, headers=self.admin_headers)
        sd1 = self.client.post("/api/scaling/evaluate?bypass_cooldown=true", headers=self.admin_headers)
        self.assertEqual(sd1.json()["event"]["action"], "cloud_terminate")

    def test_05_evaluation_suite_tc01_to_tc13_and_frontend(self) -> None:
        ev = self.client.post("/api/tests/run-evaluation", headers=self.admin_headers)
        self.assertEqual(ev.status_code, 200)
        data = ev.json()
        self.assertEqual(data["total"], 13)
        self.assertEqual(data["passed"], 13)

        # Verify frontend HTML/CSS/JS are served cleanly
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/css/styles.css").status_code, 200)
        self.assertEqual(self.client.get("/js/app.js").status_code, 200)


if __name__ == "__main__":
    unittest.main()
