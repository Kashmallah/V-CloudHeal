"""Tests for the Layer 3 FastAPI Workload Application (backend/app_server/main.py)."""

from __future__ import annotations

import unittest

from fastapi.testclient import TestClient

from backend.app_server.main import APP_STATE, app


class TestAppServer(unittest.TestCase):
    def setUp(self) -> None:
        APP_STATE["healthy"] = True
        self.client = TestClient(app)

    def test_health_workload_crash_and_metrics(self) -> None:
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "healthy")

        w = self.client.get("/api/workload")
        self.assertEqual(w.status_code, 200)
        self.assertIn("requests_served", w.json())

        m = self.client.get("/metrics")
        self.assertEqual(m.status_code, 200)
        self.assertIn("vcloudheal_app_up", m.text)

        # Simulate crash -> /health returns 503
        c = self.client.post("/api/crash?healthy=false")
        self.assertEqual(c.status_code, 200)
        r_down = self.client.get("/health")
        self.assertEqual(r_down.status_code, 503)

        # Recover -> /health returns 200
        self.client.post("/api/crash?healthy=true")
        self.assertEqual(self.client.get("/health").status_code, 200)


if __name__ == "__main__":
    unittest.main()
