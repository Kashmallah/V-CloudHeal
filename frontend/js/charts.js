// Chart.js live telemetry visualizations with native HTML5 Canvas offline fallback

window.VCloudCharts = {
  cpuChart: null,
  vmChart: null,

  init() {
    if (typeof window.Chart === "undefined") {
      return;
    }
    Chart.defaults.color = "#93a4bd";
    Chart.defaults.borderColor = "rgba(37, 51, 73, 0.7)";

    const cpuCtx = document.getElementById("cpu-chart");
    if (cpuCtx && !this.cpuChart) {
      this.cpuChart = new Chart(cpuCtx, {
        type: "line",
        data: {
          labels: [],
          datasets: [
            {
              label: "Cluster CPU %",
              data: [],
              borderColor: "#38bdf8",
              backgroundColor: "rgba(56, 189, 248, 0.14)",
              fill: true,
              tension: 0.3,
              borderWidth: 2,
              pointRadius: 2,
            },
            {
              label: "Scale-Up (80%)",
              data: [],
              borderColor: "#ef4444",
              borderDash: [5, 5],
              borderWidth: 1.5,
              pointRadius: 0,
            },
            {
              label: "Scale-Down (25%)",
              data: [],
              borderColor: "#22c55e",
              borderDash: [5, 5],
              borderWidth: 1.5,
              pointRadius: 0,
            },
          ],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          scales: {
            y: { min: 0, max: 100, ticks: { callback: (v) => `${v}%` } },
          },
          plugins: { legend: { position: "bottom" } },
        },
      });
    }

    const vmCtx = document.getElementById("vm-chart");
    if (vmCtx && !this.vmChart) {
      this.vmChart = new Chart(vmCtx, {
        type: "bar",
        data: {
          labels: [],
          datasets: [
            {
              label: "CPU %",
              data: [],
              backgroundColor: "rgba(56, 189, 248, 0.75)",
              borderRadius: 4,
            },
            {
              label: "Memory %",
              data: [],
              backgroundColor: "rgba(129, 140, 248, 0.75)",
              borderRadius: 4,
            },
          ],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          scales: {
            y: { min: 0, max: 100, ticks: { callback: (v) => `${v}%` } },
          },
          plugins: { legend: { position: "bottom" } },
        },
      });
    }
  },

  _drawOfflineFallback(overview, vms) {
    const cpuCanvas = document.getElementById("cpu-chart");
    if (cpuCanvas) {
      const ctx = cpuCanvas.getContext("2d");
      const w = (cpuCanvas.width = cpuCanvas.parentElement?.clientWidth || 520);
      const h = (cpuCanvas.height = 240);
      ctx.clearRect(0, 0, w, h);
      const pad = 34;
      const timeline = overview.cpu_timeline || [];
      const up = overview.performance_benchmarks?.scale_up_threshold ?? 80;
      const down = overview.performance_benchmarks?.scale_down_threshold ?? 25;

      // Grid & threshold lines
      const yFor = (pct) => h - pad - ((h - pad * 1.6) * pct) / 100;
      ctx.strokeStyle = "rgba(239, 68, 68, 0.7)";
      ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(pad, yFor(up));
      ctx.lineTo(w - 14, yFor(up));
      ctx.stroke();

      ctx.strokeStyle = "rgba(34, 197, 94, 0.7)";
      ctx.beginPath();
      ctx.moveTo(pad, yFor(down));
      ctx.lineTo(w - 14, yFor(down));
      ctx.stroke();
      ctx.setLineDash([]);

      ctx.fillStyle = "#93a4bd";
      ctx.font = "11px monospace";
      ctx.fillText(`${up}%`, 4, yFor(up) + 4);
      ctx.fillText(`${down}%`, 4, yFor(down) + 4);

      if (timeline.length > 0) {
        ctx.strokeStyle = "#38bdf8";
        ctx.lineWidth = 2;
        ctx.beginPath();
        timeline.forEach((p, idx) => {
          const x = pad + ((w - pad - 20) * idx) / Math.max(1, timeline.length - 1);
          const y = yFor(p.cpu);
          if (idx === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        ctx.stroke();
      }
    }

    const vmCanvas = document.getElementById("vm-chart");
    if (vmCanvas) {
      const ctx = vmCanvas.getContext("2d");
      const w = (vmCanvas.width = vmCanvas.parentElement?.clientWidth || 520);
      const h = (vmCanvas.height = 240);
      ctx.clearRect(0, 0, w, h);
      const active = (vms || []).filter((v) => v.role !== "golden_base");
      const slotW = (w - 40) / Math.max(1, active.length);
      active.forEach((v, i) => {
        const x = 24 + i * slotW;
        const barW = Math.min(24, slotW * 0.32);
        const cpuH = ((h - 50) * Math.min(100, v.cpu_percent)) / 100;
        const memH = ((h - 50) * Math.min(100, v.memory_percent)) / 100;
        ctx.fillStyle = "rgba(56, 189, 248, 0.85)";
        ctx.fillRect(x, h - 30 - cpuH, barW, cpuH);
        ctx.fillStyle = "rgba(129, 140, 248, 0.85)";
        ctx.fillRect(x + barW + 4, h - 30 - memH, barW, memH);
        ctx.fillStyle = "#93a4bd";
        ctx.font = "11px monospace";
        ctx.fillText(v.vm_id, x, h - 10);
      });
    }
  },

  update(overview, vms) {
    if (typeof window.Chart === "undefined") {
      this._drawOfflineFallback(overview, vms);
      return;
    }
    if (!this.cpuChart || !this.vmChart) {
      this.init();
      if (!this.cpuChart || !this.vmChart) {
        this._drawOfflineFallback(overview, vms);
        return;
      }
    }

    const timeline = overview.cpu_timeline || [];
    const up = overview.performance_benchmarks?.scale_up_threshold ?? 80;
    const down = overview.performance_benchmarks?.scale_down_threshold ?? 25;

    this.cpuChart.data.labels = timeline.map((p) => p.ts);
    this.cpuChart.data.datasets[0].data = timeline.map((p) => p.cpu);
    this.cpuChart.data.datasets[1].data = timeline.map(() => up);
    this.cpuChart.data.datasets[2].data = timeline.map(() => down);
    this.cpuChart.update();

    const activeVms = (vms || []).filter((v) => v.role !== "golden_base");
    this.vmChart.data.labels = activeVms.map((v) => v.vm_id);
    this.vmChart.data.datasets[0].data = activeVms.map((v) => v.cpu_percent);
    this.vmChart.data.datasets[1].data = activeVms.map((v) => v.memory_percent);
    this.vmChart.update();
  },
};
