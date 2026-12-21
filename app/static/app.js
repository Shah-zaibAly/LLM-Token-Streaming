(() => {
  "use strict";

  const PALETTE = {
    sheet: "#fbfaf7",
    surface: "#f1efe9",
    border: "#d8d4ca",
    grid: "#e6e3da",
    ink: "#1c1b18",
    ink2: "#4a4842",
    muted: "#636058",
    ours: "#b83227",     // red ONLY marks "ours" (Full adaptive)
    oursDark: "#7a1f18",
  };

  const PROTO_STYLE = {
    tcp: { color: "#1c1b18", dash: [], label: "TCP + SSE" },
    eloquent: { color: "#615e56", dash: [6, 3], label: "Eloquent-style" },
    fixed4: { color: "#9c988d", dash: [2, 3], label: "Fixed k=4" },
    full_k10: { color: "#b83227", dash: [], label: "Full k_max=10" },
    full_k6: { color: "#7a1f18", dash: [4, 2], label: "Full k_max=6" },
  };

  const state = {
    meta: null,
    results: null,
    activeTab: "live",
    simData: null,
    sbData: null,
    chartMetric: "stall_ratio",
    fig3Mode: "paced",
    fig3Scale: "sqrt",
    summarySort: { col: "cond", dir: "asc" },
    sbSeedSet: "tuning",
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

  function setLoading(on) { $("loading-bar").classList.toggle("active", Boolean(on)); }
  function showError(msg) { $("error-text").textContent = msg; $("error-banner").hidden = false; }
  function clearError() { $("error-banner").hidden = true; $("error-text").textContent = ""; }
  function esc(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function niceTicks(ymax, maxTicks = 5) {
    if (ymax <= 0 || !Number.isFinite(ymax)) return [0, 2, 4];
    const raw = ymax / maxTicks;
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    let step = mag;
    for (const m of [1, 2, 5, 10]) {
      step = m * mag;
      if (ymax / step <= maxTicks) break;
    }
    const top = Math.ceil(ymax / step) * step;
    const out = [];
    for (let v = 0; v <= top + 1e-9; v += step) out.push(Number(v.toFixed(4)));
    return out;
  }

  function downloadCanvasPng(canvas, filename) {
    const a = document.createElement("a");
    a.href = canvas.toDataURL("image/png");
    a.download = filename;
    a.click();
  }

  function downloadCsv(rows, filename) {
    if (!rows || !rows.length) return;
    const cols = Object.keys(rows[0]);
    const cell = (v) => {
      const s = v == null ? "" : String(v);
      return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
    };
    const csv = [cols.join(","), ...rows.map((r) => cols.map((c) => cell(r[c])).join(","))].join("\n");
    const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function ciOverlap(mu1, hw1, mu2, hw2) {
    return (mu1 - hw1) <= (mu2 + hw2) && (mu2 - hw2) <= (mu1 + hw1);
  }

  // ---------------- Tabs ----------------
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
  $("error-dismiss").addEventListener("click", clearError);

  function switchTab(tab) {
    if (!["live", "results", "sandbox"].includes(tab)) tab = "live";
    state.activeTab = tab;
    document.querySelectorAll(".tab-btn").forEach((b) => {
      const active = b.dataset.tab === tab;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
    if (tab === "results" && state.results) {
      drawBurstLineChart();
      drawResultsDotPlot();
      drawAblationChart();
    }
    if (tab === "live" && state.simData) drawTelemetryCanvas($("telemetry-canvas"), state.simData, state.simTime);
    if (tab === "sandbox" && state.sbData) drawTelemetryCanvas($("sandbox-canvas"), state.sbData, null);
  }

  // ---------------- Init ----------------
  async function init() {
    setLoading(true);
    try {
      const [metaRes, resRes] = await Promise.all([fetch("/api/meta"), fetch("/api/results")]);
      if (!metaRes.ok || !resRes.ok) throw new Error("Failed to load metadata or results from server.");
      state.meta = await metaRes.json();
      state.results = await resRes.json();

      $("hdr-commit").textContent = state.meta.git_commit || "unknown";
      const realCount = state.meta.traces.filter((t) => t.source === "ollama").length;
      $("meta-line").textContent =
        `${realCount} real Ollama traces · ${state.meta.conditions.length} conditions · ` +
        `tuning ${state.meta.seed_sets.tuning[0]}..${state.meta.seed_sets.tuning[1]} · ` +
        `held-out ${state.meta.seed_sets.held_out[0]}..${state.meta.seed_sets.held_out[1]}`;

      $("live-stall-def").textContent = `Stall definition: ${state.meta.stall_definition}`;
      $("results-stall-def").textContent = `Stall definition: ${state.meta.stall_definition}`;

      // Disable Linux-only real socket driver when not running on Linux (never fake results)
      const optLinux = $("opt-real-linux");
      if (!state.meta.is_linux) {
        optLinux.disabled = true;
        optLinux.textContent = "Real sockets (Linux only)";
        optLinux.title = `Unavailable on ${state.meta.platform}. Run on Ubuntu with tc netem.`;
        $("live-driver").title = `Real sockets (Linux) requires Ubuntu + tc netem (current OS: ${state.meta.platform}).`;
      }

      populateControls();
      populateResultsTab();
      populateSandboxControls();
      bindDownloads();

      const reqTab = new URLSearchParams(window.location.search).get("tab");
      if (reqTab) switchTab(reqTab);

      await runLiveSimulation({ autoPlay: false });
    } catch (err) {
      showError(err.message || "Initialization failed.");
    } finally {
      setLoading(false);
    }
  }

  function populateControls() {
    const presetWrap = $("preset-buttons");
    presetWrap.innerHTML = "";
    state.meta.presets.forEach((p, idx) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "preset-btn" + (idx === 0 ? " active" : "");
      b.innerHTML = `<span class="preset-title">${esc(p.title)}</span><span class="preset-desc">${esc(p.desc)}</span>`;
      b.addEventListener("click", () => {
        presetWrap.querySelectorAll(".preset-btn").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        $("live-cond").value = String(p.cond_id);
        $("live-seed").value = String(p.seed);
        $("live-trace").value = "";
        runLiveSimulation({ autoPlay: true });
      });
      presetWrap.appendChild(b);
    });

    const condSel = $("live-cond");
    condSel.innerHTML = "";
    state.meta.conditions.forEach((c) => {
      const o = document.createElement("option");
      o.value = String(c.id);
      o.textContent = c.label;
      condSel.appendChild(o);
    });
    condSel.value = "7";

    const fillTraces = (sel) => {
      sel.innerHTML = "";
      const auto = document.createElement("option");
      auto.value = "";
      auto.textContent = "Auto (seed mod medium)";
      sel.appendChild(auto);
      state.meta.traces.forEach((t) => {
        const o = document.createElement("option");
        o.value = t.filename;
        o.textContent = `${t.model} · ${t.length_class} #${t.run} (${t.n_tokens} tok, ${t.rate_tps} tok/s)`;
        sel.appendChild(o);
      });
    };
    fillTraces($("live-trace"));
    fillTraces($("sb-trace"));

    $("btn-run-live").addEventListener("click", () => runLiveSimulation({ autoPlay: true }));
    $("btn-pause-live").addEventListener("click", togglePause);
    $("btn-jump-live").addEventListener("click", jumpToEnd);
    $("live-speed").addEventListener("change", () => {
      state.playbackRate = parseFloat($("live-speed").value) || 1.0;
    });
    $("btn-copy-repro").addEventListener("click", copyReproduceCmd);
  }

  async function copyReproduceCmd() {
    if (!state.simData || !state.simData.reproduce_cmd) return;
    const cmd = state.simData.reproduce_cmd;
    try {
      await navigator.clipboard.writeText(cmd);
      $("copy-status").textContent = "Copied command + commit hash";
    } catch {
      window.prompt("Copy reproduce command:", cmd);
      $("copy-status").textContent = "Ready to copy";
    }
    setTimeout(() => { $("copy-status").textContent = ""; }, 3500);
  }

  // ---------------- Live Replay ----------------
  function stopPlayback() {
    if (state.rafId !== null) { cancelAnimationFrame(state.rafId); state.rafId = null; }
    state.playing = false;
    state.paused = false;
  }

  async function runLiveSimulation({ autoPlay = true } = {}) {
    clearError();
    stopPlayback();
    setLoading(true);
    $("btn-run-live").disabled = true;
    $("btn-run-live").textContent = "Running…";

    const payload = {
      cond_id: parseInt($("live-cond").value, 10),
      trace_file: $("live-trace").value || null,
      seed: parseInt($("live-seed").value, 10) || 0,
      display_mode: $("live-display-mode").value,
      k_max: parseInt($("live-kmax").value, 10),
      driver: $("live-driver").value,
    };

    try {
      const resp = await fetch("/api/simulate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.error || `Simulation error (${resp.status})`);
      state.simData = data;
      prepareLiveReplay(data);
      if (autoPlay) {
        startPlayback();
      } else {
        state.simTime = state.maxTime;
        renderFrame(state.maxTime);
        ["tcp", "eloquent", "full"].forEach((p) => { $(`box-${p}`).scrollTop = 0; });
        $("btn-pause-live").disabled = true;
        $("btn-jump-live").disabled = false;
      }
    } catch (err) {
      showError(err.message || "Simulation failed.");
    } finally {
      setLoading(false);
      $("btn-run-live").disabled = false;
      $("btn-run-live").textContent = "Run replay";
    }
  }

  function prepareLiveReplay(data) {
    const ti = data.trace_info;
    const cfg = data.config;
    const rl = cfg.rate_limit_bps ? `${Math.round(cfg.rate_limit_bps / 1000)} kbps` : "off";
    const sLabel = data.seed_set === "tuning" ? "tuning (1000..1009)" : data.seed_set === "held_out" ? "held-out (0..29)" : "custom";

    $("live-info-bar").textContent =
      `${data.condition.label}  |  mode=${data.display_mode}  |  trace=${ti.filename} (${ti.n_tokens} tok, ${ti.rate_tps} tok/s)  |  ` +
      `seed=${data.seed} [${sLabel}]  |  lf=${(cfg.loss_floor * 100).toFixed(1)}% bm=${cfg.burst_mult}x buf=(${cfg.buf_low_ms},${cfg.buf_high_ms}) ms k_max=${cfg.k_max} bucket=${rl}`;
    $("fig1-seed-note").textContent =
      `Seed ${data.seed} [${sLabel}] · Display mode: ${data.display_mode} (identical for TCP, Eloquent, Full) · Commit ${data.git_commit}`;
    $("full-desc").textContent = `5-rule controller (k_max=${cfg.k_max}), bucket ${rl}`;
    $("thr-low-mark").style.left = `${Math.min(100, (cfg.buf_low_ms / 1000) * 100)}%`;
    $("thr-high-mark").style.left = `${Math.min(100, (cfg.buf_high_ms / 1000) * 100)}%`;

    const finals = ["tcp", "eloquent", "full"].map((p) => {
      const dt = data.runs[p].display_t.filter((x) => x !== null);
      return dt.length ? dt[dt.length - 1] : 1.0;
    });
    state.maxTime = Math.max(...finals, 0.5) + 0.05;
    state.simTime = 0;
    state.playbackRate = parseFloat($("live-speed").value) || 1.0;
    state.lastRenderedCount = { tcp: -1, eloquent: -1, full: -1 };

    ["tcp", "eloquent", "full"].forEach((p) => {
      const m = data.runs[p].metrics;
      $(`m-${p}-red`).textContent = (m.redundancy ?? 0).toFixed(2);
      $(`m-${p}-bytes`).textContent = (m.wire_bytes_per_token ?? 0).toFixed(1);
      $(`m-${p}-ttft`).textContent = m.ttft_s != null ? (m.ttft_s * 1000).toFixed(1) : "—";
      $(`m-${p}-ttlt`).textContent = m.ttlt_s != null ? m.ttlt_s.toFixed(2) : "—";
      $(`box-${p}`).textContent = "";
      $(`sum-${p}`).hidden = true;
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
    if (!state.paused) { state.lastFrameTs = performance.now(); state.rafId = requestAnimationFrame(tick); }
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

    $("live-time-readout").textContent = `t = ${t.toFixed(2)} s / ${state.maxTime.toFixed(2)} s`;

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
        // Snap scrollTop to exact 22px line boundary so the top line is never half-cut
        if (count < total) {
          const maxScroll = Math.max(0, box.scrollHeight - box.clientHeight);
          box.scrollTop = Math.floor(maxScroll / 22) * 22;
        }
        state.lastRenderedCount[p] = count;
      }

      const activeStall = run.stall_events.find((ev) => t >= ev.start_t + 0.05 && t < ev.end_t);
      const passedFreezes = run.stall_events.filter((ev) => t >= ev.start_t + 0.05).length;
      const done = count >= total;
      const col = $(`card-${p}`);
      const status = $(`status-${p}`);
      const m = run.metrics;

      col.classList.toggle("is-stalled", Boolean(activeStall) && !done);
      if (done) {
        status.className = "status-label is-done";
        status.textContent = "Complete";
        const sumEl = $(`sum-${p}`);
        sumEl.hidden = false;
        sumEl.textContent =
          `Final: stall ${(m.stall_ratio * 100).toFixed(2)}% · TTFT ${(m.ttft_s * 1000).toFixed(0)} ms · ` +
          `TTLT ${m.ttlt_s.toFixed(2)} s · r=${(m.redundancy ?? 0).toFixed(2)}`;
      } else if (activeStall) {
        status.className = "status-label is-stall";
        status.textContent = `Stall (+${activeStall.excess_ms} ms)`;
        $(`sum-${p}`).hidden = true;
      } else {
        status.className = "status-label is-streaming";
        status.textContent = "Streaming";
        $(`sum-${p}`).hidden = true;
      }

      $(`m-${p}-toks`).textContent = `${count} / ${total}`;
      $(`m-${p}-freezes`).textContent = String(done ? run.stall_events.length : passedFreezes);
      $(`m-${p}-stall`).textContent = ((m.stall_ratio ?? 0) * 100).toFixed(2);
    });

    // Live k(t) and buffer meters — never show misleading "buffer 0 ms" after completion!
    const fullRun = data.runs.full;
    const fm = fullRun.metrics;
    const allDone = state.lastRenderedCount.full >= total;
    const kCapDisp = Math.max(1, data.config.k_max === 10 ? 9 : data.config.k_max);

    if (allDone) {
      const meanK = fm.mean_k ?? 0;
      $("meter-k-label").textContent = "Mean k";
      $("meter-k-val").textContent = `${meanK.toFixed(2)} / ${data.config.k_max}`;
      $("meter-k-fill").style.width = `${Math.min(100, (meanK / kCapDisp) * 100)}%`;

      if (data.display_mode === "paced") {
        const peakB = fm.peak_buffer_ms ?? 0;
        $("meter-buf-label").textContent = "Peak buffer";
        $("meter-buf-val").textContent = `${Math.round(peakB)} ms (drained)`;
        $("meter-buf-fill").style.width = `${Math.min(100, (peakB / 1000) * 100)}%`;
      } else {
        $("meter-buf-label").textContent = "Playout buffer";
        $("meter-buf-val").textContent = "Off (raw mode)";
        $("meter-buf-fill").style.width = "0%";
      }
    } else {
      let curK = 0;
      for (const e of fullRun.k_log || []) { if (e.t <= t) curK = e.k; else break; }
      let curBuf = 0;
      for (const [bt, bv] of fullRun.buffer_trace || []) { if (bt <= t) curBuf = bv; else break; }
      $("meter-k-label").textContent = "Window k(t)";
      $("meter-k-val").textContent = `${curK} / ${data.config.k_max}`;
      $("meter-k-fill").style.width = `${Math.min(100, (curK / kCapDisp) * 100)}%`;
      $("meter-buf-label").textContent = "Playout buffer";
      $("meter-buf-val").textContent = data.display_mode === "paced" ? `${Math.round(curBuf)} ms` : "Off (raw)";
      $("meter-buf-fill").style.width = data.display_mode === "paced" ? `${Math.min(100, (curBuf / 1000) * 100)}%` : "0%";
    }

    drawTelemetryCanvas($("telemetry-canvas"), data, t);
  }

  // ---------------- Figure 1: Lost-packet strip + k(t) + buffer ----------------
  function drawTelemetryCanvas(canvas, data, playheadT) {
    const ctx = canvas.getContext("2d");
    const W = canvas.width, H = canvas.height;
    ctx.clearRect(0, 0, W, H);
    ctx.fillStyle = PALETTE.sheet;
    ctx.fillRect(0, 0, W, H);

    const ml = 54, mr = 94;
    const pw = W - ml - mr;

    // Dedicated thin lost-packet strip on top
    const sy0 = 12, sy1 = 38;
    // Main plot below
    const mt = 50, mb = 30;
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

    const kTicks = [0, 2, 4, 6, 8, 10];
    const kTop = 10;
    const bTicks = niceTicks(Math.max(500, ...bufTrace.map((x) => x[1] * 1.08), 500), 4);
    const bTop = bTicks[bTicks.length - 1];

    const xOf = (t) => ml + (Math.max(0, Math.min(tMax, t)) / tMax) * pw;
    const yK = (k) => mt + ph - (Math.max(0, Math.min(kTop, k)) / kTop) * ph;
    const yB = (b) => mt + ph - (Math.max(0, Math.min(bTop, b)) / bTop) * ph;

    // Top lost-packet strip
    ctx.fillStyle = PALETTE.surface;
    ctx.fillRect(ml, sy0, pw, sy1 - sy0);
    ctx.strokeStyle = PALETTE.border;
    ctx.lineWidth = 1;
    ctx.strokeRect(ml, sy0, pw, sy1 - sy0);
    ctx.fillStyle = PALETTE.ours;
    for (const lt of lostTimes) {
      ctx.fillRect(xOf(lt) - 1, sy0 + 2, 2, sy1 - sy0 - 4);
    }
    ctx.font = "11px 'Cascadia Mono', Consolas, monospace";
    ctx.fillStyle = PALETTE.ink2;
    ctx.textAlign = "right";
    ctx.fillText("Drops", ml - 8, sy0 + 17);
    ctx.textAlign = "left";
    ctx.fillStyle = lostTimes.length ? PALETTE.oursDark : PALETTE.muted;
    ctx.fillText(`${lostTimes.length} pkts`, ml + pw + 8, sy0 + 17);

    // Main horizontal gridlines (round k ticks)
    ctx.strokeStyle = PALETTE.grid;
    for (const kt of kTicks) {
      const y = yK(kt);
      ctx.beginPath(); ctx.moveTo(ml, y); ctx.lineTo(ml + pw, y); ctx.stroke();
      ctx.fillStyle = PALETTE.ours;
      ctx.textAlign = "right";
      ctx.fillText(`k=${kt}`, ml - 8, y + 4);
    }
    for (const bt of bTicks) {
      ctx.fillStyle = PALETTE.ink2;
      ctx.textAlign = "left";
      ctx.fillText(`${bt} ms`, ml + pw + 8, yB(bt) + 4);
    }

    // Threshold hairlines
    if (data.display_mode === "paced") {
      ctx.save();
      ctx.setLineDash([4, 3]);
      ctx.strokeStyle = "#a5a096";
      ctx.fillStyle = PALETTE.muted;
      ctx.textAlign = "left";
      ctx.font = "10px 'Cascadia Mono', Consolas, monospace";
      for (const [thr, lbl] of [[data.config.buf_low_ms, `low ${data.config.buf_low_ms} ms`], [data.config.buf_high_ms, `high ${data.config.buf_high_ms} ms`]]) {
        if (thr <= bTop) {
          const yy = yB(thr);
          ctx.beginPath(); ctx.moveTo(ml, yy); ctx.lineTo(ml + pw, yy); ctx.stroke();
          ctx.fillText(lbl, ml + 6, yy - 3);
        }
      }
      ctx.restore();
    }

    // Buffer curve (charcoal)
    if (bufTrace.length > 1) {
      ctx.strokeStyle = PALETTE.ink2;
      ctx.lineWidth = 1.6;
      ctx.beginPath();
      bufTrace.forEach(([bt, bv], i) => {
        const x = xOf(bt), y = yB(bv);
        if (i === 0) ctx.moveTo(x, y);
        else { ctx.lineTo(x, yB(bufTrace[i - 1][1])); ctx.lineTo(x, y); }
      });
      ctx.stroke();
    }

    // k(t) step curve (vermilion — ONLY marks "ours")
    if (kLog.length > 1) {
      ctx.strokeStyle = PALETTE.ours;
      ctx.lineWidth = 2.2;
      ctx.beginPath();
      kLog.forEach((e, i) => {
        const x = xOf(e.t), y = yK(e.k);
        if (i === 0) ctx.moveTo(x, y);
        else { ctx.lineTo(x, yK(kLog[i - 1].k)); ctx.lineTo(x, y); }
      });
      ctx.stroke();
    }

    ctx.strokeStyle = PALETTE.border;
    ctx.lineWidth = 1;
    ctx.strokeRect(ml, mt, pw, ph);

    ctx.fillStyle = PALETTE.muted;
    ctx.font = "11px 'Cascadia Mono', Consolas, monospace";
    ctx.textAlign = "center";
    for (let i = 0; i <= 5; i++) {
      const tv = (tMax * i) / 5;
      ctx.fillText(`${tv.toFixed(1)}s`, xOf(tv), mt + ph + 18);
    }

    if (playheadT !== null && playheadT <= tMax + 0.5) {
      const px = xOf(playheadT);
      ctx.strokeStyle = PALETTE.ink;
      ctx.lineWidth = 1.5;
      ctx.beginPath(); ctx.moveTo(px, sy0); ctx.lineTo(px, mt + ph); ctx.stroke();
    }
  }

  // ---------------- Tab 2: Results ----------------
  function populateResultsTab() {
    const summ = state.results.phase3_summary || [];
    const get = (cid, p, m = "paced") => summ.find((r) => r.cond === cid && r.protocol === p && r.display_mode === m);

    const c6F = get(6, "full_k10"), c6T = get(6, "tcp"), c6E = get(6, "eloquent");
    const c7F = get(7, "full_k10"), c7E = get(7, "eloquent");
    const c1F = get(1, "full_k10"), c1E = get(1, "eloquent");
    const c10F = get(10, "full_k10"), c10E = get(10, "eloquent");

    const ov6 = c6F && c6E ? ciOverlap(c6F.stall_ratio, c6F.stall_ratio_ci, c6E.stall_ratio, c6E.stall_ratio_ci) : true;
    const ov7 = c7F && c7E ? ciOverlap(c7F.stall_ratio, c7F.stall_ratio_ci, c7E.stall_ratio, c7E.stall_ratio_ci) : true;

    const kpis = [
      { label: "GE 5% b=4 stall ratio (paced)", val: c6F ? `${(c6F.stall_ratio * 100).toFixed(2)}%` : "—", sub: `TCP ${(c6T?.stall_ratio * 100).toFixed(2)}% · Elo ${(c6E?.stall_ratio * 100).toFixed(2)}%${ov6 ? " · no clear diff" : ""}` },
      { label: "GE 5% b=8 stall ratio (paced)", val: c7F ? `${(c7F.stall_ratio * 100).toFixed(2)}%` : "—", sub: `Eloquent ${(c7E?.stall_ratio * 100).toFixed(2)}%${ov7 ? " · no clear diff" : ""}` },
      { label: "Clean-link extra copies / tok", val: c1F ? c1F.redundancy.toFixed(2) : "—", sub: `Eloquent ${c1E?.redundancy.toFixed(2)} (better)` , good: true },
      { label: "RTT 200 ms extra copies / tok", val: c10F ? c10F.redundancy.toFixed(2) : "—", sub: `Eloquent ${c10E?.redundancy.toFixed(2)} (better)`, good: true },
    ];
    $("kpi-band").innerHTML = kpis.map((k) =>
      `<div class="stat-cell"><div class="stat-label">${k.label}</div><div class="stat-val">${k.val}</div><div class="stat-sub${k.good ? " stat-better" : ""}">${k.sub}</div></div>`
    ).join("");

    // Figure 3 toggles
    $("chart-metric-btns").querySelectorAll(".seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        $("chart-metric-btns").querySelectorAll(".seg-btn").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        state.chartMetric = b.dataset.metric;
        drawResultsDotPlot();
      });
    });
    $("fig3-mode-btns").querySelectorAll(".seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        $("fig3-mode-btns").querySelectorAll(".seg-btn").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        state.fig3Mode = b.dataset.mode;
        drawResultsDotPlot();
      });
    });
    $("fig3-scale-btns").querySelectorAll(".seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        $("fig3-scale-btns").querySelectorAll(".seg-btn").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        state.fig3Scale = b.dataset.scale;
        drawResultsDotPlot();
      });
    });

    // Table 1: Ablation
    const abl = state.results.phase3_ablation || [];
    const ablHdr = `<thead><tr><th>Mode</th><th>Adaptive</th><th>Pacing</th><th class="num">#1 Clean</th><th class="num">#4 Bern 5%</th><th class="num">#6 GE b=4</th><th class="num">#7 GE b=8</th><th class="num">#10 RTT 200</th><th class="num">#11 1 Mbps</th></tr></thead>`;
    const ablBody = abl.map((r) => {
      const cls = r.protocol === "full_k10" && r.display_mode === "paced" ? ' class="row-ours"' : "";
      const cell = (c) => `<td class="num cell-stack">${esc(r[`c${c}_stall_pct`])}%<span class="cell-sub">r ${esc(r[`c${c}_red`])} · ${esc(r[`c${c}_ttft_ms`])} ms</span></td>`;
      return `<tr${cls}><td>${esc(r.mode)}</td><td>${esc(r.adaptive_redundancy)}</td><td>${esc(r.pacing_buffer)}</td>${[1, 4, 6, 7, 10, 11].map(cell).join("")}</tr>`;
    }).join("");
    $("ablation-table").innerHTML = ablHdr + `<tbody>${ablBody}</tbody>`;

    // Table 2 filters
    const sf = $("summary-filter");
    state.meta.conditions.forEach((c) => {
      const o = document.createElement("option");
      o.value = String(c.id);
      o.textContent = c.label;
      sf.appendChild(o);
    });
    sf.addEventListener("change", renderSummaryTable);
    $("summary-mode-filter").addEventListener("change", renderSummaryTable);
    $("summary-search").addEventListener("input", renderSummaryTable);
    const reset = () => { $("summary-filter").value = "all"; $("summary-mode-filter").value = "all"; $("summary-search").value = ""; renderSummaryTable(); };
    $("summary-reset").addEventListener("click", reset);
    $("summary-empty-reset").addEventListener("click", reset);
    renderSummaryTable();

    // Table 3: Secondary
    const sec = state.results.secondary_lengths || [];
    const secHdr = `<thead><tr><th>Length</th><th class="num">Cond</th><th>Mode</th><th>Protocol</th><th class="num">Stall (%)</th><th class="num">TTFT (ms)</th><th class="num">TTLT (s)</th><th class="num">Copies/tok</th></tr></thead>`;
    const secBody = sec.map((r) => {
      const cls = r.protocol === "full_k10" && r.display_mode === "paced" ? ' class="row-ours"' : "";
      return `<tr${cls}><td>${esc(r.length_class)}</td><td class="num">#${r.cond}</td><td>${esc(r.display_mode)}</td><td>${esc(r.protocol)}</td><td class="num">${(r.stall_ratio * 100).toFixed(2)} ± ${(r.stall_ratio_ci * 100).toFixed(2)}</td><td class="num">${(r.ttft_s * 1000).toFixed(0)}</td><td class="num">${r.ttlt_s.toFixed(2)}</td><td class="num">${r.redundancy.toFixed(2)}</td></tr>`;
    }).join("");
    $("secondary-table").innerHTML = secHdr + `<tbody>${secBody}</tbody>`;

    // Table 4: Fairness
    const fair = state.results.fairness || [];
    const fHdr = `<thead><tr><th>Source</th><th>Mode</th><th class="num">UDP (kbps)</th><th class="num">TCP (kbps)</th><th class="num">Retained (%)</th><th class="num">Jain</th></tr></thead>`;
    const fBody = fair.map((r) => {
      const cls = r.mode === "full" ? ' class="row-ours"' : "";
      return `<tr${cls}><td>${esc(r.source)}</td><td>${esc(r.mode)}</td><td class="num">${(r.udp_mbps * 1000).toFixed(1)}</td><td class="num">${(r.tcp_with_udp_mbps * 1000).toFixed(1)}</td><td class="num">${r.tcp_retention_pct.toFixed(1)}</td><td class="num">${r.jain_index.toFixed(3)}</td></tr>`;
    }).join("");
    $("fairness-table").innerHTML = fHdr + `<tbody>${fBody}</tbody>`;

    // Table 5: Linux validation
    const lnx = state.results.linux_matrix_summary || [];
    if (lnx.length > 0) {
      $("linux-empty").hidden = true;
      $("linux-wrap").hidden = false;
      $("dl-tbl5-csv").hidden = false;
      const lHdr = `<thead><tr><th class="num">Cond</th><th>Mode</th><th>Protocol</th><th class="num">n</th><th class="num">Stall (%)</th><th class="num">TTFT (ms)</th><th class="num">Copies/tok</th><th class="num">Delivered</th></tr></thead>`;
      const lBody = lnx.map((r) => {
        const cls = (r.protocol === "full" || r.protocol === "full_k10") ? ' class="row-ours"' : "";
        const mode = r.display_mode ? esc(r.display_mode) : "raw";
        return `<tr${cls}><td class="num">#${r.cond}</td><td>${mode}</td><td>${esc(r.protocol)}</td><td class="num">${r.n}</td><td class="num">${(r.stall_ratio * 100).toFixed(2)} ± ${((r.stall_ratio_ci || 0) * 100).toFixed(2)}</td><td class="num">${(r.ttft_s * 1000).toFixed(0)}</td><td class="num">${r.redundancy.toFixed(2)}</td><td class="num">${r.delivered_fraction.toFixed(2)}</td></tr>`;
      }).join("");
      $("linux-table").innerHTML = lHdr + `<tbody>${lBody}</tbody>`;
    }

    drawBurstLineChart();
    drawResultsDotPlot();
    drawAblationChart();
  }

  function renderSummaryTable() {
    const all = state.results.phase3_summary || [];
    const modeFilter = $("summary-mode-filter").value;
    const condFilter = $("summary-filter").value;
    const q = $("summary-search").value.trim().toLowerCase();

    const rows = all.filter((r) => {
      if (modeFilter !== "all" && r.display_mode !== modeFilter) return false;
      if (condFilter !== "all" && String(r.cond) !== condFilter) return false;
      if (q && !String(r.protocol).toLowerCase().includes(q) && !String(r.cond_label).toLowerCase().includes(q)) return false;
      return true;
    });

    const { col, dir } = state.summarySort;
    const mult = dir === "asc" ? 1 : -1;
    rows.sort((a, b) => {
      const av = a[col], bv = b[col];
      if (typeof av === "string" || typeof bv === "string") {
        const cmp = String(av).localeCompare(String(bv)) * mult;
        return cmp !== 0 ? cmp : (a.cond - b.cond);
      }
      const d = ((av ?? 0) - (bv ?? 0)) * mult;
      return d !== 0 ? d : ((a.stall_ratio ?? 0) - (b.stall_ratio ?? 0));
    });

    $("summary-count").textContent = `Showing ${rows.length} of ${all.length} rows · held-out seeds 0..29 (n=30) · click headers to sort`;
    $("summary-empty").hidden = rows.length > 0;
    $("summary-table").hidden = rows.length === 0;

    const cols = [
      { key: "cond", label: "Cond", num: true },
      { key: "display_mode", label: "Mode", num: false },
      { key: "protocol", label: "Protocol", num: false },
      { key: "stall_ratio", label: "Stall (%)", num: true },
      { key: "ttft_s", label: "TTFT (ms)", num: true },
      { key: "ttlt_s", label: "TTLT (s)", num: true },
      { key: "redundancy", label: "Copies / tok", num: true },
      { key: "wire_bytes_per_token", label: "Wire (B/tok)", num: true },
      { key: "redundancy_dropped_by_bucket", label: "Shed", num: true },
    ];
    const thead = `<thead><tr>${cols.map((c) => `<th class="${c.num ? "num" : ""}" data-sort="${c.key}">${c.label}${col === c.key ? `<span class="sort-ind">${dir === "asc" ? "▲" : "▼"}</span>` : ""}</th>`).join("")}</tr></thead>`;
    const tbody = rows.map((r) => {
      const cls = r.protocol === "full_k10" && r.display_mode === "paced" ? ' class="row-ours"' : "";
      return `<tr${cls}>
        <td class="num">#${r.cond}</td>
        <td>${esc(r.display_mode)}</td>
        <td>${esc(r.protocol)}</td>
        <td class="num">${(r.stall_ratio * 100).toFixed(2)} ± ${(r.stall_ratio_ci * 100).toFixed(2)}</td>
        <td class="num">${(r.ttft_s * 1000).toFixed(1)}</td>
        <td class="num">${r.ttlt_s.toFixed(2)}</td>
        <td class="num">${r.redundancy.toFixed(2)} ± ${r.redundancy_ci.toFixed(2)}</td>
        <td class="num">${r.wire_bytes_per_token.toFixed(1)}</td>
        <td class="num">${(r.redundancy_dropped_by_bucket ?? 0).toFixed(1)}</td>
      </tr>`;
    }).join("");
    const tbl = $("summary-table");
    tbl.innerHTML = thead + `<tbody>${tbody}</tbody>`;
    tbl.querySelectorAll("th[data-sort]").forEach((th) => {
      th.addEventListener("click", () => {
        const k = th.dataset.sort;
        state.summarySort = state.summarySort.col === k
          ? { col: k, dir: state.summarySort.dir === "asc" ? "desc" : "asc" }
          : { col: k, dir: "asc" };
        renderSummaryTable();
      });
    });
  }

  // ---------------- Figure 2: Numeric x-axis burst sweep ----------------
  function drawBurstLineChart() {
    const canvas = $("burst-line-canvas");
    const ctx = canvas.getContext("2d");
    const W = canvas.width, H = canvas.height;
    ctx.clearRect(0, 0, W, H);
    ctx.fillStyle = PALETTE.sheet;
    ctx.fillRect(0, 0, W, H);

    const summ = state.results.phase3_summary || [];
    const ptsDef = [[4, 1], [5, 2], [6, 4], [7, 8]];
    const protos = ["eloquent", "fixed4", "tcp", "full_k10"];

    const ml = 46, mr = 108, mt = 18, mb = 38;
    const pw = W - ml - mr, ph = H - mt - mb;

    let ymax = 1;
    for (const [cid] of ptsDef) {
      for (const p of protos) {
        const r = summ.find((x) => x.cond === cid && x.protocol === p && x.display_mode === "paced");
        if (r) ymax = Math.max(ymax, (r.stall_ratio + r.stall_ratio_ci) * 100);
      }
    }
    const ticks = niceTicks(ymax * 1.1, 5);
    const yTop = ticks[ticks.length - 1];
    const yOf = (val) => mt + ph - (Math.max(0, Math.min(yTop, val)) / yTop) * ph;
    const xNum = (b, j) => ml + 14 + ((b - 0.6) / 7.8) * (pw - 28) + (j - 1.5) * 4;

    ctx.strokeStyle = PALETTE.grid;
    ctx.font = "11px 'Cascadia Mono', Consolas, monospace";
    for (const tv of ticks) {
      const y = yOf(tv);
      ctx.beginPath(); ctx.moveTo(ml, y); ctx.lineTo(ml + pw, y); ctx.stroke();
      ctx.fillStyle = PALETTE.muted;
      ctx.textAlign = "right";
      ctx.fillText(`${tv}%`, ml - 6, y + 4);
    }

    ctx.fillStyle = PALETTE.muted;
    ctx.textAlign = "center";
    [[1, "1 (Bern)"], [2, "2"], [4, "4"], [8, "8"]].forEach(([b, lbl]) => {
      ctx.fillText(lbl, xNum(b, 1.5), mt + ph + 18);
    });

    const endLabels = [];
    protos.forEach((p, idx) => {
      const st = PROTO_STYLE[p];
      ctx.save();
      ctx.strokeStyle = st.color;
      ctx.fillStyle = st.color;
      ctx.lineWidth = p === "full_k10" ? 2.4 : 1.6;
      ctx.setLineDash(st.dash);
      ctx.beginPath();
      let lastY = mt + ph;
      ptsDef.forEach(([cid, b], i) => {
        const r = summ.find((x) => x.cond === cid && x.protocol === p && x.display_mode === "paced");
        if (!r) return;
        const xx = xNum(b, idx), yy = yOf(r.stall_ratio * 100);
        lastY = yy;
        if (i === 0) ctx.moveTo(xx, yy); else ctx.lineTo(xx, yy);
      });
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.lineWidth = 1;
      ptsDef.forEach(([cid, b]) => {
        const r = summ.find((x) => x.cond === cid && x.protocol === p && x.display_mode === "paced");
        if (!r) return;
        const v = r.stall_ratio * 100, ci = r.stall_ratio_ci * 100;
        const xx = xNum(b, idx), yy = yOf(v);
        ctx.beginPath(); ctx.moveTo(xx, yOf(v + ci)); ctx.lineTo(xx, yOf(v - ci)); ctx.stroke();
        ctx.beginPath(); ctx.arc(xx, yy, p === "full_k10" ? 3.5 : 2.5, 0, Math.PI * 2); ctx.fill();
      });
      ctx.restore();
      endLabels.push({ p, label: st.label, color: st.color, y: lastY });
    });

    endLabels.sort((a, b) => a.y - b.y);
    for (let i = 1; i < endLabels.length; i++) {
      if (endLabels[i].y - endLabels[i - 1].y < 14) endLabels[i].y = endLabels[i - 1].y + 14;
    }
    const maxY = mt + ph - 4;
    if (endLabels.length && endLabels[endLabels.length - 1].y > maxY) {
      endLabels[endLabels.length - 1].y = maxY;
      for (let i = endLabels.length - 2; i >= 0; i--) {
        if (endLabels[i + 1].y - endLabels[i].y < 14) endLabels[i].y = endLabels[i + 1].y - 14;
      }
    }
    ctx.textAlign = "left";
    endLabels.forEach((lbl) => {
      ctx.fillStyle = lbl.color;
      ctx.font = lbl.p === "full_k10" ? "bold 11px 'Cascadia Mono', Consolas, monospace" : "11px 'Cascadia Mono', Consolas, monospace";
      ctx.fillText(lbl.label, ml + pw + 8, Math.max(mt + 10, Math.min(mt + ph, lbl.y + 4)));
    });
    ctx.strokeStyle = PALETTE.border;
    ctx.strokeRect(ml, mt, pw, ph);
  }

  // ---------------- Figure 3: Dot-and-whisker with Sqrt / Linear scale ----------------
  function drawResultsDotPlot() {
    const canvas = $("results-bar-canvas");
    const ctx = canvas.getContext("2d");
    const W = canvas.width, H = canvas.height;
    ctx.clearRect(0, 0, W, H);
    ctx.fillStyle = PALETTE.sheet;
    ctx.fillRect(0, 0, W, H);

    const key = state.chartMetric;
    const mode = state.fig3Mode;
    const useSqrt = state.fig3Scale === "sqrt";
    const scale = key === "stall_ratio" ? 100 : key === "ttft_s" ? 1000 : 1;
    const unit = key === "stall_ratio" ? "%" : "";
    const showConds = [1, 4, 6, 7, 10, 11];
    const condLbl = { 1: "Clean", 4: "Bern 5%", 6: "GE b=4", 7: "GE b=8", 10: "RTT 200", 11: "1 Mbps" };
    const protos = ["tcp", "eloquent", "fixed4", "full_k10"];
    const pCol = { tcp: "#1c1b18", eloquent: "#615e56", fixed4: "#9c988d", full_k10: "#b83227" };
    const summ = state.results.phase3_summary || [];

    const ml = 50, mr = 14, mt = 18, mb = 52;
    const pw = W - ml - mr, ph = H - mt - mb;

    let ymax = 1;
    for (const cid of showConds) {
      for (const p of protos) {
        const r = summ.find((x) => x.cond === cid && x.protocol === p && x.display_mode === mode);
        if (r) ymax = Math.max(ymax, ((r[key] || 0) + (r[key + "_ci"] || 0)) * scale);
      }
    }

    let ticks, yOf;
    if (useSqrt) {
      const top = niceTicks(ymax * 1.05, 4).slice(-1)[0];
      const baseTicks = key === "stall_ratio" ? [0, 1, 2, 4, 8, 12, 16, 20] : niceTicks(top, 5);
      ticks = baseTicks.filter((t) => t <= top * 1.05);
      if (ticks[ticks.length - 1] < ymax) ticks.push(top);
      const yTop = Math.max(ticks[ticks.length - 1], ymax, 1);
      yOf = (v) => mt + ph - (Math.sqrt(Math.max(0, Math.min(yTop, v))) / Math.sqrt(yTop)) * ph;
    } else {
      ticks = niceTicks(ymax * 1.08, 5);
      const yTop = ticks[ticks.length - 1];
      yOf = (v) => mt + ph - (Math.max(0, Math.min(yTop, v)) / yTop) * ph;
    }

    ctx.strokeStyle = PALETTE.grid;
    ctx.font = "11px 'Cascadia Mono', Consolas, monospace";
    for (const tv of ticks) {
      const y = yOf(tv);
      ctx.beginPath(); ctx.moveTo(ml, y); ctx.lineTo(ml + pw, y); ctx.stroke();
      ctx.fillStyle = PALETTE.muted;
      ctx.textAlign = "right";
      ctx.fillText(`${tv}${unit}`, ml - 6, y + 4);
    }

    const gw = pw / showConds.length;
    showConds.forEach((cid, i) => {
      const cx = ml + (i + 0.5) * gw;
      protos.forEach((p, j) => {
        const r = summ.find((x) => x.cond === cid && x.protocol === p && x.display_mode === mode);
        if (!r) return;
        const val = (r[key] || 0) * scale;
        const ci = (r[key + "_ci"] || 0) * scale;
        const xx = cx + (j - 1.5) * 14;
        const yy = yOf(val);
        ctx.strokeStyle = pCol[p];
        ctx.fillStyle = pCol[p];
        ctx.lineWidth = p === "full_k10" ? 2 : 1.5;
        ctx.beginPath(); ctx.moveTo(xx, yOf(val + ci)); ctx.lineTo(xx, yOf(Math.max(0, val - ci))); ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(xx - 3, yOf(val + ci)); ctx.lineTo(xx + 3, yOf(val + ci));
        ctx.moveTo(xx - 3, yOf(Math.max(0, val - ci))); ctx.lineTo(xx + 3, yOf(Math.max(0, val - ci)));
        ctx.stroke();
        ctx.beginPath(); ctx.arc(xx, yy, p === "full_k10" ? 4.2 : 3.2, 0, Math.PI * 2); ctx.fill();
      });
      ctx.fillStyle = PALETTE.ink2;
      ctx.font = "11px 'Cascadia Mono', Consolas, monospace";
      ctx.textAlign = "center";
      ctx.fillText(condLbl[cid], cx, mt + ph + 18);
    });

    ctx.strokeStyle = PALETTE.border;
    ctx.strokeRect(ml, mt, pw, ph);

    let lx = ml;
    protos.forEach((p) => {
      ctx.fillStyle = pCol[p];
      ctx.beginPath(); ctx.arc(lx + 5, H - 13, 4, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = p === "full_k10" ? PALETTE.oursDark : PALETTE.ink2;
      ctx.font = p === "full_k10" ? "bold 11px 'Cascadia Mono', Consolas, monospace" : "11px 'Cascadia Mono', Consolas, monospace";
      ctx.textAlign = "left";
      ctx.fillText(PROTO_STYLE[p].label, lx + 14, H - 9);
      lx += p === "eloquent" ? 132 : p === "tcp" ? 100 : 108;
    });
  }

  // ---------------- Figure 4: Dedicated Ablation Chart ----------------
  function drawAblationChart() {
    const canvas = $("ablation-canvas");
    const ctx = canvas.getContext("2d");
    const W = canvas.width, H = canvas.height;
    ctx.clearRect(0, 0, W, H);
    ctx.fillStyle = PALETTE.sheet;
    ctx.fillRect(0, 0, W, H);

    const summ = state.results.phase3_summary || [];
    const conds = [6, 7, 10];
    const clbl = { 6: "GE 5% burst 4 (RTT 50)", 7: "GE 5% burst 8 (RTT 50)", 10: "GE 5% burst 4 (RTT 200)" };
    const modes = [
      { label: "Eloquent (raw)", p: "eloquent", m: "raw", col: "#615e56" },
      { label: "Redundancy only", p: "full_k10", m: "raw", col: "#8c887e" },
      { label: "Pacing only (k=4)", p: "fixed4", m: "paced", col: "#b5b1a6" },
      { label: "Full k_max=10", p: "full_k10", m: "paced", col: "#b83227" },
      { label: "Full k_max=6", p: "full_k6", m: "paced", col: "#7a1f18" },
    ];

    const panel = (x0, x1, key, scale, unit, title) => {
      const y0 = 28, y1 = H - 58, pw = x1 - x0, ph = y1 - y0;
      let ymax = 1;
      conds.forEach((c) => modes.forEach((md) => {
        const r = summ.find((x) => x.cond === c && x.protocol === md.p && x.display_mode === md.m);
        if (r) ymax = Math.max(ymax, ((r[key] || 0) + (r[key + "_ci"] || 0)) * scale);
      }));
      const ticks = niceTicks(ymax * 1.1, 4);
      const yTop = ticks[ticks.length - 1];
      ctx.fillStyle = PALETTE.ink;
      ctx.font = "bold 12px 'Bahnschrift', Arial, sans-serif";
      ctx.textAlign = "left";
      ctx.fillText(title, x0, 18);

      ctx.strokeStyle = PALETTE.grid;
      ctx.font = "11px 'Cascadia Mono', Consolas, monospace";
      ticks.forEach((tv) => {
        const yy = y1 - (tv / yTop) * ph;
        ctx.beginPath(); ctx.moveTo(x0, yy); ctx.lineTo(x1, yy); ctx.stroke();
        ctx.fillStyle = PALETTE.muted;
        ctx.textAlign = "right";
        ctx.fillText(`${tv}${unit}`, x0 - 6, yy + 4);
      });

      const gw = pw / conds.length;
      const bw = (gw * 0.78) / modes.length;
      conds.forEach((c, i) => {
        const gx = x0 + i * gw + gw * 0.11;
        modes.forEach((md, j) => {
          const r = summ.find((x) => x.cond === c && x.protocol === md.p && x.display_mode === md.m);
          if (!r) return;
          const val = (r[key] || 0) * scale, ci = (r[key + "_ci"] || 0) * scale;
          const bx = gx + j * bw + 2, bh = (val / yTop) * ph;
          ctx.fillStyle = md.col;
          ctx.fillRect(bx, y1 - bh, bw - 4, bh);
          const mid = bx + (bw - 4) / 2;
          ctx.strokeStyle = PALETTE.ink;
          ctx.lineWidth = 1;
          ctx.beginPath();
          ctx.moveTo(mid, Math.max(y0, y1 - ((val + ci) / yTop) * ph));
          ctx.lineTo(mid, Math.min(y1, y1 - ((Math.max(0, val - ci)) / yTop) * ph));
          ctx.stroke();
        });
        ctx.fillStyle = PALETTE.ink2;
        ctx.textAlign = "center";
        ctx.font = "11px 'Cascadia Mono', Consolas, monospace";
        ctx.fillText(clbl[c], x0 + (i + 0.5) * gw, y1 + 18);
      });
      ctx.strokeStyle = PALETTE.border;
      ctx.strokeRect(x0, y0, pw, ph);
    };

    panel(52, 570, "stall_ratio", 100, "%", "Stall ratio (%) — lower is better");
    panel(650, 1170, "redundancy", 1, "", "Extra copies per token — lower is cheaper");

    let lx = 52;
    modes.forEach((md) => {
      ctx.fillStyle = md.col;
      ctx.fillRect(lx, H - 20, 12, 12);
      ctx.fillStyle = md.p === "full_k10" && md.m === "paced" ? PALETTE.oursDark : PALETTE.ink2;
      ctx.font = "11px 'Cascadia Mono', Consolas, monospace";
      ctx.textAlign = "left";
      ctx.fillText(md.label, lx + 17, H - 10);
      lx += 190;
    });
  }

  // ---------------- Downloads ----------------
  function bindDownloads() {
    $("dl-fig1-png").addEventListener("click", () => downloadCanvasPng($("telemetry-canvas"), "fig1_live_telemetry.png"));
    $("dl-fig1-csv").addEventListener("click", () => {
      if (!state.simData) return;
      downloadCsv(state.simData.runs.full.k_log || [], "fig1_k_log.csv");
    });
    $("dl-fig2-png").addEventListener("click", () => downloadCanvasPng($("burst-line-canvas"), "fig2_burst_sweep.png"));
    $("dl-fig2-csv").addEventListener("click", () => {
      const rows = (state.results.phase3_summary || []).filter((r) => [4, 5, 6, 7].includes(r.cond));
      downloadCsv(rows, "fig2_burst_sweep.csv");
    });
    $("dl-fig3-png").addEventListener("click", () => downloadCanvasPng($("results-bar-canvas"), "fig3_condition_comparison.png"));
    $("dl-fig3-csv").addEventListener("click", () => {
      const rows = (state.results.phase3_summary || []).filter((r) => [1, 4, 6, 7, 10, 11].includes(r.cond) && r.display_mode === state.fig3Mode);
      downloadCsv(rows, `fig3_comparison_${state.fig3Mode}.csv`);
    });
    $("dl-fig4-png").addEventListener("click", () => downloadCanvasPng($("ablation-canvas"), "fig4_ablation.png"));
    $("dl-fig4-csv").addEventListener("click", () => downloadCsv(state.results.phase3_ablation || [], "fig4_ablation.csv"));
    $("dl-tbl1-csv").addEventListener("click", () => downloadCsv(state.results.phase3_ablation || [], "table1_ablation.csv"));
    $("dl-tbl2-csv").addEventListener("click", () => downloadCsv(state.results.phase3_summary || [], "table2_phase3_summary.csv"));
    $("dl-tbl3-csv").addEventListener("click", () => downloadCsv(state.results.secondary_lengths || [], "table3_secondary_lengths.csv"));
    $("dl-tbl4-csv").addEventListener("click", () => downloadCsv(state.results.fairness || [], "table4_fairness.csv"));
    $("dl-tbl5-csv").addEventListener("click", () => downloadCsv(state.results.linux_matrix_summary || [], "table5_linux_validation.csv"));
    $("dl-sb-png").addEventListener("click", () => downloadCanvasPng($("sandbox-canvas"), "sandbox_telemetry.png"));
    $("dl-sb-csv").addEventListener("click", () => {
      if (!state.sbData) return;
      downloadCsv(state.sbData.runs.full.k_log || [], "sandbox_k_log.csv");
    });
  }

  // ---------------- Tab 3: Controller Sandbox ----------------
  function populateSandboxControls() {
    const bind = (id, outId, fmt) => {
      const el = $(id);
      const upd = () => { $(outId).textContent = fmt(el.value); };
      el.addEventListener("input", upd);
      upd();
    };
    bind("sl-lf", "lbl-lf", (v) => `${parseFloat(v).toFixed(1)}%`);
    bind("sl-bm", "lbl-bm", (v) => `${parseFloat(v).toFixed(1)}×`);
    bind("sl-bl", "lbl-bl", (v) => `${v} ms`);
    bind("sl-bh", "lbl-bh", (v) => `${v} ms`);
    bind("sl-km", "lbl-km", (v) => `${v}`);
    bind("sl-rl", "lbl-rl", (v) => (parseFloat(v) > 0 ? `${v} kbps` : "Off"));
    bind("sl-loss", "lbl-loss", (v) => `${v}%`);
    bind("sl-burst", "lbl-burst", (v) => `${v} pkts`);
    bind("sl-rtt", "lbl-rtt", (v) => `${v} ms`);
    bind("sl-bw", "lbl-bw", (v) => `${parseFloat(v).toFixed(1)} Mbps`);

    const updateSeedWarning = () => {
      const seed = parseInt($("sb-seed").value, 10) || 0;
      const inHeldOut = seed >= 0 && seed <= 29;
      $("sb-seed-warning").hidden = !(state.sbSeedSet === "held_out" || inHeldOut);
    };

    $("sb-seedset-btns").querySelectorAll(".seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        $("sb-seedset-btns").querySelectorAll(".seg-btn").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        state.sbSeedSet = b.dataset.seedset;
        $("sb-seed").value = state.sbSeedSet === "tuning" ? "1000" : "1";
        updateSeedWarning();
      });
    });
    $("sb-seed").addEventListener("input", updateSeedWarning);
    updateSeedWarning();

    $("btn-sb-reset").addEventListener("click", () => {
      const c = state.meta.spec_config;
      $("sl-lf").value = String((c.loss_floor * 100).toFixed(1));
      $("sl-bm").value = String(c.burst_mult);
      $("sl-bl").value = String(c.buf_low_ms);
      $("sl-bh").value = String(c.buf_high_ms);
      $("sl-km").value = String(c.k_max);
      $("sl-rl").value = c.rate_limit_bps ? String(Math.round(c.rate_limit_bps / 1000)) : "0";
      ["sl-lf", "sl-bm", "sl-bl", "sl-bh", "sl-km", "sl-rl"].forEach((id) => $(id).dispatchEvent(new Event("input")));
    });

    $("sandbox-form").addEventListener("submit", (e) => { e.preventDefault(); runSandbox(); });
    $("btn-sb-replay").addEventListener("click", () => {
      if (!state.sbData) return;
      state.simData = state.sbData;
      prepareLiveReplay(state.sbData);
      switchTab("live");
      startPlayback();
    });
  }

  async function runSandbox() {
    clearError();
    setLoading(true);
    $("btn-sb-run").disabled = true;
    $("sb-status").textContent = "Running custom experiment…";
    const rlKbps = parseFloat($("sl-rl").value) || 0;
    const payload = {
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
      display_mode: $("sb-display-mode").value,
      trace_file: $("sb-trace").value || null,
      seed: parseInt($("sb-seed").value, 10) || 1000,
      driver: "sim",
    };

    try {
      const resp = await fetch("/api/simulate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.error || `Simulation error (${resp.status})`);
      state.sbData = data;
      $("btn-sb-replay").disabled = false;
      $("sb-empty").hidden = true;
      $("sb-results").hidden = false;
      $("sb-status").textContent = `${data.condition.label} · mode=${data.display_mode} · ${data.trace_info.filename} · seed ${data.seed}`;
      $("sb-seed-note").textContent = `Seed ${data.seed} [${data.seed_set}] · Commit ${data.git_commit}`;

      const row = (label, run, isOurs) => {
        const m = run.metrics;
        return `<tr${isOurs ? ' class="row-ours"' : ""}>
          <td>${label}</td>
          <td class="num">${(m.stall_ratio * 100).toFixed(2)}</td>
          <td class="num">${run.stall_events.length}</td>
          <td class="num">${m.ttft_s != null ? (m.ttft_s * 1000).toFixed(1) : "—"}</td>
          <td class="num">${m.ttlt_s != null ? m.ttlt_s.toFixed(2) : "—"}</td>
          <td class="num">${(m.redundancy ?? 0).toFixed(2)}</td>
          <td class="num">${(m.wire_bytes_per_token ?? 0).toFixed(1)}</td>
          <td class="num">${m.redundancy_dropped_by_bucket ?? 0}</td>
        </tr>`;
      };
      $("sb-table").innerHTML =
        `<thead><tr><th>Protocol</th><th class="num">Stall (%)</th><th class="num">Events</th><th class="num">TTFT (ms)</th><th class="num">TTLT (s)</th><th class="num">Copies / tok</th><th class="num">Wire (B/tok)</th><th class="num">Shed</th></tr></thead>` +
        `<tbody>${row("TCP + SSE (model)", data.runs.tcp, false)}${row("Eloquent-style UDP", data.runs.eloquent, false)}${row("Full adaptive (custom)", data.runs.full, true)}</tbody>`;

      drawTelemetryCanvas($("sandbox-canvas"), data, null);
    } catch (err) {
      $("sb-status").textContent = "Run failed.";
      showError(err.message || "Sandbox request failed.");
    } finally {
      setLoading(false);
      $("btn-sb-run").disabled = false;
    }
  }

  init();
})();
