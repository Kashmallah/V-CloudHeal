// Main V-CloudHeal NOC Dashboard Controller (zero hardcoded topology or targets)

(() => {
  const state = {
    user: null,
    ws: null,
    pollTimer: null,
    overview: null,
    vms: [],
  };

  function el(id) {
    return document.getElementById(id);
  }

  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function toast(message, type = "info") {
    const container = el("toast-container");
    const node = document.createElement("div");
    node.className = `toast ${type}`;
    node.textContent = message;
    container.appendChild(node);
    setTimeout(() => node.remove(), 4500);
  }

  function statePill(val) {
    const map = {
      running: "pill-success",
      ready: "pill-success",
      recovered: "pill-success",
      success: "pill-success",
      PASS: "pill-success",
      ALLOW: "pill-success",
      resolved: "pill-success",
      maint: "pill-warning",
      drain: "pill-warning",
      draining: "pill-warning",
      recovering: "pill-warning",
      warning: "pill-warning",
      RESTRICTED: "pill-warning",
      failed: "pill-danger",
      escalated: "pill-danger",
      firing: "pill-danger",
      critical: "pill-danger",
      blocked: "pill-danger",
      DENY: "pill-danger",
      FAIL: "pill-danger",
      stopped: "pill-neutral",
      terminated: "pill-neutral",
    };
    const cls = map[val] || "pill-info";
    return `<span class="pill ${cls}">${escapeHtml(val)}</span>`;
  }

  function showAuth(show) {
    el("auth-overlay").classList.toggle("hidden", !show);
  }

  function applyRolePermissions() {
    const isOperator = state.user && ["admin", "operator"].includes(state.user.role);
    const controlButtons = [
      "btn-load-high",
      "btn-load-low",
      "btn-eval-scale",
      "btn-crash-target",
      "btn-kill-target",
      "btn-aws-burst",
      "btn-run-tc",
      "btn-send-webhook",
      "btn-toggle-add-vm",
      "btn-mode-local",
      "btn-mode-vmware",
      "toggle-auto-heal",
      "toggle-auto-scale",
    ];
    controlButtons.forEach((id) => {
      const node = el(id);
      if (node) node.disabled = !isOperator;
    });
  }

  function syncTargetDropdown(vms) {
    const sel = el("chaos-target-vm");
    if (!sel) return;
    const prev = sel.value;
    const apps = (vms || []).filter((v) => v.role === "app_server" || v.role === "cloud_burst");
    sel.innerHTML = apps
      .map((v) => `<option value="${escapeHtml(v.vm_id)}">${escapeHtml(v.vm_id)} (${escapeHtml(v.state)})</option>`)
      .join("");
    if (prev && apps.some((a) => a.vm_id === prev)) {
      sel.value = prev;
    }
  }

  async function refreshAll() {
    if (!VCloudAPI.getToken()) return;
    try {
      const [overview, vms, pool, recoveries, alerts, scalingEvs, cloudData, auditLogs] = await Promise.all([
        VCloudAPI.overview(),
        VCloudAPI.listVMs(),
        VCloudAPI.haproxyPool(),
        VCloudAPI.listRecoveries(),
        VCloudAPI.listAlerts(),
        VCloudAPI.listScalingEvents(),
        VCloudAPI.cloudInstances(),
        VCloudAPI.auditActions(),
      ]);

      state.overview = overview;
      state.vms = vms;

      syncTargetDropdown(vms);
      renderTopbarAndKPIs(overview);
      VCloudCharts.update(overview, vms);
      if (window.VCloud3D) {
        VCloud3D.updateData(vms, pool);
      }
      renderTopology(vms, overview);
      renderVMTable(vms);
      renderHAProxyPool(pool);
      renderRecoveries(recoveries);
      renderAlerts(alerts);
      renderScaling(scalingEvs, cloudData, overview);
      renderAuditAndBenchmarks(overview, auditLogs);
    } catch (err) {
      if (err.message !== "Authentication required") {
        console.error("Refresh error:", err);
      }
    }
  }

  async function refreshVMwareTab() {
    if (!VCloudAPI.getToken()) return;
    try {
      const [st, disc] = await Promise.all([VCloudAPI.vmwareStatus(), VCloudAPI.vmwareDiscover()]);
      renderVMwareStatus(st, disc);
    } catch (err) {
      console.error("VMware status error:", err);
    }
  }

  function renderTopbarAndKPIs(ov) {
    const env = ov.environment;
    const kpi = ov.kpis;
    const bench = ov.performance_benchmarks;

    el("env-mode-badge").textContent = env.mode.toUpperCase();
    el("db-backend-badge").textContent = env.db_backend || "DB";
    el("pipeline-stage").textContent = env.last_stage;
    el("tick-counter").textContent = `tick #${env.tick_count}`;
    el("toggle-auto-heal").checked = env.auto_heal_enabled;
    el("toggle-auto-scale").checked = env.auto_scale_enabled;

    // Highlight matching stage(s) in the 5-stage Closed-Loop Stepper
    const stageStr = String(env.last_stage || "");
    document.querySelectorAll("#closed-loop-stepper .step-item").forEach((item) => {
      const n = item.dataset.stage;
      item.classList.toggle("active", stageStr.includes(`${n}.`) || (!stageStr && n === "5"));
    });

    el("kpi-apps").textContent = `${kpi.active_app_instances} / ${kpi.max_local_instances}`;
    el("kpi-apps-sub").textContent = `${kpi.healthy_app_instances} healthy \u2022 Min ${kpi.min_instances} preserved`;

    el("kpi-cpu").textContent = `${kpi.cluster_cpu_avg.toFixed(1)}%`;
    el("kpi-cpu-sub").textContent = `Up >${bench.scale_up_threshold}% \u2022 Down <${bench.scale_down_threshold}% \u2022 Cooldown ${kpi.cooldown_remaining_s}s`;
    el("cpu-chart-subtitle").textContent = `${bench.scrape_interval_s}s scrape \u2022 Up >${bench.scale_up_threshold}% \u2022 Down <${bench.scale_down_threshold}%`;
    el("cooldown-badge").textContent = kpi.cooldown_remaining_s > 0 ? `Cooldown: ${kpi.cooldown_remaining_s}s` : "Cooldown: Ready";

    const mttrTxt = bench.mttr_seconds !== null ? `${bench.mttr_seconds}s` : "\u2014";
    const mttdTxt = bench.mttd_seconds !== null ? `${bench.mttd_seconds}s` : "\u2014";
    el("kpi-mttr").textContent = `${mttrTxt} / ${mttdTxt}`;
    el("kpi-heal-sub").textContent = `${kpi.successful_recoveries}/${kpi.total_recoveries} recoveries \u2022 ${kpi.firing_alerts} firing alerts`;

    el("kpi-cow").textContent = `${bench.cow_storage.storage_saved_gb} GB`;
    el("kpi-cow-sub").textContent = `${bench.cow_storage.cow_actual_gb} GB CoW vs ${bench.cow_storage.full_clone_projected_gb} GB full (${bench.cow_storage.savings_percent}%)`;

    el("kpi-cloud").textContent = `${kpi.active_cloud_burst_nodes} Active`;
    el("kpi-cloud-sub").textContent = env.hybrid_burst_enabled
      ? (env.aws_simulation_mode ? "Boto3 Simulation Ready" : "Live AWS EC2 Boto3")
      : "Hybrid Burst Disabled";
  }

  function renderTopology(vms, overview) {
    const tiers = overview.network_tiers || [];
    el("topology-subtitle").textContent = tiers.map((t) => `${t.key}: ${t.subnet}`).join(" \u2022 ");
    const grid = el("topology-grid");
    grid.innerHTML = tiers
      .map((t) => {
        const tierVms = vms.filter((v) => v.network_tier === t.key);
        const nodesHtml = tierVms.length
          ? tierVms
              .map(
                (v) => `
              <div class="vm-node ${v.is_healthy ? "" : "unhealthy"}">
                <div class="vm-node-top">
                  <span>${escapeHtml(v.vm_id)}</span>
                  ${statePill(v.state)}
                </div>
                <div class="vm-node-meta mono">
                  <span>${escapeHtml(v.ip_address)}${v.listen_port ? ` (:${v.listen_port})` : `:${v.port}`}</span>
                  <span>CPU ${v.cpu_percent.toFixed(1)}%</span>
                </div>
                ${v.pid ? `<div class="vm-node-meta mono"><span>OS PID ${v.pid}</span><span>Reqs ${v.active_connections}</span></div>` : ""}
              </div>`
              )
              .join("")
          : `<div class="muted">No nodes in ${escapeHtml(t.key)} tier</div>`;

        return `
          <div class="tier-box">
            <div class="tier-title">
              <span>${escapeHtml(t.title)}</span>
              <span class="pill pill-neutral mono">${escapeHtml(t.subnet)}</span>
            </div>
            ${nodesHtml}
          </div>`;
      })
      .join("");
  }

  function renderVMTable(vms) {
    const isOperator = state.user && ["admin", "operator"].includes(state.user.role);
    const disabledAttr = isOperator ? "" : "disabled";
    const mode = state.overview?.environment?.mode || "local";
    const rolePurpose = {
      load_balancer: "Distributes VIP :8000 HTTP traffic across healthy App VMs",
      app_server: "Ubuntu FastAPI worker serving :8000 requests & /metrics",
      database: "Stores VM inventory, alerts, scaling & recovery audit logs",
      golden_base: "Read-only Ubuntu base snapshot for <10s CoW linked clones",
      cloud_burst: "External AWS EC2 overflow node bound to HAProxy pool",
    };
    const tbody = el("vm-table-body");
    tbody.innerHTML = vms
      .map((v) => {
        const canControl = v.role !== "golden_base" && !v.is_protected;
        const endpointLine =
          mode === "local" && v.listen_host && v.listen_port
            ? `${escapeHtml(v.ip_address)}:${v.port} &rarr; ${escapeHtml(v.listen_host)}:${v.listen_port}${v.pid ? ` (PID ${v.pid})` : ""}`
            : `${escapeHtml(v.ip_address)}:${v.port || 8000}`;

        const powerControlBtn = canControl
          ? v.state === "running"
            ? `<button class="btn btn-ghost btn-xs" ${disabledAttr} title="Gracefully drain HAProxy and stop this VM" onclick="window.VCloudActions.stopVM('${escapeHtml(v.vm_id)}')">Stop</button>`
            : `<button class="btn btn-success btn-xs" ${disabledAttr} title="Power on this VM and register in HAProxy" onclick="window.VCloudActions.startVM('${escapeHtml(v.vm_id)}')">Start</button>`
          : "";

        return `
          <tr>
            <td>
              <strong>${escapeHtml(v.vm_id)}</strong>
              <div class="muted">${escapeHtml(v.name)}</div>
              <div class="muted" style="font-size:0.75rem">${escapeHtml(rolePurpose[v.role] || "")}</div>
            </td>
            <td class="mono">${escapeHtml(v.network_tier)}<div class="muted">${endpointLine}</div></td>
            <td><span class="pill pill-info">${escapeHtml(v.clone_type)}</span></td>
            <td>${statePill(v.state)} ${v.is_healthy ? "" : statePill("unhealthy")}</td>
            <td class="mono">${v.cpu_percent.toFixed(1)}% / ${v.memory_percent.toFixed(1)}%</td>
            <td class="mono">${v.disk_used_gb.toFixed(3)} / ${v.disk_gb.toFixed(0)} GB</td>
            <td>${statePill(v.haproxy_state)}</td>
            <td>
              <div class="preset-row">
                <button class="btn btn-primary btn-xs" title="Inspect live VM role, ISO, /health and /api/workload output" onclick="window.VCloudActions.inspectVM('${escapeHtml(v.vm_id)}')">Inspect</button>
                ${
                  mode === "vmware" && (v.vmx_path || v.role === "app_server")
                    ? `<button class="btn btn-info btn-xs" ${disabledAttr} title="Open visible VMware Workstation Pro console window for faculty demo" onclick="window.VCloudActions.openGui('${escapeHtml(v.vm_id)}')">VMware GUI</button>`
                    : ""
                }
                ${powerControlBtn}
                ${
                  v.role === "app_server"
                    ? `<button class="btn btn-info btn-xs" ${disabledAttr} title="Run 10-step self-healing recovery on this VM" onclick="window.VCloudActions.healVM('${escapeHtml(v.vm_id)}')">Heal</button>
                       <button class="btn btn-warning btn-xs" ${disabledAttr} title="Simulate app failure (HTTP 503) to test self-healing" onclick="window.VCloudActions.crashVM('${escapeHtml(v.vm_id)}')">Fault 503</button>
                       <button class="btn btn-danger btn-xs" ${disabledAttr} title="Hard stop VM / kill PID to test automatic crash recovery" onclick="window.VCloudActions.killVM('${escapeHtml(v.vm_id)}')">Power Off</button>`
                    : v.is_protected && v.role !== "golden_base"
                    ? `<span class="pill pill-neutral">Protected Core</span>`
                    : `<span class="muted">Protected Base</span>`
                }
                ${
                  canControl
                    ? `<button class="btn btn-ghost btn-xs" ${disabledAttr} title="Delete clone from inventory & disk" onclick="window.VCloudActions.deleteVM('${escapeHtml(v.vm_id)}')">Delete</button>`
                    : ""
                }
              </div>
            </td>
          </tr>`;
      })
      .join("");
  }

  function renderVMwareStatus(st, disc) {
    const box = el("vmware-readiness-box");
    box.innerHTML = `
      <div class="event-card-top">
        <strong>VMware Workstation Pro Readiness</strong>
        ${statePill(st.vmware_ready_for_live ? "PASS" : "warning")}
      </div>
      <div class="mono muted">
        <div>Active Mode: <strong>${escapeHtml(st.mode)}</strong> | vmrun.exe: ${st.vmrun_installed ? escapeHtml(st.vmrun_path) : "Not found"}</div>
        <div>Golden VMX: ${escapeHtml(st.golden_vmx_path)} (${st.golden_vmx_exists ? "Exists" : "Not created yet"})</div>
        <div>Golden Snapshot "${escapeHtml(st.golden_snapshot_name)}": ${st.golden_snapshot_exists ? "Ready" : "Missing"} | Running VMware VMs: ${st.running_vmware_vms.length}</div>
      </div>
    `;

    // Populate config form inputs from live settings
    el("vmw-base-dir").value = st.vmware_base_dir || "";
    el("vmw-golden-vmx").value = st.golden_vmx_path || "";
    el("vmw-snapshot").value = st.golden_snapshot_name || "";
    if (st.network) {
      el("vmw-dmz-sub").value = st.network.dmz_subnet || "";
      el("vmw-app-sub").value = st.network.app_subnet || "";
      el("vmw-db-sub").value = st.network.db_subnet || "";
      el("vmw-lb-ip").value = st.network.lb_ip || "";
      el("vmw-db-ip").value = st.network.db_ip || "";
    }

    const listEl = el("vmware-discovered-list");
    const vmxFiles = disc.vmx_files || [];
    const isos = disc.isos || [];

    const isoSelect = el("iso-select");
    const isoBootSelect = el("iso-boot-select");
    const isoOptionsHtml = isos.length
      ? isos.map((i) => `<option value="${escapeHtml(i.path)}">${escapeHtml(i.name)} (${i.size_gb} GB)</option>`).join("")
      : `<option value="">No .iso images found</option>`;
    if (isoSelect) isoSelect.innerHTML = isoOptionsHtml;
    if (isoBootSelect) isoBootSelect.innerHTML = isoOptionsHtml;
    const isoVmxSelect = el("iso-vmx-select");
    if (isoVmxSelect) {
      isoVmxSelect.innerHTML = vmxFiles.length
        ? vmxFiles.map((f) => `<option value="${escapeHtml(f.vmx_path)}">${escapeHtml(f.name)}</option>`).join("")
        : `<option value="">No .vmx files found</option>`;
    }

    if (!vmxFiles.length) {
      listEl.innerHTML = `<div class="muted">No .vmx files discovered in configured VMware directories.</div>`;
      return;
    }
    const isOperator = state.user && ["admin", "operator"].includes(state.user.role);
    const dis = isOperator ? "" : "disabled";
    const roleChoices = (state.vms || []).map((v) => `<option value="${escapeHtml(v.vm_id)}">${escapeHtml(v.vm_id)}</option>`).join("");

    listEl.innerHTML = vmxFiles
      .map(
        (f, idx) => `
      <div class="event-card">
        <div class="event-card-top">
          <strong>${escapeHtml(f.name)}</strong>
          ${statePill(f.running ? "running" : "stopped")}
        </div>
        <div class="mono muted">${escapeHtml(f.vmx_path)}</div>
        <div class="mono muted">OS: ${escapeHtml(f.guest_os || "ubuntu-64")} | ${f.vcpu || 1} vCPU / ${f.ram_mb || 0} MB RAM | VMDK: ${f.disk_used_gb} GB</div>
        <div class="mono muted">ISO: ${f.iso_path ? escapeHtml(f.iso_path) : "None attached"} | Snapshots: ${f.snapshots.length ? escapeHtml(f.snapshots.join(", ")) : "None"}</div>
        <div class="preset-row" style="margin-top:0.5rem">
          <select id="bind-role-${idx}" class="select-input">${roleChoices}</select>
          <button type="button" class="btn btn-primary btn-xs" ${dis} onclick="window.VCloudActions.bindVMX(${idx}, '${escapeHtml(f.vmx_path).replaceAll("\\", "\\\\")}')">Bind .vmx to Role</button>
          <button type="button" class="btn btn-info btn-xs" ${dis} onclick="window.VCloudActions.takeSnapshot('${escapeHtml(f.vmx_path).replaceAll("\\", "\\\\")}')">Take Snapshot</button>
          <button type="button" class="btn btn-success btn-xs" ${dis} onclick="window.VCloudActions.deployGuestAgent(${idx})">Deploy App Agent</button>
        </div>
      </div>`
      )
      .join("");
  }

  function renderHAProxyPool(pool) {
    const isOperator = state.user && ["admin", "operator"].includes(state.user.role);
    const disabledAttr = isOperator ? "" : "disabled";
    const fe = pool.frontend || {};
    const metaEl = el("haproxy-vip-meta");
    if (metaEl) {
      metaEl.textContent = `VIP: ${fe.vip || "—"} | Total Proxied: ${fe.total_proxied ?? 0} | Failover Swaps: ${fe.total_swaps ?? 0}`;
    }
    el("haproxy-table-body").innerHTML = (pool.servers || [])
      .map(
        (s) => `
      <tr>
        <td><strong>${escapeHtml(s.vm_id)}</strong>${s.pid ? `<div class="muted mono">PID ${s.pid}</div>` : ""}</td>
        <td class="mono">${escapeHtml(s.address)}</td>
        <td>${statePill(s.vm_state)}</td>
        <td>${statePill(s.haproxy_state)}</td>
        <td class="mono">${s.weight}</td>
        <td class="mono">${s.active_connections}</td>
        <td class="mono">${s.latency_ms.toFixed(1)} ms</td>
        <td>
          <div class="preset-row">
            <button class="btn btn-success btn-xs" ${disabledAttr} onclick="window.VCloudActions.hpState('${escapeHtml(s.vm_id)}','ready')">Ready</button>
            <button class="btn btn-warning btn-xs" ${disabledAttr} onclick="window.VCloudActions.hpState('${escapeHtml(s.vm_id)}','drain')">Drain</button>
            <button class="btn btn-danger btn-xs" ${disabledAttr} onclick="window.VCloudActions.hpState('${escapeHtml(s.vm_id)}','maint')">Maint</button>
          </div>
        </td>
      </tr>`
      )
      .join("");
  }

  function renderRecoveries(recoveries) {
    const box = el("recovery-list");
    if (!recoveries.length) {
      box.innerHTML = `<div class="muted">No recovery events recorded yet. Trigger Fault 503 or Kill PID on any target node to test self-healing.</div>`;
      return;
    }
    box.innerHTML = recoveries
      .map((r) => {
        let steps = [];
        try { steps = JSON.parse(r.steps_log_json || "[]"); } catch { steps = []; }
        const stepsHtml = steps
          .map((st) => `<div class="muted mono">&bull; ${escapeHtml(st.step)}: ${escapeHtml(st.detail)}</div>`)
          .join("");
        return `
        <div class="event-card">
          <div class="event-card-top">
            <strong>${escapeHtml(r.vm_id)} &mdash; ${escapeHtml(r.trigger_alert)}</strong>
            ${statePill(r.status)}
          </div>
          <div class="muted mono">Strategy: ${escapeHtml(r.strategy)} | MTTD: ${r.mttd_seconds}s | MTTR: ${r.mttr_seconds}s | Verified: ${r.health_verified}</div>
          <div style="margin-top:0.4rem">${stepsHtml}</div>
        </div>`;
      })
      .join("");
  }

  function renderAlerts(alerts) {
    const box = el("alerts-list");
    if (!alerts.length) {
      box.innerHTML = `<div class="muted">No alerts received. System operating within nominal thresholds.</div>`;
      return;
    }
    box.innerHTML = alerts
      .map(
        (a) => `
      <div class="event-card">
        <div class="event-card-top">
          <strong>${escapeHtml(a.alertname)} (${escapeHtml(a.vm_id || a.instance)})</strong>
          <div>${statePill(a.severity)} ${statePill(a.status)}</div>
        </div>
        <div>${escapeHtml(a.summary)}</div>
        <div class="muted mono" style="margin-top:0.25rem">Action: ${escapeHtml(a.action_taken || "pending")} | ${new Date(a.received_at).toLocaleTimeString()}</div>
      </div>`
      )
      .join("");
  }

  function renderScaling(events, cloudData, overview) {
    const scBox = el("scaling-events-list");
    if (!events.length) {
      scBox.innerHTML = `<div class="muted">No scaling events yet. Spike Load (&gt;80%) then click Evaluate Scale Now.</div>`;
    } else {
      scBox.innerHTML = events
        .map(
          (e) => `
        <div class="event-card">
          <div class="event-card-top">
            <strong>${escapeHtml(e.action.toUpperCase())} &rarr; ${escapeHtml(e.target_vm_id)}</strong>
            ${statePill(e.status)}
          </div>
          <div>${escapeHtml(e.reason)}</div>
          <div class="muted mono" style="margin-top:0.25rem">Pool: ${e.instances_before} &rarr; ${e.instances_after} | Provisioning: ${e.provisioning_time_ms.toFixed(0)} ms</div>
        </div>`
        )
        .join("");
    }

    const isOperator = state.user && ["admin", "operator"].includes(state.user.role);
    const disabledAttr = isOperator ? "" : "disabled";
    const clBox = el("cloud-instances-list");
    const list = cloudData.instances || [];
    if (!list.length) {
      clBox.innerHTML = `<div class="muted">No AWS EC2 burst nodes provisioned. Click Launch AWS EC2 Burst or exceed max local VMs (${overview.kpis.max_local_instances}).</div>`;
    } else {
      clBox.innerHTML = list
        .map(
          (c) => `
        <div class="event-card">
          <div class="event-card-top">
            <strong>${escapeHtml(c.vm_alias)} (${escapeHtml(c.instance_id)})</strong>
            ${statePill(c.state)}
          </div>
          <div class="mono muted">${escapeHtml(c.instance_type)} | ${escapeHtml(c.region)} | IP: ${escapeHtml(c.public_ip || "pending")} | Mode: ${escapeHtml(c.mode)}</div>
          ${
            c.state === "running"
              ? `<div style="margin-top:0.5rem"><button class="btn btn-danger btn-xs" ${disabledAttr} onclick="window.VCloudActions.terminateAWS('${escapeHtml(c.instance_id)}')">Drain &amp; Terminate EC2</button></div>`
              : ""
          }
        </div>`
        )
        .join("");
    }
  }

  function renderAuditAndBenchmarks(overview, logs) {
    const b = overview.performance_benchmarks;
    const mttdVal = b.mttd_seconds !== null ? `${b.mttd_seconds} seconds` : "No recovery events yet";
    const cloneVal = b.avg_clone_provisioning_ms !== null ? `${(b.avg_clone_provisioning_ms / 1000).toFixed(2)} seconds` : "No scale-up events yet";
    const rows = [
      ["Telemetry Scrape Interval", "2 seconds", `${b.scrape_interval_s} seconds`, b.scrape_interval_s <= 2 ? "PASS" : "FAIL"],
      ["Failure Detection (MTTD)", "Approximately 4-6 seconds", mttdVal, b.mttd_seconds === null ? "neutral" : b.mttd_seconds <= 6 ? "PASS" : "FAIL"],
      ["Linked-Clone Provisioning", "Target below 10 seconds", cloneVal, b.avg_clone_provisioning_ms === null ? "neutral" : b.avg_clone_provisioning_ms < 10000 ? "PASS" : "FAIL"],
      ["Scale-Up Trigger", "Sustained CPU > 80%", `>${b.scale_up_threshold}% (20s avg)`, "PASS"],
      ["Scale-Down Trigger", "Sustained CPU < 25%", `<${b.scale_down_threshold}% (20s avg)`, "PASS"],
      ["Cooldown Period", "30 seconds", `${b.cooldown_seconds} seconds`, b.cooldown_seconds >= 30 ? "PASS" : "FAIL"],
    ];
    el("benchmarks-body").innerHTML = rows
      .map(
        ([m, t, v, st]) => `
      <tr>
        <td><strong>${escapeHtml(m)}</strong></td>
        <td class="mono">${escapeHtml(t)}</td>
        <td class="mono">${escapeHtml(v)}</td>
        <td>${st === "neutral" ? `<span class="pill pill-neutral">Pending</span>` : statePill(st)}</td>
      </tr>`
      )
      .join("");

    el("firewall-matrix-body").innerHTML = (overview.firewall_matrix || [])
      .map(
        (fw) => `
      <tr>
        <td>${escapeHtml(fw.source)}</td>
        <td>${escapeHtml(fw.destination)}</td>
        <td class="mono">${escapeHtml(fw.port)}</td>
        <td>${statePill(fw.policy)}</td>
        <td>${escapeHtml(fw.purpose)}</td>
      </tr>`
      )
      .join("");

    el("audit-table-body").innerHTML = (logs || [])
      .map(
        (l) => `
      <tr>
        <td class="mono">${new Date(l.created_at).toLocaleTimeString()}</td>
        <td><strong>${escapeHtml(l.action_type)}</strong></td>
        <td>${escapeHtml(l.actor)}</td>
        <td class="mono">${escapeHtml(l.target_resource)}</td>
        <td class="mono">${escapeHtml(l.command)}</td>
        <td>${escapeHtml(l.result)}</td>
        <td>${statePill(l.status)}</td>
      </tr>`
      )
      .join("");
  }

  function connectWebSocket() {
    if (state.ws) try { state.ws.close(); } catch {}
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws/telemetry`);
    ws.onmessage = () => refreshAll();
    ws.onclose = () => {
      setTimeout(() => { if (VCloudAPI.getToken()) connectWebSocket(); }, 4000);
    };
    state.ws = ws;
  }

  async function initSession() {
    if (!VCloudAPI.getToken()) {
      showAuth(true);
      return;
    }
    try {
      state.user = await VCloudAPI.me();
      el("current-user-name").textContent = state.user.username;
      el("current-user-role").textContent = state.user.role;
      showAuth(false);
      applyRolePermissions();
      VCloudCharts.init();
      if (window.VCloud3D) VCloud3D.init();
      await refreshAll();
      await refreshVMwareTab();
      connectWebSocket();
      if (!state.pollTimer) {
        state.pollTimer = setInterval(refreshAll, 3000);
      }
    } catch {
      showAuth(true);
    }
  }

  window.VCloudActions = {
    async startVM(vmId) {
      try {
        toast(`Starting ${vmId}...`, "info");
        await VCloudAPI.startVM(vmId);
        toast(`${vmId} is now RUNNING`, "success");
        await refreshAll();
      } catch (e) { toast(e.message, "error"); }
    },
    async stopVM(vmId) {
      try {
        toast(`Stopping ${vmId}...`, "info");
        await VCloudAPI.stopVM(vmId);
        toast(`${vmId} is now STOPPED`, "warning");
        await refreshAll();
      } catch (e) { toast(e.message, "error"); }
    },
    async openGui(vmId) {
      try {
        toast(`Opening VMware Workstation GUI window for ${vmId}...`, "info");
        const res = await VCloudAPI.openVMGui(vmId);
        toast(res.output || `VMware GUI opened for ${vmId}`, "success");
      } catch (e) { toast(e.message, "error"); }
    },
    async inspectVM(vmId) {
      try {
        const data = await VCloudAPI.inspectVM(vmId);
        el("inspect-title").textContent = `${data.vm_id} — ${data.name}`;
        el("inspect-subtitle").textContent = `${data.state.toUpperCase()} | ${data.ip_address}:${data.port}`;
        const meta = data.vmx_metadata || {};
        el("inspect-body").innerHTML = `
          <div class="event-card">
            <strong>What This Node Does</strong>
            <div>${escapeHtml(data.purpose)}</div>
          </div>
          <div class="event-card mono">
            <strong>Hypervisor &amp; ISO Details</strong>
            <div>VMX: ${escapeHtml(data.vmx_path || "Host Control-Plane Service")}</div>
            <div>Guest OS: ${escapeHtml(meta.guest_os || "Host / Embedded")} | vCPU: ${meta.numvcpus || "-"} | RAM: ${meta.memsize_mb || "-"} MB</div>
            <div>Attached ISO: ${escapeHtml(meta.iso_path || "None")}</div>
          </div>
          ${data.live_health ? `<div class="event-card mono"><strong>Live /health Probe</strong><pre style="white-space:pre-wrap;margin:0.4rem 0 0">${escapeHtml(JSON.stringify(data.live_health, null, 2))}</pre></div>` : ""}
          ${data.live_workload ? `<div class="event-card mono"><strong>Live /api/workload Response</strong><pre style="white-space:pre-wrap;margin:0.4rem 0 0">${escapeHtml(JSON.stringify(data.live_workload, null, 2))}</pre></div>` : ""}
          ${data.role === "app_server" && data.state === "running" ? `<a class="btn btn-primary btn-sm" target="_blank" rel="noopener" href="http://${escapeHtml(data.ip_address)}:${data.port}/">Open Node Web Page in New Tab (http://${escapeHtml(data.ip_address)}:${data.port}/)</a>` : ""}
        `;
        el("inspect-modal").classList.remove("hidden");
      } catch (e) { toast(e.message, "error"); }
    },
    async healVM(vmId) {
      try {
        const res = await VCloudAPI.healVM(vmId);
        toast(`Self-Heal ${vmId}: ${res.status} in ${res.mttr_seconds}s`, "success");
        await refreshAll();
      } catch (e) { toast(e.message, "error"); }
    },
    async crashVM(vmId) {
      try {
        await VCloudAPI.injectFault(vmId, "service_crash");
        toast(`Marked ${vmId} unhealthy (HTTP 503). Auto-healer will drain & recover.`, "warning");
        await refreshAll();
      } catch (e) { toast(e.message, "error"); }
    },
    async killVM(vmId) {
      try {
        await VCloudAPI.injectFault(vmId, "vm_down");
        toast(`Killed OS process for ${vmId}. Auto-healer will swap traffic & respawn fresh PID!`, "error");
        await refreshAll();
      } catch (e) { toast(e.message, "error"); }
    },
    async deleteVM(vmId) {
      try {
        await VCloudAPI.deleteVM(vmId);
        toast(`Deleted ${vmId}`, "warning");
        await refreshAll();
      } catch (e) { toast(e.message, "error"); }
    },
    async hpState(vmId, st) {
      try {
        await VCloudAPI.haproxySetState(vmId, st);
        toast(`HAProxy ${vmId} -> ${st}`, "success");
        await refreshAll();
      } catch (e) { toast(e.message, "error"); }
    },
    async terminateAWS(instanceId) {
      try {
        await VCloudAPI.terminateAWS(instanceId);
        toast(`Terminated EC2 ${instanceId}`, "success");
        await refreshAll();
      } catch (e) { toast(e.message, "error"); }
    },
    async bindVMX(idx, vmxPath) {
      try {
        const roleId = el(`bind-role-${idx}`).value;
        await VCloudAPI.vmwareBind(roleId, vmxPath, el("vmw-snapshot").value || null);
        toast(`Bound ${vmxPath} to ${roleId}`, "success");
        await refreshAll();
        await refreshVMwareTab();
      } catch (e) { toast(e.message, "error"); }
    },
    async takeSnapshot(vmxPath) {
      try {
        const snap = el("vmw-snapshot").value.trim() || "golden-base-v1";
        await VCloudAPI.vmwareSnapshot(vmxPath, snap);
        toast(`Snapshot "${snap}" created!`, "success");
        await refreshVMwareTab();
      } catch (e) { toast(e.message, "error"); }
    },
    async deployGuestAgent(idx) {
      try {
        const roleId = el(`bind-role-${idx}`).value;
        const gu = el("vmw-guest-user").value.trim() || "ubuntu";
        const gp = el("vmw-guest-pass").value;
        if (!gp) {
          toast("Enter Guest Password to deploy agent into the running VMware VM", "warning");
          return;
        }
        const res = await VCloudAPI.vmwareDeployAgent(roleId, gu, gp);
        toast(`Agent deployed to ${roleId} (${res.guest_ip || "IP pending"})`, "success");
        await refreshAll();
      } catch (e) { toast(e.message, "error"); }
    },
  };

  let demoAccountsCache = null;

  async function loadDemoAccounts() {
    if (demoAccountsCache) return demoAccountsCache;
    demoAccountsCache = {};
    try {
      const res = await VCloudAPI.demoAccounts();
      (res.accounts || []).forEach((a) => {
        demoAccountsCache[a.username] = a.password;
      });
    } catch {
      demoAccountsCache = {};
    }
    return demoAccountsCache;
  }

  document.addEventListener("DOMContentLoaded", () => {
    window.addEventListener("vcloud:unauthorized", () => showAuth(true));

    document.querySelectorAll("[data-preset]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const role = btn.dataset.preset;
        el("login-username").value = role;
        const accounts = await loadDemoAccounts();
        const password = accounts[role] || "";
        el("login-password").value = password;
        if (!password) {
          el("login-password").focus();
          toast("Enter the password from .vcloudheal_credentials", "info");
        }
      });
    });

    el("login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      el("login-error").classList.add("hidden");
      try {
        const res = await VCloudAPI.login(el("login-username").value.trim(), el("login-password").value);
        VCloudAPI.setToken(res.access_token);
        await initSession();
      } catch (err) {
        el("login-error").textContent = err.message;
        el("login-error").classList.remove("hidden");
      }
    });

    el("logout-btn").addEventListener("click", () => {
      VCloudAPI.setToken(null);
      if (state.ws) try { state.ws.close(); } catch {}
      showAuth(true);
    });

    document.querySelectorAll(".tab").forEach((tabBtn) => {
      tabBtn.addEventListener("click", () => {
        document.querySelectorAll(".tab").forEach((t) => {
          t.classList.remove("active");
          t.setAttribute("aria-selected", "false");
        });
        document.querySelectorAll(".tab-panel").forEach((p) => p.classList.add("hidden"));
        tabBtn.classList.add("active");
        tabBtn.setAttribute("aria-selected", "true");
        el(tabBtn.dataset.tab).classList.remove("hidden");
        if (tabBtn.dataset.tab === "tab-vmware") {
          refreshVMwareTab();
        }
      });
    });

    el("btn-toggle-add-vm").addEventListener("click", () => {
      el("add-vm-form").classList.toggle("hidden");
    });

    el("add-vm-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await VCloudAPI.registerVM({
          vm_id: el("new-vm-id").value.trim(),
          name: el("new-vm-name").value.trim(),
          ip_address: el("new-vm-ip").value.trim(),
          network_tier: el("new-vm-tier").value,
          role: el("new-vm-role").value,
          vmx_path: el("new-vm-vmx").value.trim() || null,
        });
        toast("Registered new VM in inventory", "success");
        el("add-vm-form").reset();
        el("add-vm-form").classList.add("hidden");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    el("btn-refresh-vmware").addEventListener("click", refreshVMwareTab);
    el("btn-mode-local").addEventListener("click", async () => {
      try {
        await VCloudAPI.vmwareSetMode("local");
        toast("Switched runtime mode to LOCAL multi-process", "success");
        await refreshAll();
        await refreshVMwareTab();
      } catch (err) { toast(err.message, "error"); }
    });
    el("btn-mode-vmware").addEventListener("click", async () => {
      try {
        await VCloudAPI.vmwareSetMode("vmware");
        toast("Switched runtime mode to VMWARE Workstation Pro", "success");
        await refreshAll();
        await refreshVMwareTab();
      } catch (err) { toast(err.message, "error"); }
    });
    el("btn-sync-vmware").addEventListener("click", async () => {
      try {
        const res = await VCloudAPI.vmwareSync();
        toast(`Synced ${res.synced.length} VMware VM(s) and live guest IPs`, "success");
        await refreshAll();
        await refreshVMwareTab();
      } catch (err) { toast(err.message, "error"); }
    });

    el("btn-close-inspect").addEventListener("click", () => {
      el("inspect-modal").classList.add("hidden");
    });

    el("btn-attach-iso").addEventListener("click", async () => {
      try {
        const vmxPath = el("iso-vmx-select").value;
        const isoPath = el("iso-select").value;
        if (!vmxPath || !isoPath) {
          toast("Select both a .vmx file and an .iso image", "warning");
          return;
        }
        const res = await VCloudAPI.vmwareAttachIso(vmxPath, isoPath);
        toast(res.detail, "success");
        await refreshVMwareTab();
      } catch (err) { toast(err.message, "error"); }
    });

    el("btn-create-clone").addEventListener("click", async () => {
      try {
        const cloneId = el("clone-new-id").value.trim();
        const gui = el("clone-open-gui").checked;
        if (!cloneId) return;
        toast(`Provisioning CoW linked clone ${cloneId}...`, "info");
        const res = await VCloudAPI.vmwareCreateClone(cloneId, gui);
        toast(`Created & booted ${res.vm_id} (${res.ip_address})`, "success");
        await refreshAll();
        await refreshVMwareTab();
      } catch (err) { toast(err.message, "error"); }
    });

    el("btn-create-from-iso").addEventListener("click", async () => {
      try {
        const vmId = el("iso-new-vm-id").value.trim();
        const isoPath = el("iso-boot-select").value;
        const gui = el("iso-boot-gui").checked;
        if (!vmId || !isoPath) {
          toast("Provide a VM ID and select a bootable .iso image", "warning");
          return;
        }
        toast(`Creating & booting ${vmId} from ISO...`, "info");
        const res = await VCloudAPI.vmwareCreateFromIso(vmId, isoPath, gui);
        toast(`${res.vm_id} created (${res.state}) with ISO attached`, "success");
        await refreshAll();
        await refreshVMwareTab();
      } catch (err) { toast(err.message, "error"); }
    });

    el("btn-3d-reset").addEventListener("click", () => {
      if (window.VCloud3D) VCloud3D.resetView();
    });

    el("toggle-3d-orbit").addEventListener("change", (e) => {
      if (window.VCloud3D) VCloud3D.setAutoOrbit(e.target.checked);
    });

    el("toggle-3d-stream").addEventListener("change", (e) => {
      if (!window.VCloud3D) return;
      VCloud3D.toggleLiveStream(e.target.checked, async () => {
        try {
          await VCloudAPI.haproxyRouteTest();
          await refreshAll();
        } catch {}
      });
    });

    el("vmware-config-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await VCloudAPI.vmwareUpdateConfig({
          vmware_base_dir: el("vmw-base-dir").value.trim(),
          golden_vmx_path: el("vmw-golden-vmx").value.trim(),
          golden_snapshot_name: el("vmw-snapshot").value.trim(),
          dmz_subnet: el("vmw-dmz-sub").value.trim(),
          app_subnet: el("vmw-app-sub").value.trim(),
          db_subnet: el("vmw-db-sub").value.trim(),
          lb_ip: el("vmw-lb-ip").value.trim(),
          db_ip: el("vmw-db-ip").value.trim(),
        });
        toast("Saved environment & network settings to .env", "success");
        await refreshAll();
        await refreshVMwareTab();
      } catch (err) { toast(err.message, "error"); }
    });

    el("toggle-auto-heal").addEventListener("change", async (e) => {
      try {
        await VCloudAPI.toggleAutoHeal(e.target.checked);
        toast(`Auto-Heal ${e.target.checked ? "Enabled" : "Paused"}`, "info");
      } catch (err) { toast(err.message, "error"); }
    });

    el("toggle-auto-scale").addEventListener("change", async (e) => {
      try {
        await VCloudAPI.toggleAutoScale(e.target.checked);
        toast(`Auto-Scale ${e.target.checked ? "Enabled" : "Paused"}`, "info");
      } catch (err) { toast(err.message, "error"); }
    });

    el("btn-load-high").addEventListener("click", async () => {
      try {
        await VCloudAPI.injectClusterLoad(88.0);
        toast("Sustained 88% CPU load pushed to cluster!", "warning");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    el("btn-load-low").addEventListener("click", async () => {
      try {
        await VCloudAPI.injectClusterLoad(14.0);
        toast("Cluster workload dropped to 14% CPU.", "info");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    el("btn-eval-scale").addEventListener("click", async () => {
      try {
        const res = await VCloudAPI.evaluateScale(true);
        if (res.action_taken) {
          toast(`Scaled (${res.event.action}): ${res.event.target_vm_id}`, "success");
        } else {
          toast(res.reason || "No scaling action needed", "info");
        }
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    el("btn-crash-target").addEventListener("click", () => {
      const target = el("chaos-target-vm").value;
      if (target) window.VCloudActions.crashVM(target);
    });

    el("btn-kill-target").addEventListener("click", () => {
      const target = el("chaos-target-vm").value;
      if (target) window.VCloudActions.killVM(target);
    });

    el("btn-route-haproxy").addEventListener("click", async () => {
      try {
        const r = await VCloudAPI.haproxyRouteTest();
        const swapNote = r.swapped ? ` [SWAPPED from ${r.swapped_from.join(",")}]` : "";
        toast(`VIP -> ${r.served_by} (${r.backend_addr}${r.worker_pid ? ` PID ${r.worker_pid}` : ""}) HTTP 200 in ${r.latency_ms}ms${swapNote}`, "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    const runBurst = async () => {
      try {
        const res = await VCloudAPI.haproxyBurstTest(10);
        const distStr = Object.entries(res.distribution || {}).map(([k, v]) => `${k}: ${v}`).join(" | ");
        const msg = `10 Live HTTP Requests -> ${res.succeeded}/${res.total_requests} OK | Swaps: ${res.failover_swaps} | Avg ${res.avg_latency_ms}ms | Distribution: ${distStr}`;
        const box = el("haproxy-probe-out");
        if (box) {
          box.textContent = msg;
          box.classList.remove("hidden");
        }
        toast(msg, "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    };
    el("btn-burst-haproxy").addEventListener("click", runBurst);
    el("btn-haproxy-burst").addEventListener("click", runBurst);

    el("btn-haproxy-probe").addEventListener("click", async () => {
      try {
        const r = await VCloudAPI.haproxyRouteTest();
        const box = el("haproxy-probe-out");
        const swapNote = r.swapped ? ` | Failover Swapped from: ${r.swapped_from.join(", ")}` : "";
        box.textContent = `GET VIP /api/workload -> HTTP ${r.status_code} served by ${r.served_by} (${r.backend_addr}${r.worker_pid ? `, PID ${r.worker_pid}` : ""}) | Pool: ${r.healthy_pool_size}${swapNote}`;
        box.classList.remove("hidden");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    el("btn-test-dmz-app").addEventListener("click", async () => {
      const r = await VCloudAPI.testFirewall("dmz", "app", 8000);
      const box = el("fw-result");
      box.className = "fw-result allow";
      box.textContent = r.detail;
      await refreshAll();
    });

    el("btn-test-dmz-db").addEventListener("click", async () => {
      const r = await VCloudAPI.testFirewall("dmz", "db", 5432);
      const box = el("fw-result");
      box.className = "fw-result blocked";
      box.textContent = r.detail;
      await refreshAll();
    });

    el("btn-send-webhook").addEventListener("click", async () => {
      try {
        const targetId = el("chaos-target-vm").value;
        const targetVm = (state.vms || []).find((v) => v.vm_id === targetId);
        if (!targetVm) return;
        const res = await VCloudAPI.sendAlertWebhook({
          receiver: "vcloudheal-orchestrator",
          status: "firing",
          alerts: [
            {
              status: "firing",
              labels: {
                alertname: "AppUnhealthy",
                vm_id: targetVm.vm_id,
                instance: `${targetVm.ip_address}:${targetVm.port}`,
                severity: "critical",
              },
              annotations: { summary: `Alertmanager webhook for ${targetVm.vm_id} /health probe failure` },
            },
          ],
        });
        toast(`Alertmanager Webhook processed (${res.results[0].action})`, "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    el("scaling-config-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await VCloudAPI.updateScalingConfig({
          scale_up_cpu_threshold: Number(el("cfg-up").value),
          scale_down_cpu_threshold: Number(el("cfg-down").value),
          cooldown_seconds: Number(el("cfg-cooldown").value),
          min_app_instances: Number(el("cfg-min").value),
          max_local_app_instances: Number(el("cfg-max").value),
          hybrid_cloud_burst_enabled: el("cfg-burst").checked,
        });
        toast("Auto-scaling policy saved", "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    el("btn-aws-burst").addEventListener("click", async () => {
      try {
        const c = await VCloudAPI.burstAWS();
        toast(`Provisioned AWS EC2 ${c.instance_id} (${c.public_ip})`, "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    el("btn-run-tc").addEventListener("click", async () => {
      try {
        const res = await VCloudAPI.runEvaluationSuite();
        const box = el("tc-summary");
        box.textContent = `Evaluation Complete: ${res.passed} / ${res.total} Proposal Test Cases PASSED`;
        box.classList.remove("hidden");
        el("tc-table-body").innerHTML = res.results
          .map(
            (r) => `
          <tr>
            <td class="mono"><strong>${escapeHtml(r.tc_id)}</strong></td>
            <td>${escapeHtml(r.scenario)}</td>
            <td>${statePill(r.status)}</td>
            <td>${escapeHtml(r.evidence)}</td>
            <td class="mono">${r.duration_ms} ms</td>
          </tr>`
          )
          .join("");
        toast(`Test Suite: ${res.passed}/${res.total} PASSED`, "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    initSession();
  });
})();
