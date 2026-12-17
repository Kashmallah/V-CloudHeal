// API & WebSocket client for V-CloudHeal Control Plane

const API_STORAGE_KEY = "vcloudheal_token";

window.VCloudAPI = {
  getToken() {
    return localStorage.getItem(API_STORAGE_KEY);
  },

  setToken(token) {
    if (token) {
      localStorage.setItem(API_STORAGE_KEY, token);
    } else {
      localStorage.removeItem(API_STORAGE_KEY);
    }
  },

  async request(path, options = {}) {
    const token = this.getToken();
    const headers = {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    };
    if (token) {
      headers["Authorization"] = `Bearer ${token}`;
    }
    const resp = await fetch(path, { ...options, headers });
    if (resp.status === 401) {
      this.setToken(null);
      window.dispatchEvent(new CustomEvent("vcloud:unauthorized"));
      throw new Error("Authentication required");
    }
    const text = await resp.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { detail: text };
    }
    if (!resp.ok) {
      throw new Error(data.detail || data.error || `HTTP ${resp.status}`);
    }
    return data;
  },

  login(username, password) {
    return this.request("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    });
  },

  me() { return this.request("/api/auth/me"); },
  demoAccounts() { return this.request("/api/auth/demo-accounts"); },
  overview() { return this.request("/api/dashboard/overview"); },
  listVMs() { return this.request("/api/vms"); },
  registerVM(payload) {
    return this.request("/api/vms", { method: "POST", body: JSON.stringify(payload) });
  },
  deleteVM(vmId) {
    return this.request(`/api/vms/${encodeURIComponent(vmId)}`, { method: "DELETE" });
  },
  vmwareStatus() { return this.request("/api/vmware/status"); },
  vmwareDiscover() { return this.request("/api/vmware/discover"); },
  vmwareIsos() { return this.request("/api/vmware/isos"); },
  vmwareAttachIso(vmxPath, isoPath) {
    return this.request("/api/vmware/attach-iso", {
      method: "POST",
      body: JSON.stringify({ vmx_path: vmxPath, iso_path: isoPath }),
    });
  },
  vmwareCreateClone(vmId, startGui = false) {
    return this.request("/api/vmware/create-clone", {
      method: "POST",
      body: JSON.stringify({ vm_id: vmId, start_gui: startGui }),
    });
  },
  vmwareCreateFromIso(vmId, isoPath, startGui = true) {
    return this.request("/api/vmware/create-from-iso", {
      method: "POST",
      body: JSON.stringify({ vm_id: vmId, iso_path: isoPath, start_vm: true, start_gui: startGui }),
    });
  },
  vmwareBind(vmId, vmxPath, snapshotName = null) {
    return this.request("/api/vmware/bind", {
      method: "POST",
      body: JSON.stringify({ vm_id: vmId, vmx_path: vmxPath, snapshot_name: snapshotName }),
    });
  },
  vmwareSnapshot(vmxPath, snapshotName) {
    return this.request("/api/vmware/snapshot", {
      method: "POST",
      body: JSON.stringify({ vmx_path: vmxPath, snapshot_name: snapshotName }),
    });
  },
  vmwareSetMode(mode) {
    return this.request("/api/vmware/mode", { method: "POST", body: JSON.stringify({ mode }) });
  },
  vmwareUpdateConfig(cfg) {
    return this.request("/api/vmware/config", { method: "POST", body: JSON.stringify(cfg) });
  },
  vmwareSync() {
    return this.request("/api/vmware/sync", { method: "POST" });
  },
  vmwareDeployAgent(vmId, guestUser, guestPassword) {
    return this.request("/api/vmware/deploy-agent", {
      method: "POST",
      body: JSON.stringify({ vm_id: vmId, guest_user: guestUser, guest_password: guestPassword }),
    });
  },
  startVM(vmId, gui = false) { return this.request(`/api/vms/${encodeURIComponent(vmId)}/start?gui=${gui}`, { method: "POST" }); },
  openVMGui(vmId) { return this.request(`/api/vms/${encodeURIComponent(vmId)}/open-gui`, { method: "POST" }); },
  inspectVM(vmId) { return this.request(`/api/vms/${encodeURIComponent(vmId)}/inspect`); },
  stopVM(vmId) { return this.request(`/api/vms/${encodeURIComponent(vmId)}/stop`, { method: "POST" }); },
  injectLoad(vmId, cpu) {
    return this.request(`/api/vms/${encodeURIComponent(vmId)}/inject-load`, {
      method: "POST",
      body: JSON.stringify({ cpu_percent: cpu }),
    });
  },
  injectClusterLoad(cpu) {
    return this.request("/api/vms/cluster/load", {
      method: "POST",
      body: JSON.stringify({ cpu_percent: cpu }),
    });
  },
  injectFault(vmId, faultType) {
    return this.request(`/api/vms/${encodeURIComponent(vmId)}/inject-fault`, {
      method: "POST",
      body: JSON.stringify({ fault_type: faultType }),
    });
  },
  testFirewall(source, destination, port) {
    return this.request(`/api/vms/network/test-firewall?source=${source}&destination=${destination}&port=${port}`, {
      method: "POST",
    });
  },
  healVM(vmId) { return this.request(`/api/recovery/heal/${encodeURIComponent(vmId)}`, { method: "POST" }); },
  toggleAutoHeal(enabled) { return this.request(`/api/recovery/toggle?enabled=${enabled}`, { method: "POST" }); },
  listRecoveries() { return this.request("/api/recovery/events"); },
  listAlerts() { return this.request("/api/alerts"); },
  sendAlertWebhook(payload) {
    return this.request("/api/alerts/webhook", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  scalingStatus() { return this.request("/api/scaling/status"); },
  listScalingEvents() { return this.request("/api/scaling/events"); },
  evaluateScale(bypassCooldown = false) {
    return this.request(`/api/scaling/evaluate?bypass_cooldown=${bypassCooldown}`, { method: "POST" });
  },
  toggleAutoScale(enabled) { return this.request(`/api/scaling/toggle?enabled=${enabled}`, { method: "POST" }); },
  updateScalingConfig(cfg) {
    return this.request("/api/scaling/config", { method: "PUT", body: JSON.stringify(cfg) });
  },
  haproxyPool() { return this.request("/api/haproxy/pool"); },
  haproxySetState(vmId, state, weight = null) {
    return this.request("/api/haproxy/backend/state", {
      method: "POST",
      body: JSON.stringify({ vm_id: vmId, state, weight }),
    });
  },
  haproxyRouteTest() { return this.request("/api/haproxy/test-route", { method: "POST" }); },
  haproxyBurstTest(count = 10) { return this.request(`/api/haproxy/burst-test?count=${count}`, { method: "POST" }); },
  cloudInstances() { return this.request("/api/hybrid-cloud/instances"); },
  burstAWS() { return this.request("/api/hybrid-cloud/burst", { method: "POST" }); },
  terminateAWS(instanceId) {
    return this.request(`/api/hybrid-cloud/terminate/${encodeURIComponent(instanceId)}`, { method: "POST" });
  },
  auditActions() { return this.request("/api/audit/actions"); },
  runEvaluationSuite() { return this.request("/api/tests/run-evaluation", { method: "POST" }); },
};
