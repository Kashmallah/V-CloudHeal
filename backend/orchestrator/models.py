"""SQLAlchemy ORM models matching Section 12 Database Design of the V-CloudHeal proposal."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Float, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class VirtualMachine(Base):
    """Stores VM identifiers, IP addresses, roles, network tiers, and lifecycle states."""

    __tablename__ = "virtual_machines"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    vm_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    ip_address: Mapped[str] = mapped_column(String(45), nullable=False)
    port: Mapped[int] = mapped_column(Integer, default=8000)
    listen_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    network_tier: Mapped[str] = mapped_column(String(32), nullable=False)  # DMZ, Application, Database, Hybrid
    subnet: Mapped[str] = mapped_column(String(32), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)  # load_balancer, app_server, database, golden_base, cloud_burst
    state: Mapped[str] = mapped_column(String(32), default="running", index=True)  # running, stopped, recovering, draining, provisioning, failed
    haproxy_state: Mapped[str] = mapped_column(String(24), default="ready")  # ready, maint, drain, n/a
    haproxy_weight: Mapped[int] = mapped_column(Integer, default=100)
    vcpu: Mapped[int] = mapped_column(Integer, default=2)
    ram_mb: Mapped[int] = mapped_column(Integer, default=2048)
    disk_gb: Mapped[float] = mapped_column(Float, default=20.0)
    disk_used_gb: Mapped[float] = mapped_column(Float, default=3.2)
    clone_type: Mapped[str] = mapped_column(String(24), default="full")  # full, linked_cow, cloud_ami
    parent_vm: Mapped[str | None] = mapped_column(String(64), nullable=True)
    vmx_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_protected: Mapped[bool] = mapped_column(Boolean, default=False)
    is_healthy: Mapped[bool] = mapped_column(Boolean, default=True)
    cpu_percent: Mapped[float] = mapped_column(Float, default=18.0)
    memory_percent: Mapped[float] = mapped_column(Float, default=34.0)
    disk_percent: Mapped[float] = mapped_column(Float, default=22.0)
    latency_ms: Mapped[float] = mapped_column(Float, default=12.0)
    active_connections: Mapped[int] = mapped_column(Integer, default=0)
    recovery_attempts: Mapped[int] = mapped_column(Integer, default=0)
    fault_injected: Mapped[str | None] = mapped_column(String(64), nullable=True)  # none, service_crash, vm_down, cpu_spike
    last_health_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Alert(Base):
    """Stores monitoring alerts from Prometheus/Alertmanager and internal rules."""

    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    fingerprint: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    alertname: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    vm_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    instance: Mapped[str] = mapped_column(String(128), nullable=False)
    severity: Mapped[str] = mapped_column(String(24), default="warning")  # info, warning, critical
    status: Mapped[str] = mapped_column(String(24), default="firing", index=True)  # firing, resolved
    summary: Mapped[str] = mapped_column(Text, default="")
    labels_json: Mapped[str] = mapped_column(Text, default="{}")
    annotations_json: Mapped[str] = mapped_column(Text, default="{}")
    handled: Mapped[bool] = mapped_column(Boolean, default=False)
    action_taken: Mapped[str | None] = mapped_column(String(128), nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ScalingEvent(Base):
    """Records scale-up, scale-down, and hybrid cloud burst operations."""

    __tablename__ = "scaling_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    action: Mapped[str] = mapped_column(String(32), nullable=False)  # scale_up, scale_down, cloud_burst, cloud_terminate, blocked_cooldown
    target_vm_id: Mapped[str] = mapped_column(String(64), nullable=False)
    trigger_cpu_avg: Mapped[float] = mapped_column(Float, nullable=False)
    threshold_cpu: Mapped[float] = mapped_column(Float, nullable=False)
    instances_before: Mapped[int] = mapped_column(Integer, nullable=False)
    instances_after: Mapped[int] = mapped_column(Integer, nullable=False)
    provisioning_time_ms: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(24), default="success")  # success, failed, skipped
    reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class RecoveryEvent(Base):
    """Records self-healing operations with MTTD, MTTR, and health verification status."""

    __tablename__ = "recovery_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    vm_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    trigger_alert: Mapped[str] = mapped_column(String(100), nullable=False)
    strategy: Mapped[str] = mapped_column(String(48), default="linked_clone_rebuild")  # service_restart, vm_reboot, linked_clone_rebuild
    attempt_number: Mapped[int] = mapped_column(Integer, default=1)
    mttd_seconds: Mapped[float] = mapped_column(Float, default=4.2)
    mttr_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    health_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(24), default="in_progress")  # in_progress, recovered, failed, escalated
    steps_log_json: Mapped[str] = mapped_column(Text, default="[]")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class InfrastructureAction(Base):
    """Audit log storing every command, API call, and operation result."""

    __tablename__ = "infrastructure_actions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    action_type: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    actor: Mapped[str] = mapped_column(String(64), default="orchestrator")
    target_resource: Mapped[str] = mapped_column(String(64), nullable=False)
    command: Mapped[str] = mapped_column(Text, nullable=False)
    result: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(24), default="success")  # success, failed, blocked
    duration_ms: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class SystemMetric(Base):
    """Stores time-series metrics collected every 2 seconds."""

    __tablename__ = "system_metrics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    vm_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    cpu_percent: Mapped[float] = mapped_column(Float, nullable=False)
    memory_percent: Mapped[float] = mapped_column(Float, nullable=False)
    disk_percent: Mapped[float] = mapped_column(Float, nullable=False)
    request_rate: Mapped[float] = mapped_column(Float, default=0.0)
    error_rate: Mapped[float] = mapped_column(Float, default=0.0)
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    is_healthy: Mapped[bool] = mapped_column(Boolean, default=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class CloudInstance(Base):
    """Tracks optional external AWS EC2 instances used for hybrid cloud bursting."""

    __tablename__ = "cloud_instances"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    instance_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    vm_alias: Mapped[str] = mapped_column(String(64), nullable=False)
    region: Mapped[str] = mapped_column(String(32), default="us-east-1")
    instance_type: Mapped[str] = mapped_column(String(32), default="t2.micro")
    ami_id: Mapped[str] = mapped_column(String(64), default="ami-0c7217cdde317cfec")
    public_ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    private_ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    state: Mapped[str] = mapped_column(String(24), default="running")  # pending, running, draining, terminated
    haproxy_bound: Mapped[bool] = mapped_column(Boolean, default=False)
    mode: Mapped[str] = mapped_column(String(24), default="simulated")  # simulated, boto3_live
    estimated_cost_usd: Mapped[float] = mapped_column(Float, default=0.0116)
    launched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    terminated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class User(Base):
    """Stores dashboard user accounts with bcrypt password hashes and RBAC roles."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    role: Mapped[str] = mapped_column(String(24), default="admin")  # admin, operator, viewer
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
