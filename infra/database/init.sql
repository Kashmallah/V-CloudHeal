-- V-CloudHeal PostgreSQL 15 Schema (Section 12 Database Design)
-- Deployed on VM-DB (192.168.30.50:5432)

CREATE DATABASE vcloudheal;
\c vcloudheal;

CREATE TABLE IF NOT EXISTS virtual_machines (
    id SERIAL PRIMARY KEY,
    vm_id VARCHAR(64) UNIQUE NOT NULL,
    name VARCHAR(100) NOT NULL,
    ip_address VARCHAR(45) NOT NULL,
    port INTEGER DEFAULT 8000,
    network_tier VARCHAR(32) NOT NULL,
    subnet VARCHAR(32) NOT NULL,
    role VARCHAR(32) NOT NULL,
    state VARCHAR(32) DEFAULT 'running',
    haproxy_state VARCHAR(24) DEFAULT 'ready',
    haproxy_weight INTEGER DEFAULT 100,
    vcpu INTEGER DEFAULT 2,
    ram_mb INTEGER DEFAULT 2048,
    disk_gb DOUBLE PRECISION DEFAULT 20.0,
    disk_used_gb DOUBLE PRECISION DEFAULT 3.2,
    clone_type VARCHAR(24) DEFAULT 'full',
    parent_vm VARCHAR(64),
    vmx_path VARCHAR(255),
    is_protected BOOLEAN DEFAULT FALSE,
    is_healthy BOOLEAN DEFAULT TRUE,
    cpu_percent DOUBLE PRECISION DEFAULT 18.0,
    memory_percent DOUBLE PRECISION DEFAULT 34.0,
    disk_percent DOUBLE PRECISION DEFAULT 22.0,
    latency_ms DOUBLE PRECISION DEFAULT 12.0,
    active_connections INTEGER DEFAULT 0,
    recovery_attempts INTEGER DEFAULT 0,
    fault_injected VARCHAR(64),
    last_health_check_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS alerts (
    id SERIAL PRIMARY KEY,
    fingerprint VARCHAR(128) NOT NULL,
    alertname VARCHAR(100) NOT NULL,
    vm_id VARCHAR(64),
    instance VARCHAR(128) NOT NULL,
    severity VARCHAR(24) DEFAULT 'warning',
    status VARCHAR(24) DEFAULT 'firing',
    summary TEXT DEFAULT '',
    labels_json TEXT DEFAULT '{}',
    annotations_json TEXT DEFAULT '{}',
    handled BOOLEAN DEFAULT FALSE,
    action_taken VARCHAR(128),
    received_at TIMESTAMPTZ DEFAULT NOW(),
    resolved_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS scaling_events (
    id SERIAL PRIMARY KEY,
    action VARCHAR(32) NOT NULL,
    target_vm_id VARCHAR(64) NOT NULL,
    trigger_cpu_avg DOUBLE PRECISION NOT NULL,
    threshold_cpu DOUBLE PRECISION NOT NULL,
    instances_before INTEGER NOT NULL,
    instances_after INTEGER NOT NULL,
    provisioning_time_ms DOUBLE PRECISION DEFAULT 0.0,
    status VARCHAR(24) DEFAULT 'success',
    reason TEXT DEFAULT '',
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS recovery_events (
    id SERIAL PRIMARY KEY,
    vm_id VARCHAR(64) NOT NULL,
    trigger_alert VARCHAR(100) NOT NULL,
    strategy VARCHAR(48) DEFAULT 'linked_clone_rebuild',
    attempt_number INTEGER DEFAULT 1,
    mttd_seconds DOUBLE PRECISION DEFAULT 4.2,
    mttr_seconds DOUBLE PRECISION DEFAULT 0.0,
    health_verified BOOLEAN DEFAULT FALSE,
    status VARCHAR(24) DEFAULT 'in_progress',
    steps_log_json TEXT DEFAULT '[]',
    started_at TIMESTAMPTZ DEFAULT NOW(),
    completed_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS infrastructure_actions (
    id SERIAL PRIMARY KEY,
    action_type VARCHAR(48) NOT NULL,
    actor VARCHAR(64) DEFAULT 'orchestrator',
    target_resource VARCHAR(64) NOT NULL,
    command TEXT NOT NULL,
    result TEXT DEFAULT '',
    status VARCHAR(24) DEFAULT 'success',
    duration_ms DOUBLE PRECISION DEFAULT 0.0,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS system_metrics (
    id SERIAL PRIMARY KEY,
    vm_id VARCHAR(64) NOT NULL,
    cpu_percent DOUBLE PRECISION NOT NULL,
    memory_percent DOUBLE PRECISION NOT NULL,
    disk_percent DOUBLE PRECISION NOT NULL,
    request_rate DOUBLE PRECISION DEFAULT 0.0,
    error_rate DOUBLE PRECISION DEFAULT 0.0,
    latency_ms DOUBLE PRECISION DEFAULT 0.0,
    is_healthy BOOLEAN DEFAULT TRUE,
    recorded_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS cloud_instances (
    id SERIAL PRIMARY KEY,
    instance_id VARCHAR(64) UNIQUE NOT NULL,
    vm_alias VARCHAR(64) NOT NULL,
    region VARCHAR(32) DEFAULT 'us-east-1',
    instance_type VARCHAR(32) DEFAULT 't2.micro',
    ami_id VARCHAR(64) DEFAULT 'ami-0c7217cdde317cfec',
    public_ip VARCHAR(45),
    private_ip VARCHAR(45),
    state VARCHAR(24) DEFAULT 'running',
    haproxy_bound BOOLEAN DEFAULT FALSE,
    mode VARCHAR(24) DEFAULT 'simulated',
    estimated_cost_usd DOUBLE PRECISION DEFAULT 0.0116,
    launched_at TIMESTAMPTZ DEFAULT NOW(),
    terminated_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    username VARCHAR(64) UNIQUE NOT NULL,
    email VARCHAR(120) UNIQUE NOT NULL,
    full_name VARCHAR(120) NOT NULL,
    role VARCHAR(24) DEFAULT 'admin',
    hashed_password VARCHAR(255) NOT NULL,
    is_active BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    last_login_at TIMESTAMPTZ
);
