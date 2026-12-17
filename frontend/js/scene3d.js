// Real-Time Interactive 3D Cluster & VM Switching Visualizer (HTML5 3D Isometric Projection)

window.VCloud3D = {
  canvas: null,
  ctx: null,
  vms: [],
  pool: null,
  yaw: -0.58,
  pitch: 0.48,
  autoOrbit: false,
  dragging: false,
  lastPointer: { x: 0, y: 0 },
  packets: [],
  switchArcs: [],
  hitRegions: [],
  lastRouteTs: 0,
  lastServedVm: null,
  switchBanner: null,
  switchBannerUntil: 0,
  rafId: null,
  liveStreamTimer: null,

  init() {
    this.canvas = document.getElementById("cluster-3d-canvas");
    if (!this.canvas) return;
    this.ctx = this.canvas.getContext("2d");

    const onDown = (e) => {
      this.dragging = true;
      this.lastPointer = { x: e.clientX, y: e.clientY };
    };
    const onMove = (e) => {
      if (!this.dragging) return;
      const dx = e.clientX - this.lastPointer.x;
      const dy = e.clientY - this.lastPointer.y;
      this.lastPointer = { x: e.clientX, y: e.clientY };
      this.yaw += dx * 0.008;
      this.pitch = Math.max(0.18, Math.min(1.15, this.pitch + dy * 0.006));
    };
    const onUp = (e) => {
      if (!this.dragging) return;
      this.dragging = false;
    };
    const onClick = (e) => {
      const rect = this.canvas.getBoundingClientRect();
      const px = e.clientX - rect.left;
      const py = e.clientY - rect.top;
      for (let i = this.hitRegions.length - 1; i >= 0; i--) {
        const h = this.hitRegions[i];
        if (Math.hypot(px - h.x, py - h.y) <= h.r) {
          if (h.vmId && window.VCloudActions?.inspectVM) {
            window.VCloudActions.inspectVM(h.vmId);
          }
          break;
        }
      }
    };

    this.canvas.addEventListener("pointerdown", onDown);
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    this.canvas.addEventListener("click", onClick);

    if (!this.rafId) {
      const tick = () => {
        this.render();
        this.rafId = requestAnimationFrame(tick);
      };
      this.rafId = requestAnimationFrame(tick);
    }
  },

  resetView() {
    this.yaw = -0.58;
    this.pitch = 0.48;
  },

  setAutoOrbit(enabled) {
    this.autoOrbit = enabled;
  },

  toggleLiveStream(enabled, dispatchFn) {
    if (this.liveStreamTimer) {
      clearInterval(this.liveStreamTimer);
      this.liveStreamTimer = null;
    }
    if (enabled && dispatchFn) {
      dispatchFn();
      this.liveStreamTimer = setInterval(dispatchFn, 1400);
    }
  },

  updateData(vms, pool) {
    this.vms = vms || [];
    this.pool = pool || null;

    const routes = pool?.frontend?.recent_routes || [];
    if (routes.length > 0) {
      // Detect newest routes since lastRouteTs
      const newOnes = routes.filter((r) => r.ts > this.lastRouteTs).reverse();
      if (newOnes.length > 0) {
        this.lastRouteTs = Math.max(...newOnes.map((r) => r.ts));
        newOnes.slice(-4).forEach((r, idx) => {
          this.spawnPacketFlow(r.served_by, r.swapped, r.swapped_from || [], idx * 0.14);
        });
      }
    }
  },

  spawnPacketFlow(targetVmId, swapped = false, swappedFrom = [], delay = 0) {
    if (!targetVmId) return;
    this.packets.push({
      targetVmId,
      progress: -delay,
      speed: 0.024,
      color: swapped ? "#f59e0b" : "#38bdf8",
    });
    if (this.packets.length > 35) {
      this.packets.shift();
    }

    if (swapped && swappedFrom.length > 0) {
      const fromId = swappedFrom[0];
      this.switchArcs.push({ fromId, toId: targetVmId, life: 1.0 });
      this.switchBanner = `FAILOVER SWITCH: ${fromId} \u2192 ${targetVmId} (0 dropped)`;
      this.switchBannerUntil = performance.now() + 3600;
    } else if (this.lastServedVm && this.lastServedVm !== targetVmId) {
      this.switchArcs.push({ fromId: this.lastServedVm, toId: targetVmId, life: 0.85 });
      this.switchBanner = `TRAFFIC SWITCHING: ${this.lastServedVm} \u2194 ${targetVmId}`;
      this.switchBannerUntil = performance.now() + 2200;
    }
    this.lastServedVm = targetVmId;
  },

  _project(x, y, z, cx, cy, scale) {
    const cyaw = Math.cos(this.yaw);
    const syaw = Math.sin(this.yaw);
    const cpitch = Math.cos(this.pitch);
    const spitch = Math.sin(this.pitch);

    // Rotate around Y (yaw)
    const rx = x * cyaw - z * syaw;
    const rz = x * syaw + z * cyaw;
    // Rotate around X (pitch)
    const ry = y * cpitch - rz * spitch;
    const depth = y * spitch + rz * cpitch;

    const persp = 520 / (520 + depth * 0.35);
    return {
      x: cx + rx * scale * persp,
      y: cy - ry * scale * persp,
      depth,
      scale: persp,
    };
  },

  _drawCube(cx, cy, scale, x, y, z, w, h, d, topCol, leftCol, rightCol, glowCol = null) {
    const ctx = this.ctx;
    const hw = w / 2;
    const hd = d / 2;
    const corners = [
      this._project(x - hw, y, z - hd, cx, cy, scale),       // 0: bottom-back-left
      this._project(x + hw, y, z - hd, cx, cy, scale),       // 1: bottom-back-right
      this._project(x + hw, y, z + hd, cx, cy, scale),       // 2: bottom-front-right
      this._project(x - hw, y, z + hd, cx, cy, scale),       // 3: bottom-front-left
      this._project(x - hw, y + h, z - hd, cx, cy, scale),   // 4: top-back-left
      this._project(x + hw, y + h, z - hd, cx, cy, scale),   // 5: top-back-right
      this._project(x + hw, y + h, z + hd, cx, cy, scale),   // 6: top-front-right
      this._project(x - hw, y + h, z + hd, cx, cy, scale),   // 7: top-front-left
    ];

    const poly = (idxs, fill, stroke = "rgba(255,255,255,0.16)") => {
      ctx.beginPath();
      ctx.moveTo(corners[idxs[0]].x, corners[idxs[0]].y);
      for (let i = 1; i < idxs.length; i++) ctx.lineTo(corners[idxs[i]].x, corners[idxs[i]].y);
      ctx.closePath();
      ctx.fillStyle = fill;
      ctx.fill();
      ctx.strokeStyle = stroke;
      ctx.lineWidth = 1;
      ctx.stroke();
    };

    if (glowCol) {
      ctx.save();
      ctx.shadowColor = glowCol;
      ctx.shadowBlur = 18;
      poly([4, 5, 6, 7], topCol, glowCol);
      ctx.restore();
    }

    // Painter's face selection based on yaw
    const faces = [
      { idxs: [3, 2, 6, 7], col: leftCol },
      { idxs: [2, 1, 5, 6], col: rightCol },
      { idxs: [0, 3, 7, 4], col: rightCol },
      { idxs: [1, 0, 4, 5], col: leftCol },
    ].map((f) => ({
      ...f,
      depth: f.idxs.reduce((s, idx) => s + corners[idx].depth, 0) / 4,
    }));
    faces.sort((a, b) => b.depth - a.depth);
    faces.slice(2).forEach((f) => poly(f.idxs, f.col));
    poly([4, 5, 6, 7], topCol, glowCol || "rgba(255,255,255,0.22)");

    return this._project(x, y + h * 0.5, z, cx, cy, scale);
  },

  _layoutNodes() {
    const nodes = [];
    const lb = this.vms.find((v) => v.role === "load_balancer");
    const db = this.vms.find((v) => v.role === "database");
    const apps = this.vms.filter((v) => v.role === "app_server" || v.role === "cloud_burst");

    nodes.push({
      id: "CLIENTS",
      label: "Users / VIP",
      sub: "HTTP :8000",
      x: -210,
      y: 0,
      z: 0,
      h: 34,
      color: "blue",
      state: "running",
      cpu: 15,
      vm: null,
    });

    nodes.push({
      id: lb ? lb.vm_id : "VM-LB",
      label: lb ? lb.vm_id : "VM-LB",
      sub: lb ? `${lb.ip_address}` : "DMZ LB",
      x: -95,
      y: 0,
      z: 0,
      h: 46,
      color: "indigo",
      state: lb?.state || "running",
      cpu: lb?.cpu_percent || 12,
      vm: lb || null,
    });

    const count = Math.max(1, apps.length);
    const spacing = 84;
    const startZ = -((count - 1) * spacing) / 2;
    apps.forEach((v, i) => {
      let col = "green";
      if (!v.is_healthy || v.state === "failed") col = "red";
      else if (v.state === "stopped") col = "slate";
      else if (v.haproxy_state === "maint" || v.haproxy_state === "drain" || v.state === "recovering") col = "amber";
      else if (v.role === "cloud_burst") col = "cyan";

      nodes.push({
        id: v.vm_id,
        label: v.vm_id,
        sub: `${v.ip_address}:${v.port}`,
        badge: v.role === "cloud_burst" ? "AWS EC2" : v.haproxy_state.toUpperCase(),
        x: 35,
        y: 0,
        z: startZ + i * spacing,
        h: 34 + Math.min(48, (v.cpu_percent || 5) * 0.48),
        color: col,
        state: v.state,
        cpu: v.cpu_percent || 0,
        vm: v,
      });
    });

    nodes.push({
      id: db ? db.vm_id : "VM-DB",
      label: db ? db.vm_id : "VM-DB",
      sub: db ? db.ip_address : "Database",
      x: 175,
      y: 0,
      z: 0,
      h: 48,
      color: "purple",
      state: db?.state || "running",
      cpu: db?.cpu_percent || 15,
      vm: db || null,
    });

    return nodes;
  },

  _palette(col) {
    const map = {
      green:  ["#22c55e", "#16a34a", "#15803d", "rgba(34, 197, 94, 0.55)"],
      amber:  ["#fbbf24", "#d97706", "#b45309", "rgba(245, 158, 11, 0.55)"],
      red:    ["#f87171", "#dc2626", "#991b1b", "rgba(239, 68, 68, 0.65)"],
      slate:  ["#64748b", "#475569", "#334155", null],
      blue:   ["#38bdf8", "#0284c7", "#0369a1", "rgba(56, 189, 248, 0.45)"],
      indigo: ["#818cf8", "#4f46e5", "#3730a3", "rgba(129, 140, 248, 0.45)"],
      cyan:   ["#22d3ee", "#0891b2", "#0e7490", "rgba(34, 211, 238, 0.55)"],
      purple: ["#a78bfa", "#7c3aed", "#5b21b6", "rgba(167, 139, 250, 0.45)"],
    };
    return map[col] || map.blue;
  },

  render() {
    if (!this.canvas || !this.ctx) return;
    const parent = this.canvas.parentElement;
    const width = parent ? parent.clientWidth : 900;
    const height = 340;
    if (this.canvas.width !== width) this.canvas.width = width;
    if (this.canvas.height !== height) this.canvas.height = height;

    if (this.autoOrbit && !this.dragging) {
      this.yaw += 0.004;
    }

    const ctx = this.ctx;
    ctx.clearRect(0, 0, width, height);

    // Subtle 3D floor grid
    const cx = width / 2;
    const cy = height * 0.58;
    const scale = Math.min(1.15, Math.max(0.72, width / 920));
    ctx.strokeStyle = "rgba(56, 189, 248, 0.09)";
    ctx.lineWidth = 1;
    for (let gx = -240; gx <= 240; gx += 60) {
      const a = this._project(gx, 0, -180, cx, cy, scale);
      const b = this._project(gx, 0, 180, cx, cy, scale);
      ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
    }
    for (let gz = -180; gz <= 180; gz += 60) {
      const a = this._project(-240, 0, gz, cx, cy, scale);
      const b = this._project(240, 0, gz, cx, cy, scale);
      ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
    }

    const nodes = this._layoutNodes();
    const nodeMap = {};
    nodes.forEach((n) => {
      n.center = this._project(n.x, n.y + n.h * 0.5, n.z, cx, cy, scale);
      n.top = this._project(n.x, n.y + n.h + 16, n.z, cx, cy, scale);
      nodeMap[n.id] = n;
    });

    // Draw 3D connection rails
    const clientN = nodeMap["CLIENTS"];
    const lbN = nodes.find((n) => n.id.includes("LB"));
    const dbN = nodes.find((n) => n.id.includes("DB"));
    const appNodes = nodes.filter((n) => n.vm && (n.vm.role === "app_server" || n.vm.role === "cloud_burst"));

    const drawLink = (a, b, stroke, dash = []) => {
      if (!a || !b) return;
      ctx.save();
      ctx.setLineDash(dash);
      ctx.strokeStyle = stroke;
      ctx.lineWidth = 1.8;
      ctx.beginPath();
      ctx.moveTo(a.center.x, a.center.y);
      ctx.lineTo(b.center.x, b.center.y);
      ctx.stroke();
      ctx.restore();
    };

    drawLink(clientN, lbN, "rgba(56, 189, 248, 0.4)");
    appNodes.forEach((app) => {
      const active = app.color === "green" || app.color === "cyan";
      drawLink(lbN, app, active ? "rgba(34, 197, 94, 0.45)" : "rgba(239, 68, 68, 0.4)", active ? [] : [5, 5]);
      drawLink(app, dbN, active ? "rgba(167, 139, 250, 0.3)" : "rgba(100, 116, 139, 0.2)", [3, 4]);
    });
    // Blocked direct DMZ -> DB link
    drawLink(lbN, dbN, "rgba(239, 68, 68, 0.35)", [4, 6]);

    // Depth-sort 3D VM cubes back-to-front
    const sorted = [...nodes].sort((a, b) => b.center.depth - a.center.depth);
    this.hitRegions = [];

    sorted.forEach((n) => {
      const [tCol, lCol, rCol, glow] = this._palette(n.color);
      const isActiveTarget = n.id === this.lastServedVm && (n.color === "green" || n.color === "cyan");
      const mid = this._drawCube(
        cx, cy, scale, n.x, n.y, n.z, 42, n.h, 42,
        tCol, lCol, rCol, isActiveTarget ? "#38bdf8" : glow
      );
      if (n.vm) {
        this.hitRegions.push({ vmId: n.vm.vm_id, x: mid.x, y: mid.y, r: 28 * mid.scale });
      }

      // Active serving pulsing ring
      if (isActiveTarget) {
        const pulseR = (28 + Math.sin(performance.now() * 0.006) * 4) * mid.scale;
        ctx.beginPath();
        ctx.arc(mid.x, mid.y, pulseR, 0, Math.PI * 2);
        ctx.strokeStyle = "rgba(56, 189, 248, 0.85)";
        ctx.lineWidth = 2;
        ctx.stroke();
      }

      // Labels
      ctx.textAlign = "center";
      ctx.fillStyle = "#eef4fc";
      ctx.font = "bold 12px monospace";
      ctx.fillText(n.label, n.top.x, n.top.y - 10);
      ctx.fillStyle = "#93a4bd";
      ctx.font = "10px monospace";
      ctx.fillText(`${n.sub}${n.badge ? ` [${n.badge}]` : ""}`, n.top.x, n.top.y + 3);
    });

    // Draw 3D Failover / Switching Arcs
    this.switchArcs = this.switchArcs.filter((a) => a.life > 0.02);
    this.switchArcs.forEach((arc) => {
      const a = nodeMap[arc.fromId];
      const b = nodeMap[arc.toId];
      if (a && b) {
        ctx.save();
        ctx.strokeStyle = `rgba(245, 158, 11, ${arc.life})`;
        ctx.lineWidth = 3;
        ctx.beginPath();
        ctx.moveTo(a.top.x, a.top.y - 18);
        const midX = (a.top.x + b.top.x) / 2;
        const midY = Math.min(a.top.y, b.top.y) - 55;
        ctx.quadraticCurveTo(midX, midY, b.top.x, b.top.y - 18);
        ctx.stroke();
        ctx.restore();
      }
      arc.life -= 0.016;
    });

    // Animate 3D Data Packets (Client -> LB -> Target App -> DB)
    this.packets = this.packets.filter((p) => p.progress <= 1.05);
    this.packets.forEach((p) => {
      p.progress += p.speed;
      if (p.progress < 0) return;
      const tgt = nodeMap[p.targetVmId];
      if (!clientN || !lbN || !tgt || !dbN) return;

      let sx, sy, ex, ey, t;
      if (p.progress < 0.33) {
        t = p.progress / 0.33;
        sx = clientN.center.x; sy = clientN.center.y;
        ex = lbN.center.x; ey = lbN.center.y;
      } else if (p.progress < 0.72) {
        t = (p.progress - 0.33) / 0.39;
        sx = lbN.center.x; sy = lbN.center.y;
        ex = tgt.center.x; ey = tgt.center.y;
      } else {
        t = (p.progress - 0.72) / 0.28;
        sx = tgt.center.x; sy = tgt.center.y;
        ex = dbN.center.x; ey = dbN.center.y;
      }
      const px = sx + (ex - sx) * t;
      const py = sy + (ey - sy) * t - Math.sin(t * Math.PI) * 18;
      ctx.save();
      ctx.fillStyle = p.color;
      ctx.shadowColor = p.color;
      ctx.shadowBlur = 12;
      ctx.beginPath();
      ctx.arc(px, py, 5, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();
    });

    // HUD Status Overlay inside 3D Canvas
    ctx.textAlign = "left";
    ctx.fillStyle = "rgba(17, 25, 39, 0.85)";
    ctx.fillRect(12, 10, 340, 28);
    ctx.strokeStyle = "rgba(56, 189, 248, 0.35)";
    ctx.strokeRect(12, 10, 340, 28);
    ctx.fillStyle = performance.now() < this.switchBannerUntil ? "#fbbf24" : "#38bdf8";
    ctx.font = "bold 11px monospace";
    const hudText =
      performance.now() < this.switchBannerUntil && this.switchBanner
        ? this.switchBanner
        : `ACTIVE ROUTE: ${this.lastServedVm || "READY"} | Drag to Orbit 3D | Click Cube to Inspect`;
    ctx.fillText(hudText, 20, 28);
  },
};
