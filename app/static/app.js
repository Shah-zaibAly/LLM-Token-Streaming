(() => {
  "use strict";

  const state = {
    meta: null,
    results: null,
    activeTab: "live",
    simData: null,
    sbData: null,
    chartMetric: "stall_ratio",
    // Playback
    rafId: null,
    playing: false,
    paused: false,
    simTime: 0,
    maxTime: 1,
    lastFrameTs: 0,
    playbackRate: 1.0,
    lastRenderedCount: { tcp: -1, eloquent: -1, full: -1 },
  };

  const $ = (id) => document.getElementById(id);

  const COL = {
    tcp: "#3b82f6",
    eloquent: "#f97316",
    fixed4: "#94a3b8",
    adaptive_only: "#a855f7",
    pacing_only: "#14b8a6",
    full: "#10b981",
  };

  const PROTO_LABELS = {
    tcp: "TCP + SSE",
    eloquent: "Eloquent-style",
    fixed4: "Fixed k=4",
    adaptive_only: "Adaptive only",
    pacing_only: "Pacing only",
    full: "Full (ours)",
  };

  // ================================================================ Tabs
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  function switchTab(tab) {
    state.activeTab = tab;
    document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
    if (tab === "results" && state.results) {
      drawResultsBarChart();
    }
    if (tab === "live" && state.simData) {
      drawTelemetryCanvas($("telemetry-canvas"), state.simData, state.simTime);
    }
    if (tab === "sandbox" && state.sbData) {
      drawTelemetryCanvas($("sandbox-canvas"), state.sbData, null);
    }
  }

  // ================================================================ Init
  async function init() {
    const [metaRes, resRes] = await Promise.all([
      fetch("/api/meta"),
      fetch("/api/results"),
    ]);
    state.meta = await metaRes.json();
    state.results = await resRes.json();

    const realCount = state.meta.traces.filter((t) => t.source === "ollama").length;
    const srcLabel = realCount > 0 ? `${realCount} real Ollama traces` : `${state.meta.traces.length} synthetic traces`;
    $("meta-badge").textContent = `${srcLabel} · 11 conditions · Tuned seeds 1000..1009`;

    populateControls();
    populateResultsTab();
    populateSandboxControls();
    // Auto-load Preset 1 (Burst-8 Stress) cleanly without forcing motion until clicked
    await runLiveSimulation({ autoPlay: false });
  }

  function populateControls() {
    // Presets
    const presetWrap = $("preset-buttons");
    presetWrap.innerHTML = "";
    state.meta.presets.forEach((p, idx) => {
      const b = document.createElement("button");
      b.className = "pill" + (idx === 0 ? " active" : "");
      b.textContent = p.label;
      b.title = p.desc;
      b.addEventListener("click", () => {
        presetWrap.querySelectorAll(".pill").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        $("live-cond").value = String(p.cond_id);
        $("live-seed").value = String(p.seed);
        $("live-trace").value = "";
        runLiveSimulation({ autoPlay: true });
      });
      presetWrap.appendChild(b);
    });

    // Conditions
    const condSel = $("live-cond");
    condSel.innerHTML = "";
    state.meta.conditions.forEach((c) => {
      const o = document.createElement("option");
      o.value = String(c.id);
      o.textContent = c.label;
      condSel.appendChild(o);
    });
    condSel.value = "7";

    // Traces
    const makeTraceOptions = (sel, includeAuto) => {
      sel.innerHTML = "";
      if (includeAuto) {
        const auto = document.createElement("option");
        auto.value = "";
        auto.textContent = "Auto (seed mod medium traces)";
        sel.appendChild(auto);
      }
      state.meta.traces.forEach((t) => {
        const o = document.createElement("option");
        o.value = t.filename;
        o.textContent = `${t.model} · ${t.length_class} #${t.run} (${t.n_tokens} tok, ${t.rate_tps} tok/s)`;
        sel.appendChild(o);
      });
    };
    makeTraceOptions($("live-trace"), true);
    makeTraceOptions($("sb-trace"), true);

    $("btn-run-live").addEventListener("click", () => runLiveSimulation({ autoPlay: true }));
    $("btn-pause-live").addEventListener("click", togglePause);
    $("btn-jump-live").addEventListener("click", jumpToEnd);
    $("live-speed").addEventListener("change", () => {
      state.playbackRate = parseFloat($("live-speed").value) || 1.0;
    });
  }

  // ================================================================ Live Demo
  function stopPlayback() {
    if (state.rafId !== null) {
      cancelAnimationFrame(state.rafId);
      state.rafId = null;
    }
    state.playing = false;
    state.paused = false;
  }

  async function runLiveSimulation({ autoPlay = true, customPayload = null } = {}) {
    stopPlayback();
    $("btn-run-live").disabled = true;
    $("btn-run-live").textContent = "Running…";
    $("live-info-bar").textContent = "Running protocols through Python backend…";

    const payload = customPayload || {
      cond_id: parseInt($("live-cond").value, 10),
      trace_file: $("live-trace").value || null,
      seed: parseInt($("live-seed").value, 10) || 0,
      driver: $("live-driver").value,
    };

    try {
      const resp = await fetch("/api/simulate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await resp.json();
      if (!resp.ok) {
        $("live-info-bar").textContent = `Error: ${data.error || resp.statusText}`;
        return;
      }
      state.simData = data;
      prepareLiveReplay(data);
      if (autoPlay) {
        startPlayback();
      } else {
        // Show final snapshot immediately so the projector looks rich on first load
        state.simTime = state.maxTime;
        renderFrame(state.maxTime);
        $("btn-pause-live").disabled = true;
        $("btn-jump-live").disabled = false;
      }
    } catch (err) {
      $("live-info-bar").textContent = `Request failed: ${err.message}`;
    } finally {
      $("btn-run-live").disabled = false;
      $("btn-run-live").textContent = "Run & Stream Live";
    }
  }

  function prepareLiveReplay(data) {
    const ti = data.trace_info;
    const cfg = data.config;
    const drv = data.driver === "real" ? "Real OS Loopback Sockets" : "Virtual-Time Simulator";
    $("live-info-bar").innerHTML =
      `<strong>${data.condition.label}</strong> · Trace: <code>${ti.filename}</code> (${ti.n_tokens} tok, ${ti.rate_tps} tok/s) · ` +
      `Seed: <code>${data.seed}</code> · Driver: <strong>${drv}</strong> · ` +
      `Tuned: <code>lf=${(cfg.loss_floor * 100).toFixed(1)}%</code>, <code>bm=${cfg.burst_mult}×</code>, ` +
      `<code>buf=(${cfg.buf_low_ms},${cfg.buf_high_ms}) ms</code>, <code>k_max=${cfg.k_max}</code>`;

    // Position buffer threshold markers (scale 0..1000 ms)
    $("thr-low-mark").style.left = `${Math.min(100, (cfg.buf_low_ms / 1000) * 100)}%`;
    $("thr-high-mark").style.left = `${Math.min(100, (cfg.buf_high_ms / 1000) * 100)}%`;

    const allFinals = ["tcp", "eloquent", "full"].map((p) => {
      const dt = data.runs[p].display_t.filter((x) => x !== null);
      return dt.length ? dt[dt.length - 1] : 1.0;
    });
    state.maxTime = Math.max(...allFinals, 0.5) + 0.05;
    state.simTime = 0;
    state.playbackRate = parseFloat($("live-speed").value) || 1.0;
    state.lastRenderedCount = { tcp: -1, eloquent: -1, full: -1 };

    ["tcp", "eloquent", "full"].forEach((p) => {
      const m = data.runs[p].metrics;
      $(`m-${p}-red`).textContent = `r${(m.redundancy ?? 0).toFixed(2)}`;
      $(`m-${p}-bytes`).textContent = `${(m.wire_bytes_per_token ?? 0).toFixed(1)}`;
      $(`m-${p}-ttft`).textContent = m.ttft_s != null ? `${(m.ttft_s * 1000).toFixed(1)} ms` : "—";
      $(`box-${p}`).textContent = "";
    });
  }

  function startPlayback() {
    stopPlayback();
    state.playing = true;
    state.paused = false;
    state.lastFrameTs = performance.now();
    $("btn-pause-live").disabled = false;
    $("btn-pause-live").textContent = "Pause";
    $("btn-jump-live").disabled = false;
    state.rafId = requestAnimationFrame(tick);
  }

  function togglePause() {
    if (!state.playing) return;
    state.paused = !state.paused;
    $("btn-pause-live").textContent = state.paused ? "Resume" : "Pause";
    if (!state.paused) {
      state.lastFrameTs = performance.now();
      state.rafId = requestAnimationFrame(tick);
    }
  }

  function jumpToEnd() {
    if (!state.simData) return;
    stopPlayback();
    state.simTime = state.maxTime;
    renderFrame(state.maxTime);
    $("btn-pause-live").disabled = true;
    $("btn-pause-live").textContent = "Pause";
  }

  function tick(now) {
    if (!state.playing || state.paused) return;
    const dt = Math.min(0.1, (now - state.lastFrameTs) / 1000.0);
    state.lastFrameTs = now;
    state.simTime += dt * state.playbackRate;
    if (state.simTime >= state.maxTime) {
      state.simTime = state.maxTime;
      renderFrame(state.simTime);
      stopPlayback();
      $("btn-pause-live").disabled = true;
      return;
    }
    renderFrame(state.simTime);
    state.rafId = requestAnimationFrame(tick);
  }

  function renderFrame(t) {
    const data = state.simData;
    if (!data) return;
    const tokens = data.tokens;
    const total = tokens.length;

    ["tcp", "eloquent", "full"].forEach((p) => {
      const run = data.runs[p];
      const dts = run.display_t;
      let count = 0;
      for (let i = 0; i < dts.length; i++) {
        if (dts[i] !== null && dts[i] <= t) count++;
        else break;
      }

      if (count !== state.lastRenderedCount[p]) {
        const box = $(`box-${p}`);
        let txt = "";
        for (let i = 0; i < count; i++) txt += tokens[i].text;
        box.textContent = txt;
        box.scrollTop = box.scrollHeight;
        state.lastRenderedCount[p] = count;
      }

      // Live stall detection
      const inStall = run.stall_events.some((ev) => t >= ev.start_t + 0.05 && t < ev.end_t);
      const passedFreezes = run.stall_events.filter((ev) => t >= ev.start_t + 0.05).length;
      const done = count >= total;
      const card = $(`card-${p}`);
      const pill = $(`status-${p}`);

      card.classList.toggle("is-stalled", inStall && !done);
      if (done) {
        pill.className = "status-pill status-done";
        pill.textContent = "DONE";
      } else if (inStall) {
        pill.className = "status-pill status-stall";
        pill.textContent = "STALL / FREEZE";
      } else {
        pill.className = "status-pill status-streaming";
        pill.textContent = "STREAMING";
      }

      $(`m-${p}-toks`).textContent = `${count}/${total}`;
      $(`m-${p}-freezes`).textContent = `${done ? run.stall_events.length : passedFreezes}`;
      const stallPct = (run.metrics.stall_ratio ?? 0) * 100;
      $(`m-${p}-stall`).textContent = `${stallPct.toFixed(2)}%`;
    });

    // Live k(t) and buffer meters for Full (ours)
    const fullRun = data.runs.full;
    const kMax = Math.max(1, data.config.k_max || 6);
    let curK = 0;
    for (const e of fullRun.k_log || []) {
      if (e.t <= t) curK = e.k;
      else break;
    }
    let curBuf = 0;
    for (const [bt, bv] of fullRun.buffer_trace || []) {
      if (bt <= t) curBuf = bv;
      else break;
    }
    $("meter-k-val").textContent = `${curK} / ${data.config.k_max}`;
    $("meter-k-fill").style.width = `${Math.min(100, (curK / kMax) * 100)}%`;
    $("meter-buf-val").textContent = `${Math.round(curBuf)} ms`;
    $("meter-buf-fill").style.width = `${Math.min(100, (curBuf / 1000) * 100)}%`;

    drawTelemetryCanvas($("telemetry-canvas"), data, t);
  }

  // ================================================================ Telemetry Canvas
  function drawTelemetryCanvas(canvas, data, playheadT) {
    const ctx = canvas.getContext("2d");
    const W = canvas.width;
    const H = canvas.height;
    ctx.clearRect(0, 0, W, H);
    ctx.fillStyle = "#0a1020";
    ctx.fillRect(0, 0, W, H);

    const ml = 56, mr = 58, mt = 18, mb = 30;
    const pw = W - ml - mr;
    const ph = H - mt - mb;

    const full = data.runs.full;
    const kLog = full.k_log || [];
    const bufTrace = full.buffer_trace || [];
    const lostTimes = full.lost_times || [];
    const tMax = Math.max(
      kLog.length ? kLog[kLog.length - 1].t : 1,
      bufTrace.length ? bufTrace[bufTrace.length - 1][0] : 1,
      1.0
    );
    const kCap = Math.max(6, data.config.k_max || 6) + 1;
    const bufMax = Math.max(600, ...bufTrace.map((x) => x[1] * 1.1), 500);

    const xOf = (t) => ml + (Math.max(0, Math.min(tMax, t)) / tMax) * pw;
    const yK = (k) => mt + ph - (Math.max(0, Math.min(kCap, k)) / kCap) * ph;
    const yB = (b) => mt + ph - (Math.max(0, Math.min(bufMax, b)) / bufMax) * ph;

    // Grid
    ctx.strokeStyle = "#1c2742";
    ctx.lineWidth = 1;
    for (let i = 0; i <= 4; i++) {
      const y = mt + (ph * i) / 4;
      ctx.beginPath(); ctx.moveTo(ml, y); ctx.lineTo(ml + pw, y); ctx.stroke();
    }

    // Dropped forward DATA packet bursts
    ctx.fillStyle = "rgba(239, 68, 68, 0.28)";
    for (const lt of lostTimes) {
      const x = xOf(lt);
      ctx.fillRect(x - 1.5, mt, 3, ph);
    }

    // Buffer thresholds
    ctx.save();
    ctx.setLineDash([4, 4]);
    ctx.lineWidth = 1;
    ctx.strokeStyle = "rgba(239,68,68,0.55)";
    ctx.beginPath(); ctx.moveTo(ml, yB(data.config.buf_low_ms)); ctx.lineTo(ml + pw, yB(data.config.buf_low_ms)); ctx.stroke();
    ctx.strokeStyle = "rgba(59,130,246,0.55)";
    ctx.beginPath(); ctx.moveTo(ml, yB(data.config.buf_high_ms)); ctx.lineTo(ml + pw, yB(data.config.buf_high_ms)); ctx.stroke();
    ctx.restore();

    // Buffer curve (amber)
    if (bufTrace.length > 1) {
      ctx.strokeStyle = "#f59e0b";
      ctx.lineWidth = 2;
      ctx.beginPath();
      bufTrace.forEach(([bt, bv], i) => {
        const x = xOf(bt), y = yB(bv);
        if (i === 0) ctx.moveTo(x, y);
        else { ctx.lineTo(x, yB(bufTrace[i - 1][1])); ctx.lineTo(x, y); }
      });
      ctx.stroke();
    }

    // k(t) step curve (emerald)
    if (kLog.length > 1) {
      ctx.strokeStyle = "#10b981";
      ctx.lineWidth = 2.6;
      ctx.beginPath();
      kLog.forEach((e, i) => {
        const x = xOf(e.t), y = yK(e.k);
        if (i === 0) ctx.moveTo(x, y);
        else { ctx.lineTo(x, yK(kLog[i - 1].k)); ctx.lineTo(x, y); }
      });
      ctx.stroke();
    }

    // Axes labels
    ctx.font = "11px ui-monospace, Consolas, monospace";
    ctx.fillStyle = "#6ee7b7";
    ctx.textAlign = "right";
    for (let k = 0; k <= Math.min(kCap, 10); k += 2) {
      ctx.fillText(`k=${k}`, ml - 6, yK(k) + 4);
    }
    ctx.fillStyle = "#fbbf24";
    ctx.textAlign = "left";
    for (let i = 0; i <= 3; i++) {
      const bv = Math.round((bufMax * i) / 3);
      ctx.fillText(`${bv}ms`, ml + pw + 6, yB(bv) + 4);
    }
    ctx.fillStyle = "#94a3b8";
    ctx.textAlign = "center";
    for (let i = 0; i <= 5; i++) {
      const tv = (tMax * i) / 5;
      ctx.fillText(`${tv.toFixed(1)}s`, xOf(tv), mt + ph + 18);
    }

    // Playhead
    if (playheadT !== null && playheadT <= tMax + 0.5) {
      const px = xOf(playheadT);
      ctx.strokeStyle = "#e2e8f0";
      ctx.lineWidth = 2;
      ctx.beginPath(); ctx.moveTo(px, mt); ctx.lineTo(px, mt + ph); ctx.stroke();
    }
  }

  // ================================================================ Results Tab
  function populateResultsTab() {
    const summ = state.results.phase3_summary || [];
    const getRow = (cid, p) => summ.find((r) => r.cond === cid && r.protocol === p);

    // 4 Headline KPIs
    const c6Full = getRow(6, "full"), c6Tcp = getRow(6, "tcp"), c6Elo = getRow(6, "eloquent");
    const c7Full = getRow(7, "full"), c7Elo = getRow(7, "eloquent");
    const c1Full = getRow(1, "full"), c1Elo = getRow(1, "eloquent");
    const c10Full = getRow(10, "full"), c10Elo = getRow(10, "eloquent");

    const kpis = [
      { cls: "", label: "GE 5% Burst 4 (#6) Stall Ratio", val: c6Full ? `${(c6Full.stall_ratio * 100).toFixed(2)}%` : "—", sub: `vs TCP ${(c6Tcp?.stall_ratio * 100).toFixed(2)}% · Eloquent ${(c6Elo?.stall_ratio * 100).toFixed(2)}%` },
      { cls: "", label: "GE 5% Burst 8 (#7) Stall Ratio", val: c7Full ? `${(c7Full.stall_ratio * 100).toFixed(2)}%` : "—", sub: `vs Eloquent ${(c7Elo?.stall_ratio * 100).toFixed(2)}% (r=${c7Full?.redundancy.toFixed(2)} vs ${c7Elo?.redundancy.toFixed(2)})` },
      { cls: "kpi-orange", label: "Clean Link (#1) Extra Copies", val: c1Full ? `${c1Full.redundancy.toFixed(2)} copies/tok` : "—", sub: `vs Eloquent ${c1Elo?.redundancy.toFixed(2)} copies/tok` },
      { cls: "kpi-blue", label: "RTT 200 ms (#10) Overhead", val: c10Full ? `r=${c10Full.redundancy.toFixed(2)}` : "—", sub: `4.9× lower than Eloquent (r=${c10Elo?.redundancy.toFixed(2)})` },
    ];
    $("kpi-grid").innerHTML = kpis.map((k) =>
      `<div class="kpi-card ${k.cls}"><div class="kpi-label">${k.label}</div><div class="kpi-val">${k.val}</div><div class="kpi-sub">${k.sub}</div></div>`
    ).join("");

    // Metric switcher
    $("chart-metric-btns").querySelectorAll("button").forEach((b) => {
      b.addEventListener("click", () => {
        $("chart-metric-btns").querySelectorAll("button").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        state.chartMetric = b.dataset.metric;
        drawResultsBarChart();
      });
    });

    // Ablation table
    const abl = state.results.phase3_ablation || [];
    const ablHdr = `<thead><tr><th>Mode</th><th>Adaptive</th><th>Pacing</th><th>#1 Clean</th><th>#4 Bern 5%</th><th>#6 GE b=4</th><th>#7 GE b=8</th><th>#10 RTT 200</th><th>#11 1 Mbps</th></tr></thead>`;
    const ablBody = abl.map((r) => {
      const cls = r.mode === "full" ? ' class="row-ours"' : "";
      const cell = (c) => `${r[`c${c}_stall_pct`]}% | r${r[`c${c}_red`]}`;
      return `<tr${cls}><td>${r.mode}</td><td>${r.adaptive_redundancy}</td><td>${r.pacing_buffer}</td>${[1,4,6,7,10,11].map((c) => `<td>${cell(c)}</td>`).join("")}</tr>`;
    }).join("");
    $("ablation-table").innerHTML = ablHdr + `<tbody>${ablBody}</tbody>`;

    // Summary filter
    const sf = $("summary-filter");
    state.meta.conditions.forEach((c) => {
      const o = document.createElement("option");
      o.value = String(c.id);
      o.textContent = c.label;
      sf.appendChild(o);
    });
    sf.addEventListener("change", renderSummaryTable);
    renderSummaryTable();

    // Secondary table
    const sec = state.results.secondary_lengths || [];
    const secHdr = `<thead><tr><th>Length</th><th>Cond</th><th>Protocol</th><th>Stall %</th><th>Redundancy</th><th>TTFT ms</th></tr></thead>`;
    const secBody = sec.map((r) => {
      const cls = r.protocol === "full" ? ' class="row-ours"' : "";
      return `<tr${cls}><td>${r.length_class}</td><td>#${r.cond}</td><td>${r.protocol}</td><td>${(r.stall_ratio * 100).toFixed(2)}±${(r.stall_ratio_ci * 100).toFixed(2)}</td><td>${r.redundancy.toFixed(2)}</td><td>${(r.ttft_s * 1000).toFixed(1)}</td></tr>`;
    }).join("");
    $("secondary-table").innerHTML = secHdr + `<tbody>${secBody}</tbody>`;

    // Fairness table
    const fair = state.results.fairness || [];
    const fHdr = `<thead><tr><th>Source</th><th>Mode</th><th>UDP (kbps)</th><th>TCP (kbps)</th><th>TCP Retained</th><th>Jain</th></tr></thead>`;
    const fBody = fair.map((r) => {
      const cls = r.mode === "full" ? ' class="row-ours"' : "";
      return `<tr${cls}><td>${r.source}</td><td>${r.mode}</td><td>${(r.udp_mbps * 1000).toFixed(1)}</td><td>${(r.tcp_with_udp_mbps * 1000).toFixed(1)}</td><td>${r.tcp_retention_pct.toFixed(1)}%</td><td>${r.jain_index.toFixed(3)}</td></tr>`;
    }).join("");
    $("fairness-table").innerHTML = fHdr + `<tbody>${fBody}</tbody>`;

    // Optional Linux matrix table
    const lnx = state.results.linux_matrix_summary || [];
    if (lnx.length > 0) {
      $("linux-card").style.display = "block";
      const lHdr = `<thead><tr><th>Cond</th><th>Protocol</th><th>n</th><th>Stall %</th><th>Redundancy</th><th>TTFT ms</th><th>Delivered</th></tr></thead>`;
      const lBody = lnx.map((r) => {
        const cls = r.protocol === "full" ? ' class="row-ours"' : "";
        return `<tr${cls}><td>#${r.cond}</td><td>${r.protocol}</td><td>${r.n}</td><td>${(r.stall_ratio * 100).toFixed(2)}±${((r.stall_ratio_ci || 0) * 100).toFixed(2)}</td><td>${r.redundancy.toFixed(2)}</td><td>${(r.ttft_s * 1000).toFixed(1)}</td><td>${r.delivered_fraction.toFixed(2)}</td></tr>`;
      }).join("");
      $("linux-table").innerHTML = lHdr + `<tbody>${lBody}</tbody>`;
    }
  }

  function renderSummaryTable() {
    const f = $("summary-filter").value;
    const rows = (state.results.phase3_summary || []).filter((r) => f === "all" || String(r.cond) === f);
    const hdr = `<thead><tr><th>Cond</th><th>Protocol</th><th>Stall % (±CI)</th><th>Underrun %</th><th>Redundancy</th><th>Wire B/tok</th><th>TTFT ms</th><th>QoE</th><th>QoE paced</th></tr></thead>`;
    const body = rows.map((r) => {
      const cls = r.protocol === "full" ? ' class="row-ours"' : "";
      return `<tr${cls}>
        <td>#${r.cond}</td>
        <td>${r.protocol}</td>
        <td>${(r.stall_ratio * 100).toFixed(2)}±${(r.stall_ratio_ci * 100).toFixed(2)}</td>
        <td>${(r.underrun_ratio * 100).toFixed(2)}</td>
        <td>${r.redundancy.toFixed(2)}±${r.redundancy_ci.toFixed(2)}</td>
        <td>${r.wire_bytes_per_token.toFixed(1)}</td>
        <td>${(r.ttft_s * 1000).toFixed(1)}</td>
        <td>${r.qoe.toFixed(3)}</td>
        <td>${r.qoe_paced.toFixed(3)}</td>
      </tr>`;
    }).join("");
    $("summary-table").innerHTML = hdr + `<tbody>${body}</tbody>`;
  }

  function drawResultsBarChart() {
    const canvas = $("results-bar-canvas");
    const ctx = canvas.getContext("2d");
    const W = canvas.width, H = canvas.height;
    ctx.clearRect(0, 0, W, H);
    ctx.fillStyle = "#0a1020";
    ctx.fillRect(0, 0, W, H);

    const key = state.chartMetric;
    const scale = key === "stall_ratio" ? 100 : key === "ttft_s" ? 1000 : 1;
    const unit = key === "stall_ratio" ? "%" : key === "ttft_s" ? " ms" : key === "redundancy" ? "" : " B";
    const showConds = [1, 4, 6, 7, 10, 11];
    const condLbl = { 1: "Clean", 4: "Bern 5%", 6: "GE5 b=4", 7: "GE5 b=8", 10: "RTT 200", 11: "1 Mbps" };
    const protos = ["tcp", "eloquent", "fixed4", "adaptive_only", "pacing_only", "full"];
    const summ = state.results.phase3_summary || [];

    const ml = 64, mr = 24, mt = 32, mb = 64;
    const pw = W - ml - mr, ph = H - mt - mb;

    let ymax = 1;
    for (const cid of showConds) {
      for (const p of protos) {
        const r = summ.find((x) => x.cond === cid && x.protocol === p);
        if (r) ymax = Math.max(ymax, ((r[key] || 0) + (r[key + "_ci"] || 0)) * scale);
      }
    }
    ymax *= 1.15;

    // Grid
    ctx.strokeStyle = "#1c2742";
    ctx.font = "11px ui-monospace, Consolas, monospace";
    for (let i = 0; i <= 4; i++) {
      const yv = (ymax * i) / 4;
      const y = mt + ph - (yv / ymax) * ph;
      ctx.beginPath(); ctx.moveTo(ml, y); ctx.lineTo(ml + pw, y); ctx.stroke();
      ctx.fillStyle = "#94a3b8";
      ctx.textAlign = "right";
      ctx.fillText(`${yv.toFixed(1)}${unit}`, ml - 8, y + 4);
    }

    const gw = pw / showConds.length;
    const bw = (gw * 0.78) / protos.length;
    showConds.forEach((cid, i) => {
      const gx = ml + i * gw + gw * 0.11;
      protos.forEach((p, j) => {
        const r = summ.find((x) => x.cond === cid && x.protocol === p);
        if (!r) return;
        const val = (r[key] || 0) * scale;
        const ci = (r[key + "_ci"] || 0) * scale;
        const bx = gx + j * bw + 1;
        const bh = (val / ymax) * ph;
        ctx.fillStyle = COL[p];
        ctx.fillRect(bx, mt + ph - bh, bw - 2, bh);
        // 95% CI error bar
        const mid = bx + (bw - 2) / 2;
        const ey0 = mt + ph - (Math.min(ymax, val + ci) / ymax) * ph;
        const ey1 = mt + ph - (Math.max(0, val - ci) / ymax) * ph;
        ctx.strokeStyle = "#e2e8f0";
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.moveTo(mid, ey0); ctx.lineTo(mid, ey1);
        ctx.moveTo(mid - 3, ey0); ctx.lineTo(mid + 3, ey0);
        ctx.moveTo(mid - 3, ey1); ctx.lineTo(mid + 3, ey1);
        ctx.stroke();
      });
      ctx.fillStyle = "#e2e8f0";
      ctx.font = "12px system-ui, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText(condLbl[cid], ml + (i + 0.5) * gw, mt + ph + 20);
    });

    // Legend
    let lx = ml;
    protos.forEach((p) => {
      ctx.fillStyle = COL[p];
      ctx.fillRect(lx, H - 22, 12, 12);
      ctx.fillStyle = "#cbd5e1";
      ctx.font = "12px system-ui, sans-serif";
      ctx.textAlign = "left";
      ctx.fillText(PROTO_LABELS[p], lx + 17, H - 12);
      lx += 145;
    });
  }

  // ================================================================ Sandbox Tab
  function populateSandboxControls() {
    const syncSlider = (id, lblId, fmt) => {
      const el = $(id);
      const update = () => { $(lblId).textContent = fmt(el.value); };
      el.addEventListener("input", update);
      update();
    };
    syncSlider("sl-lf", "lbl-lf", (v) => `${parseFloat(v).toFixed(1)}%`);
    syncSlider("sl-bm", "lbl-bm", (v) => `${parseFloat(v).toFixed(1)}×`);
    syncSlider("sl-bl", "lbl-bl", (v) => `${v} ms`);
    syncSlider("sl-bh", "lbl-bh", (v) => `${v} ms`);
    syncSlider("sl-km", "lbl-km", (v) => `${v}`);
    syncSlider("sl-rl", "lbl-rl", (v) => (parseFloat(v) > 0 ? `${v} kbps` : "Off"));
    syncSlider("sl-loss", "lbl-loss", (v) => `${v}%`);
    syncSlider("sl-burst", "lbl-burst", (v) => `${v}`);
    syncSlider("sl-rtt", "lbl-rtt", (v) => `${v} ms`);
    syncSlider("sl-bw", "lbl-bw", (v) => `${v} Mbps`);

    $("btn-sb-reset").addEventListener("click", () => {
      const c = state.meta.tuned_config;
      $("sl-lf").value = String((c.loss_floor * 100).toFixed(1));
      $("sl-bm").value = String(c.burst_mult);
      $("sl-bl").value = String(c.buf_low_ms);
      $("sl-bh").value = String(c.buf_high_ms);
      $("sl-km").value = String(c.k_max);
      $("sl-rl").value = "0";
      ["sl-lf","sl-bm","sl-bl","sl-bh","sl-km","sl-rl"].forEach((id) => $(id).dispatchEvent(new Event("input")));
    });

    $("btn-sb-run").addEventListener("click", runSandbox);
    $("btn-sb-replay").addEventListener("click", () => {
      if (!state.sbData) return;
      state.simData = state.sbData;
      prepareLiveReplay(state.sbData);
      switchTab("live");
      startPlayback();
    });
  }

  function getSandboxPayload() {
    const rlKbps = parseFloat($("sl-rl").value) || 0;
    return {
      custom_cond: {
        loss_model: $("sb-loss-model").value,
        loss: parseFloat($("sl-loss").value) / 100.0,
        burst: parseFloat($("sl-burst").value),
        rtt_ms: parseFloat($("sl-rtt").value),
        bw_mbps: parseFloat($("sl-bw").value),
      },
      config: {
        loss_floor: parseFloat($("sl-lf").value) / 100.0,
        burst_mult: parseFloat($("sl-bm").value),
        buf_low_ms: parseFloat($("sl-bl").value),
        buf_high_ms: parseFloat($("sl-bh").value),
        k_max: parseInt($("sl-km").value, 10),
        rate_limit_bps: rlKbps > 0 ? rlKbps * 1000 : null,
      },
      trace_file: $("sb-trace").value || null,
      seed: parseInt($("sb-seed").value, 10) || 1,
      driver: "sim",
    };
  }

  async function runSandbox() {
    $("btn-sb-run").disabled = true;
    $("sb-status").textContent = "Running custom simulation…";
    try {
      const resp = await fetch("/api/simulate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(getSandboxPayload()),
      });
      const data = await resp.json();
      if (!resp.ok) {
        $("sb-status").textContent = `Error: ${data.error || resp.statusText}`;
        return;
      }
      state.sbData = data;
      $("btn-sb-replay").disabled = false;
      $("sb-status").textContent = `${data.condition.label} · ${data.trace_info.filename} · seed ${data.seed}`;

      const card = (cls, title, run) => {
        const m = run.metrics;
        const dropped = m.redundancy_dropped_by_bucket ? ` · shed ${m.redundancy_dropped_by_bucket}` : "";
        return `<div class="sb-metric-card ${cls}">
          <h4>${title}</h4>
          <p class="big">${(m.stall_ratio * 100).toFixed(2)}% stall</p>
          <span class="muted">r=${m.redundancy.toFixed(2)} · ${m.wire_bytes_per_token.toFixed(1)} B/tok · TTFT ${(m.ttft_s * 1000).toFixed(0)} ms${dropped}</span>
        </div>`;
      };
      $("sb-cards").innerHTML =
        card("border-tcp", "TCP + SSE (model)", data.runs.tcp) +
        card("border-elo", "Eloquent-style UDP", data.runs.eloquent) +
        card("border-full", "Full Adaptive + Paced (Custom)", data.runs.full);

      drawTelemetryCanvas($("sandbox-canvas"), data, null);
    } catch (err) {
      $("sb-status").textContent = `Failed: ${err.message}`;
    } finally {
      $("btn-sb-run").disabled = false;
    }
  }

  init();
})();
