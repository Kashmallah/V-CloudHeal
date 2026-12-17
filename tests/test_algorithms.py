"""Unit tests for CPU moving-average, anti-flapping cooldown, self-healing retries, and safety guards."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.orchestrator.config import settings
from backend.orchestrator.database import Base
from backend.orchestrator.models import SystemMetric, VirtualMachine
from backend.orchestrator.services.auto_scaler import AutoScalingEngine
from backend.orchestrator.services.self_healer import SelfHealingEngine
from backend.orchestrator.services.state_seed import seed_initial_state


class TestAlgorithms(unittest.TestCase):
    def setUp(self) -> None:
        self._prev_mode = settings.mode
        settings.mode = "simulation"
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.engine = create_engine(f"sqlite:///{Path(self.tmp.name).as_posix()}", future=True)
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(bind=self.engine, future=True)
        self.db = self.Session()
        seed_initial_state(self.db)

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()
        settings.mode = self._prev_mode
        try:
            os.unlink(self.tmp.name)
        except OSError:
            pass

    def test_moving_average_and_scale_up_and_cooldown_anti_flapping(self) -> None:
        scaler = AutoScalingEngine()
        # Push sustained high CPU (90%) across the 20s window (N=10)
        for vm_id in ("VM-APP-01", "VM-APP-02"):
            for _ in range(10):
                self.db.add(
                    SystemMetric(
                        vm_id=vm_id,
                        cpu_percent=90.0,
                        memory_percent=45.0,
                        disk_percent=20.0,
                        is_healthy=True,
                    )
                )
        self.db.commit()

        c_avg, count, _ = scaler.compute_cluster_cpu_moving_avg(self.db)
        self.assertEqual(count, 2)
        self.assertGreater(c_avg, 80.0)

        ev = asyncio.run(scaler.evaluate_and_scale(self.db, actor="unit_test"))
        self.assertIsNotNone(ev)
        self.assertEqual(ev.action, "scale_up")
        self.assertEqual(ev.status, "success")
        self.assertEqual(ev.instances_before, 2)
        self.assertEqual(ev.instances_after, 3)

        # Immediately re-evaluate: anti-flapping cooldown must block scaling
        self.assertGreater(scaler.cooldown_remaining(), 0.0)
        blocked_ev = asyncio.run(scaler.evaluate_and_scale(self.db, force_bypass_cooldown=False))
        self.assertIsNone(blocked_ev)

    def test_scale_down_preserves_minimum_instances(self) -> None:
        scaler = AutoScalingEngine()
        # Drop CPU below 25% on default 2 instances
        for vm_id in ("VM-APP-01", "VM-APP-02"):
            for _ in range(10):
                self.db.add(
                    SystemMetric(
                        vm_id=vm_id,
                        cpu_percent=10.0,
                        memory_percent=30.0,
                        disk_percent=20.0,
                        is_healthy=True,
                    )
                )
        self.db.commit()

        ev = asyncio.run(scaler.evaluate_and_scale(self.db, force_bypass_cooldown=True))
        self.assertIsNone(ev)
        active_apps = (
            self.db.query(VirtualMachine)
            .filter(VirtualMachine.role == "app_server", VirtualMachine.state == "running")
            .count()
        )
        self.assertEqual(active_apps, settings.min_app_instances)

    def test_self_healing_and_bounded_retry_guard(self) -> None:
        healer = SelfHealingEngine()
        vm = self.db.query(VirtualMachine).filter(VirtualMachine.vm_id == "VM-APP-02").first()
        vm.fault_injected = "service_crash"
        vm.is_healthy = False
        self.db.commit()

        ev = asyncio.run(healer.heal_instance(self.db, "VM-APP-02", trigger_alert="AppUnhealthy"))
        self.assertEqual(ev.status, "recovered")
        self.assertTrue(ev.health_verified)
        self.db.refresh(vm)
        self.assertEqual(vm.state, "running")
        self.assertEqual(vm.haproxy_state, "ready")
        self.assertEqual(vm.recovery_attempts, 0)

        # Verify bounded retry escalation halts infinite restart loops
        vm.recovery_attempts = settings.max_recovery_retries
        self.db.commit()
        esc_ev = asyncio.run(healer.heal_instance(self.db, "VM-APP-02", trigger_alert="AppUnhealthy"))
        self.assertEqual(esc_ev.status, "escalated")
        self.assertFalse(esc_ev.health_verified)


if __name__ == "__main__":
    unittest.main()
