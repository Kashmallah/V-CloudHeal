"""Pydantic v2 schemas for API requests and responses."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)


class UserOut(BaseModel):
    id: int
    username: str
    email: str
    full_name: str
    role: str
    is_active: bool
    last_login_at: datetime | None = None

    model_config = {"from_attributes": True}


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


class VMOut(BaseModel):
    id: int
    vm_id: str
    name: str
    ip_address: str
    port: int
    listen_port: int | None = None
    listen_host: str | None = None
    pid: int | None = None
    network_tier: str
    subnet: str
    role: str
    state: str
    haproxy_state: str
    haproxy_weight: int
    vcpu: int
    ram_mb: int
    disk_gb: float
    disk_used_gb: float
    clone_type: str
    parent_vm: str | None = None
    vmx_path: str | None = None
    is_protected: bool
    is_healthy: bool
    cpu_percent: float
    memory_percent: float
    disk_percent: float
    latency_ms: float
    active_connections: int
    recovery_attempts: int
    fault_injected: str | None = None
    last_health_check_at: datetime | None = None
    updated_at: datetime

    model_config = {"from_attributes": True}


class VMLoadInjectRequest(BaseModel):
    cpu_percent: float = Field(..., ge=0.0, le=100.0)
    memory_percent: float | None = Field(default=None, ge=0.0, le=100.0)


class VMFaultInjectRequest(BaseModel):
    fault_type: str = Field(..., pattern="^(service_crash|vm_down|high_latency|none)$")


class AlertmanagerAlertItem(BaseModel):
    status: str = "firing"
    labels: dict[str, Any] = Field(default_factory=dict)
    annotations: dict[str, Any] = Field(default_factory=dict)
    startsAt: str | None = None
    endsAt: str | None = None
    fingerprint: str | None = None


class AlertmanagerWebhookPayload(BaseModel):
    receiver: str = "vcloudheal-orchestrator"
    status: str = "firing"
    alerts: list[AlertmanagerAlertItem] = Field(default_factory=list)
    commonLabels: dict[str, Any] = Field(default_factory=dict)
    commonAnnotations: dict[str, Any] = Field(default_factory=dict)


class AlertOut(BaseModel):
    id: int
    fingerprint: str
    alertname: str
    vm_id: str | None = None
    instance: str
    severity: str
    status: str
    summary: str
    handled: bool
    action_taken: str | None = None
    received_at: datetime
    resolved_at: datetime | None = None

    model_config = {"from_attributes": True}


class ScalingEventOut(BaseModel):
    id: int
    action: str
    target_vm_id: str
    trigger_cpu_avg: float
    threshold_cpu: float
    instances_before: int
    instances_after: int
    provisioning_time_ms: float
    status: str
    reason: str
    created_at: datetime

    model_config = {"from_attributes": True}


class RecoveryEventOut(BaseModel):
    id: int
    vm_id: str
    trigger_alert: str
    strategy: str
    attempt_number: int
    mttd_seconds: float
    mttr_seconds: float
    health_verified: bool
    status: str
    steps_log_json: str
    started_at: datetime
    completed_at: datetime | None = None

    model_config = {"from_attributes": True}


class InfrastructureActionOut(BaseModel):
    id: int
    action_type: str
    actor: str
    target_resource: str
    command: str
    result: str
    status: str
    duration_ms: float
    created_at: datetime

    model_config = {"from_attributes": True}


class CloudInstanceOut(BaseModel):
    id: int
    instance_id: str
    vm_alias: str
    region: str
    instance_type: str
    ami_id: str
    public_ip: str | None = None
    private_ip: str | None = None
    state: str
    haproxy_bound: bool
    mode: str
    estimated_cost_usd: float
    launched_at: datetime
    terminated_at: datetime | None = None

    model_config = {"from_attributes": True}


class ScalingConfigUpdate(BaseModel):
    scale_up_cpu_threshold: float = Field(default=80.0, ge=50.0, le=99.0)
    scale_down_cpu_threshold: float = Field(default=25.0, ge=5.0, le=60.0)
    cooldown_seconds: int = Field(default=30, ge=5, le=600)
    min_app_instances: int = Field(default=2, ge=1, le=5)
    max_local_app_instances: int = Field(default=4, ge=2, le=10)
    hybrid_cloud_burst_enabled: bool = True


class HAProxyBackendAction(BaseModel):
    vm_id: str
    state: str = Field(..., pattern="^(ready|maint|drain)$")
    weight: int | None = Field(default=None, ge=0, le=256)
