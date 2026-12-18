/* Dashboard renderers: topbar, stats, instances, monitor, ports, sync, logs, tail. */
(function () {
  "use strict";

  const A = window.InstaApp;
  const {
    t,
    state,
    $,
    esc,
    truncate,
    fmtTime,
    fmtDateTime,
    fmtRelative,
    fmtBytes,
    fmtPct,
    clampPct,
    fmtUptime,
    fmtDuration,
    stateTone,
    stateLabel,
    machines,
    findMachine,
    tunnels,
    sessions,
    syncData,
    tunnelUrl,
    specText,
    setSelectOptions,
  } = A;

  function renderTopology() {
    if (A.renderTopology) A.renderTopology();
  }

  // ---------------------------------------------------------------------------
  // Rendering
  // ---------------------------------------------------------------------------

  function renderAll() {
    renderTopbar();
    renderBanner();
    renderStats();
    renderMachines();
    renderMonitor();
    renderPorts();
    renderSync();
    renderTopology();
    renderSelects();
  }

  function renderTopbar() {
    const ov = state.overview || {};
    const selected = findMachine(ov.selected);
    const selectedPill = $("selected-pill");
    if (selectedPill) {
      selectedPill.textContent = selected
        ? t("selected_named", { name: selected.name, id: selected.id })
        : ov.selected
          ? t("selected_id", { id: ov.selected })
          : t("selected_none");
      selectedPill.classList.toggle("pill-muted", !ov.selected);
    }
    const sub = $("brand-sub");
    if (sub) {
      const parts = [];
      if (ov.version) parts.push(`v${ov.version}`);
      if (ov.settings && ov.settings.remote_root) {
        parts.push(`remote_root ${ov.settings.remote_root}`);
      }
      if (state.lastOverviewAt) {
        parts.push(t("updated_at", { time: fmtTime(state.lastOverviewAt / 1000) }));
      } else {
        parts.push(t("sync_connecting_dots"));
      }
      sub.textContent = parts.join(" · ");
    }
    const pill = $("sync-status-pill");
    const pillText = $("sync-status-text");
    if (pill && pillText) {
      pill.classList.remove("ok", "warn", "error");
      if (state.busy) {
        pill.classList.add("warn");
        pillText.textContent = state.busy;
      } else if (state.connectionError) {
        pill.classList.add("error");
        pillText.textContent = t("sync_error");
      } else if (!state.refreshEnabled) {
        pill.classList.add("warn");
        pillText.textContent = t("sync_paused");
      } else if (state.lastOverviewAt) {
        pill.classList.add("ok");
        pillText.textContent = t("sync_live");
      } else {
        pillText.textContent = t("sync_connecting");
      }
    }
    const autoBtn = $("btn-auto-refresh");
    if (autoBtn) {
      autoBtn.title = state.refreshEnabled ? t("btn_auto_pause") : t("btn_auto_resume");
      autoBtn.classList.toggle("btn-primary", !state.refreshEnabled);
      autoBtn.innerHTML = state.refreshEnabled
        ? '<svg viewBox="0 0 24 24" class="icon"><path d="M8 5v14M16 5v14" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>'
        : '<svg viewBox="0 0 24 24" class="icon"><path d="M8 5l11 7-11 7V5Z" fill="currentColor"/></svg>';
    }
    const refreshBtn = $("btn-refresh");
    if (refreshBtn) {
      refreshBtn.disabled = state.overviewLoading;
      refreshBtn.innerHTML = state.overviewLoading
        ? `<span class="spinner"></span> ${esc(t("btn_refreshing"))}`
        : `<svg viewBox="0 0 24 24" class="icon"><path d="M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg> ${esc(t("btn_refresh"))}`;
    }
  }

  function renderBanner() {
    const el = $("banner");
    if (!el) return;
    const ov = state.overview;
    let tone = "";
    let message = "";
    if (!ov && state.connectionError) {
      tone = "error";
      message = t("banner_load_failed", { err: state.connectionError });
    } else if (ov && !ov.has_key) {
      tone = "warn";
      message = t("no_key");
    } else if (state.connectionError) {
      tone = "error";
      message = t("banner_comm_error", { err: state.connectionError });
    } else if (ov && ov.error) {
      tone = "error";
      message = t("banner_api_failed", { err: ov.error });
    }
    if (!message) {
      el.className = "banner hidden";
      el.textContent = "";
      return;
    }
    el.className = `banner ${tone}`.trim();
    el.textContent = message;
  }

  function renderStats() {
    const el = $("stats-grid");
    if (!el) return;
    const list = machines();
    const running = list.filter((m) => m.state === "running").length;
    const paused = list.filter(
      (m) => m.state === "suspended" || m.state === "stopped"
    ).length;
    const sync = syncData();
    const totals = sync.totals || {};
    const tunnelsCount = tunnels().length;
    const panelTunnels = tunnels().filter((t) => t.owner === "panel").length;
    const sessionsCount = sessions().length;
    const tiles = [
      {
        label: t("stat_total_machines"),
        value: String(list.length),
        sub: list.length ? t("stat_total_sub", { running, paused }) : t("stat_none"),
        icon: "cloud",
      },
      {
        label: t("stat_running"),
        value: String(running),
        sub: state.overview && state.overview.selected
          ? t("stat_selected_cur", { id: state.overview.selected })
          : t("stat_selected_none"),
        icon: "play",
      },
      {
        label: t("stat_sessions"),
        value: String(sessionsCount),
        sub: sessionsCount ? t("stat_sessions_sub") : t("stat_sessions_none"),
        icon: "terminal",
      },
      {
        label: t("stat_ports"),
        value: String(tunnelsCount),
        sub: tunnelsCount
          ? t("stat_ports_sub", { panel: panelTunnels, session: tunnelsCount - panelTunnels })
          : t("stat_ports_none"),
        icon: "link",
      },
      {
        label: t("stat_sync_traffic"),
        value: `${fmtBytes((totals.bytes_read || 0) + (totals.bytes_written || 0))}`,
        sub: `↓ ${fmtBytes(totals.bytes_read || 0)} · ↑ ${fmtBytes(totals.bytes_written || 0)}`,
        icon: "sync",
      },
    ];
    el.innerHTML = tiles
      .map(
        (tile) => `
        <div class="stat-tile">
          <div class="stat-icon">${statIcon(tile.icon)}</div>
          <div class="stat-body">
            <div class="stat-label">${esc(tile.label)}</div>
            <div class="stat-value">${esc(tile.value)}</div>
            <div class="stat-sub">${esc(tile.sub)}</div>
          </div>
        </div>`
      )
      .join("");
  }

  function statIcon(name) {
    const icons = {
      cloud:
        '<path d="M6.5 17.5h11a4 4 0 0 0 .6-7.95A6 6 0 0 0 6.6 8.6a4.5 4.5 0 0 0-.1 8.9Z" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/>',
      play:
        '<path d="M8 5l11 7-11 7V5Z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/>',
      terminal:
        '<path d="M5 7l4 5-4 5M12 17h7" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>',
      link:
        '<path d="M10 14a4 4 0 0 0 5.7 0l2.6-2.6a4 4 0 0 0-5.7-5.7L11.4 7M14 10a4 4 0 0 0-5.7 0l-2.6 2.6a4 4 0 0 0 5.7 5.7l1.2-1.3" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/>',
      sync:
        '<path d="M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>',
    };
    return `<svg viewBox="0 0 24 24" class="icon">${icons[name] || icons.cloud}</svg>`;
  }

  function renderMachines() {
    const grid = $("machine-grid");
    const empty = $("machine-empty");
    if (!grid) return;
    const ov = state.overview || {};
    const list = machines();
    if (!list.length) {
      grid.innerHTML = "";
      if (empty) {
        empty.classList.toggle("hidden", !ov.has_key);
        if (!ov.has_key) {
          empty.classList.add("hidden");
        }
      }
      return;
    }
    if (empty) empty.classList.add("hidden");
    const selected = ov.selected || "";
    const busy = Boolean(state.busy);
    grid.innerHTML = list
      .map((m) => {
        const tone = stateTone(m.state);
        const isSelected = selected === m.id;
        const focused = state.focusMachine === m.id;
        const sample = (ov.samples && ov.samples[m.id]) || null;
        const spec = m.spec || {};
        const chips = [`<span class="meta-chip">${esc(specText(m))}</span>`];
        if (m.region) chips.push(`<span class="meta-chip">${esc(m.region)}</span>`);
        if (m.hostname) chips.push(`<span class="meta-chip">${esc(m.hostname)}</span>`);
        if (m.createdAt) {
          chips.push(
            `<span class="meta-chip">${esc(t("card_created", { time: fmtDateTime(m.createdAt) }))}</span>`
          );
        }
        if (m.desiredState && m.desiredState !== m.state) {
          chips.push(
            `<span class="meta-chip">${esc(t("card_desired", { state: stateLabel(m.desiredState) }))}</span>`
          );
        }
        const actions = [];
        if (m.state === "running") {
          actions.push(
            `<button class="btn btn-sm ${isSelected ? "btn-secondary" : "btn-primary"}" type="button" data-card-action="select" data-id="${esc(
              m.id
            )}" ${isSelected || busy ? "disabled" : ""}>${esc(
              isSelected ? t("btn_selected") : t("btn_select")
            )}</button>`
          );
          actions.push(
            `<button class="btn btn-sm btn-secondary" type="button" data-card-action="suspend" data-id="${esc(
              m.id
            )}" ${busy ? "disabled" : ""}>${esc(t("btn_suspend"))}</button>`
          );
        } else if (m.state === "suspended") {
          actions.push(
            `<button class="btn btn-sm btn-primary" type="button" data-card-action="resume" data-id="${esc(
              m.id
            )}" ${busy ? "disabled" : ""}>${esc(t("btn_resume"))}</button>`
          );
        } else if (m.state === "stopped") {
          actions.push(
            `<button class="btn btn-sm btn-primary" type="button" data-card-action="start" data-id="${esc(
              m.id
            )}" ${busy ? "disabled" : ""}>${esc(t("btn_start"))}</button>`
          );
        }
        actions.push(
          `<button class="btn btn-sm btn-secondary" type="button" data-card-action="manage" data-id="${esc(
            m.id
          )}" ${busy ? "disabled" : ""}>${esc(t("btn_manage"))}</button>`
        );
        const sampleLine =
          sample && (sample.cpu_percent != null || sample.mem_total_bytes)
            ? `<div class="card-meta">
                <span class="meta-chip">CPU ${esc(fmtPct(sample.cpu_percent))}</span>
                <span class="meta-chip">${esc(
                  t("card_mem", {
                    val: sample.mem_total_bytes
                      ? fmtPct((sample.mem_used_bytes / sample.mem_total_bytes) * 100)
                      : "—",
                  })
                )}</span>
                <span class="meta-chip">${esc(
                  t("card_procs", {
                    val: sample.process_count != null ? sample.process_count : "—",
                  })
                )}</span>
              </div>`
            : "";
        return `
          <article class="machine-card ${isSelected ? "selected" : ""} ${
          focused ? "focused" : ""
        }" data-machine-id="${esc(m.id)}" title="${esc(t("card_click_title"))}">
            <div class="card-head">
              <div style="min-width:0">
                <div class="machine-name">${esc(m.name)}</div>
                <div class="machine-id">${esc(m.id)}</div>
              </div>
              <span class="state-badge ${tone}">${esc(stateLabel(m.state))}</span>
            </div>
            <div class="card-meta">${chips.join("")}</div>
            ${sampleLine}
            ${isSelected ? `<div class="card-meta"><span class="badge badge-info">${esc(t("card_badge_selected"))}</span></div>` : ""}
            <div class="card-actions">${actions.join("")}</div>
          </article>`;
      })
      .join("");
  }

  function renderSelects() {
    const list = machines();
    const machineOptions = list.length
      ? list.map((m) => ({
          value: m.id,
          label: `${m.name} · ${m.id} · ${stateLabel(m.state)}`,
        }))
      : [{ value: "", label: t("no_machines_opt") }];
    setSelectOptions($("monitor-machine"), machineOptions, state.monitorMachine);
    const portMachine = $("port-machine");
    if (portMachine) {
      const sorted = list
        .slice()
        .sort((a, b) => (b.state === "running" ? 1 : 0) - (a.state === "running" ? 1 : 0));
      const opts = sorted.length
        ? sorted.map((m) => ({
            value: m.id,
            label: `${m.name} · ${m.id}${m.state === "running" ? "" : ` (${stateLabel(m.state)})`}`,
          }))
        : [{ value: "", label: t("no_machines_opt") }];
      const current =
        portMachine.value ||
        (list.find((m) => m.state === "running") || list[0] || {}).id ||
        "";
      setSelectOptions(portMachine, opts, current);
    }
    setSelectOptions($("tail-machine"), machineOptions, state.tail.machineId);
    const logMachine = $("log-machine");
    if (logMachine) {
      const current = logMachine.value;
      setSelectOptions(
        logMachine,
        [{ value: "", label: t("all_machines_opt") }].concat(machineOptions.filter((o) => o.value)),
        current
      );
    }
  }

  function renderMonitor() {
    const content = $("monitor-content");
    const empty = $("monitor-empty");
    const errEl = $("monitor-error");
    const sampleBtn = $("btn-sample");
    if (!content || !empty) return;
    const target = findMachine(state.monitorMachine);
    const running = target && target.state === "running";
    content.classList.toggle("hidden", !running);
    empty.classList.toggle("hidden", running);
    if (!running) {
      empty.innerHTML = target
        ? `<strong>${esc(
            t("monitor_stopped_title", { name: target.name, state: stateLabel(target.state) })
          )}</strong><span>${esc(t("monitor_stopped_sub"))}</span>`
        : `<strong>${esc(t("monitor_no_machines_title"))}</strong><span>${esc(
            t("monitor_no_machines_sub")
          )}</span>`;
    }
    if (errEl) {
      errEl.textContent = state.monitorError || "";
      errEl.classList.toggle("hidden", !state.monitorError);
    }
    if (sampleBtn) {
      sampleBtn.disabled = !running || state.sampleLoading;
      sampleBtn.innerHTML = state.sampleLoading
        ? `<span class="spinner"></span> ${esc(t("btn_sampling"))}`
        : esc(t("btn_sample"));
    }
    if (!running) return;
    const sample = state.monitorSample;
    const gauges = $("monitor-gauges");
    const meta = $("monitor-meta");
    if (gauges) {
      const memPct =
        sample && sample.mem_total_bytes
          ? (sample.mem_used_bytes / sample.mem_total_bytes) * 100
          : null;
      const disk = (sample && sample.disk) || null;
      const diskTotal = disk
        ? Number(disk.total_bytes || 0)
        : 0;
      const diskUsed = disk
        ? Number(disk.used_bytes != null ? disk.used_bytes : diskTotal - Number(disk.free_bytes || 0))
        : 0;
      const diskPct = diskTotal > 0 ? (diskUsed / diskTotal) * 100 : null;
      const defs = [
        {
          label: "CPU",
          value: sample ? sample.cpu_percent : null,
          color: "var(--primary)",
          sub:
            sample && sample.cpu_percent != null
              ? t("monitor_cores", { n: sample.cpu_count || "?" })
              : "—",
        },
        {
          label: t("monitor_mem"),
          value: memPct,
          color: "var(--secondary)",
          sub:
            sample && sample.mem_total_bytes
              ? `${fmtBytes(sample.mem_used_bytes)} / ${fmtBytes(sample.mem_total_bytes)}`
              : "—",
        },
        {
          label: t("monitor_disk"),
          value: diskPct,
          color: "#f5b74a",
          sub:
            disk && diskTotal
              ? `${fmtBytes(diskUsed)} / ${fmtBytes(diskTotal)}`
              : "—",
        },
      ];
      gauges.innerHTML = defs
        .map(
          (g) => `
          <div class="gauge">
            <div class="gauge-ring" style="--value:${clampPct(g.value).toFixed(
              1
            )};--gauge-color:${esc(g.color)}">
              <div class="gauge-center">
                <strong>${g.value == null ? "—" : esc(fmtPct(g.value))}</strong>
                <span>${esc(g.value == null ? t("monitor_no_data") : g.label)}</span>
              </div>
            </div>
            <div class="gauge-label">${esc(g.label)}${g.sub !== "—" ? ` · ${esc(g.sub)}` : ""}</div>
          </div>`
        )
        .join("");
    }
    if (meta) {
      const load =
        sample && Array.isArray(sample.load)
          ? sample.load.map((x) => Number(x).toFixed(2)).join(" / ")
          : "—";
      meta.innerHTML = `
        <div class="meta-cell"><span>${esc(t("monitor_load"))}</span><strong>${esc(load)}</strong></div>
        <div class="meta-cell"><span>${esc(t("monitor_uptime"))}</span><strong>${esc(
          sample ? fmtUptime(sample.uptime_s) : "—"
        )}</strong></div>
        <div class="meta-cell"><span>${esc(t("monitor_proc_count"))}</span><strong>${esc(
          sample && sample.process_count != null ? sample.process_count : "—"
        )}</strong></div>
        <div class="meta-cell"><span>${esc(t("monitor_hostname"))}</span><strong title="${esc(
          (sample && sample.hostname) || ""
        )}">${esc((sample && sample.hostname) || "—")}</strong></div>`;
    }
    renderMonitorChart();
    const procBody = $("monitor-processes");
    if (procBody) {
      const procs = (sample && Array.isArray(sample.top_processes)
        ? sample.top_processes
        : []
      ).slice(0, 8);
      procBody.innerHTML = procs.length
        ? procs
            .map(
              (p) => `
            <tr>
              <td>${esc(p.name || "—")}</td>
              <td class="num">${esc(p.pid != null ? p.pid : "—")}</td>
              <td class="num">${esc(fmtBytes(p.rss_bytes || 0))}</td>
              <td class="cmd" title="${esc(p.cmd || "")}">${esc(p.cmd || "—")}</td>
            </tr>`
            )
            .join("")
        : `<tr><td colspan="4" class="muted">${esc(t("monitor_no_procs"))}</td></tr>`;
    }
  }

  function renderMonitorChart() {
    const svg = $("monitor-chart");
    if (!svg) return;
    const history = state.monitorHistory || [];
    const width = 520;
    const height = 120;
    const pad = 6;
    const lines = [];
    for (let i = 0; i <= 4; i += 1) {
      const y = pad + ((height - pad * 2) * i) / 4;
      lines.push(
        `<line class="grid-line" x1="${pad}" y1="${y.toFixed(1)}" x2="${
          width - pad
        }" y2="${y.toFixed(1)}" />`
      );
    }
    function polyline(getter) {
      const pts = [];
      history.forEach((sample, idx) => {
        const val = getter(sample);
        if (!Number.isFinite(val)) return;
        const x =
          history.length <= 1
            ? width / 2
            : pad + ((width - pad * 2) * idx) / (history.length - 1);
        const y = height - pad - ((height - pad * 2) * clampPct(val)) / 100;
        pts.push(`${x.toFixed(1)},${y.toFixed(1)}`);
      });
      return pts.join(" ");
    }
    const cpu = polyline((s) => Number(s.cpu_percent));
    const mem = polyline((s) =>
      s && s.mem_total_bytes ? (s.mem_used_bytes / s.mem_total_bytes) * 100 : NaN
    );
    const empty = !cpu && !mem;
    svg.innerHTML =
      lines.join("") +
      (empty
        ? `<text x="${width / 2}" y="${height / 2}" text-anchor="middle" fill="var(--on-surface-variant)" font-size="11">${esc(t("monitor_waiting_chart"))}</text>`
        : `${cpu ? `<polyline class="line-cpu" points="${cpu}" />` : ""}${
            mem ? `<polyline class="line-mem" points="${mem}" />` : ""
          }`);
  }

  function renderPorts() {
    const ov = state.overview || {};
    const count = $("ports-count");
    const list = tunnels();
    if (count) count.textContent = t("ports_count", { n: list.length });
    const warn = $("cli-warning");
    if (warn) {
      const ready = !ov.settings || ov.settings.cli_ready !== false;
      warn.classList.toggle("hidden", ready || !ov.has_key);
    }
    const container = $("tunnel-list");
    const empty = $("tunnel-empty");
    if (!container || !empty) return;
    if (!list.length) {
      container.innerHTML = "";
      empty.classList.remove("hidden");
      return;
    }
    empty.classList.add("hidden");
    container.innerHTML = list
      .map((tun) => {
        const url = tunnelUrl(tun);
        const ownerLabel =
          tun.owner === "panel"
            ? t("owner_panel")
            : String(tun.owner || "").startsWith("session:")
              ? t("owner_session")
              : tun.owner || t("owner_session");
        return `
          <div class="tunnel-item">
            <div class="tunnel-main">
              <div class="tunnel-title">
                <span>${esc(tun.label || t("port_default_label", { port: tun.remote_port }))}</span>
                <span class="badge badge-info">${esc((tun.protocol || "http").toUpperCase())}</span>
                <span class="owner-tag">${esc(ownerLabel)}</span>
                <span class="meta-chip">${esc(tun.machine_id || "")}</span>
              </div>
              <div class="tunnel-meta">
                <span>${esc(
                  t("tunnel_mapping", {
                    remote: tun.remote_port,
                    local: `${tun.local_host || "127.0.0.1"}:${tun.local_port}`,
                  })
                )}</span>
                <span class="url-code">${esc(url)}</span>
              </div>
            </div>
            <div class="section-actions">
              <button class="btn btn-sm btn-secondary" type="button" data-tunnel-action="copy" data-url="${esc(
                url
              )}">${esc(t("btn_copy"))}</button>
              ${
                url.startsWith("https://")
                  ? `<button class="btn btn-sm btn-ghost" type="button" data-tunnel-action="open" data-url="${esc(
                      url
                    )}">${esc(t("btn_open"))}</button>`
                  : ""
              }
              <button class="btn btn-sm btn-danger" type="button" data-tunnel-action="unforward" data-id="${esc(
                tun.forward_id
              )}" ${state.busy ? "disabled" : ""}>${esc(t("btn_close"))}</button>
            </div>
          </div>`;
      })
      .join("");
  }

  function renderSync() {
    const sync = syncData();
    const totals = sync.totals || {};
    const engine = $("sync-engine-badge");
    if (engine) engine.textContent = String(sync.engine || "core_fallback");
    const totalsEl = $("sync-totals");
    if (totalsEl) {
      const tiles = [
        {
          label: t("sync_down_label"),
          value: fmtBytes(totals.bytes_read || 0),
          sub: t("sync_files_count", { n: totals.files_read || 0 }),
        },
        {
          label: t("sync_up_label"),
          value: fmtBytes(totals.bytes_written || 0),
          sub: t("sync_files_count", { n: totals.files_written || 0 }),
        },
        {
          label: t("sync_del_label"),
          value: String(totals.files_deleted || 0),
          sub: t("sync_del_sub"),
        },
        {
          label: t("sync_err_label"),
          value: String(totals.errors || 0),
          sub: totals.last_activity
            ? t("sync_last_act", { rel: fmtRelative(totals.last_activity) })
            : t("sync_no_act"),
        },
      ];
      totalsEl.innerHTML = tiles
        .map(
          (tile) =>
            `<div class="sync-tile"><span>${esc(tile.label)}</span><strong>${esc(
              tile.value
            )}</strong><span>${esc(tile.sub)}</span></div>`
        )
        .join("");
    }
    const active = Array.isArray(sync.active) ? sync.active : [];
    const activeCount = $("sync-active-count");
    if (activeCount) activeCount.textContent = String(active.length);
    const activeEl = $("sync-active");
    const activeEmpty = $("sync-active-empty");
    if (activeEl && activeEmpty) {
      activeEmpty.classList.toggle("hidden", active.length > 0);
      activeEl.innerHTML = active
        .map((tr) => {
          const total = Number(tr.bytes_total) || 0;
          const done = Number(tr.bytes_done) || 0;
          const pct = total > 0 ? clampPct((done / total) * 100) : 0;
          const direction =
            tr.op === "read"
              ? t("dir_down")
              : tr.op === "write"
                ? t("dir_up")
                : tr.op === "delete"
                  ? t("dir_del")
                  : tr.op;
          const elapsed = tr.started_at ? Date.now() / 1000 - tr.started_at : 0;
          return `
            <div class="transfer-item">
              <div class="transfer-head">
                <span class="badge badge-info">${esc(direction)}</span>
                <span class="transfer-path" title="${esc(tr.path)}">${esc(tr.path)}</span>
                <span class="muted small">${esc(
                  tr.machine_id ? truncate(tr.machine_id, 14) : ""
                )}</span>
              </div>
              <div class="progress"><div class="progress-bar ${
                total > 0 ? "" : "indeterminate"
              }" style="width:${pct.toFixed(1)}%"></div></div>
              <div class="transfer-meta">
                <span>${esc(fmtBytes(done))}${
                  total > 0 ? ` / ${esc(fmtBytes(total))} (${esc(fmtPct(pct))})` : esc(t("size_unknown"))
                }</span>
                <span>${esc(t("elapsed_label", { dur: fmtDuration(elapsed) }))}</span>
                <span>${esc(t("session_label", { id: tr.session_id ? truncate(tr.session_id, 16) : "—" }))}</span>
              </div>
            </div>`;
        })
        .join("");
    }
    const recent = Array.isArray(sync.recent) ? sync.recent : [];
    const recentEl = $("sync-recent");
    const recentEmpty = $("sync-recent-empty");
    if (recentEl && recentEmpty) {
      const shown = recent.slice(0, 14);
      recentEmpty.classList.toggle("hidden", shown.length > 0);
      recentEl.innerHTML = shown
        .map((tr) => {
          const ok = tr.state === "done";
          const direction =
            tr.op === "read"
              ? t("dir_down")
              : tr.op === "write"
                ? t("dir_up")
                : tr.op === "delete"
                  ? t("dir_del")
                  : tr.op;
          const dur = tr.ended_at && tr.started_at ? tr.ended_at - tr.started_at : 0;
          return `
            <div class="transfer-item">
              <div class="transfer-head">
                <span class="badge ${ok ? "badge-success" : "badge-error"}">${esc(
                  ok ? t("status_done") : t("status_failed")
                )}</span>
                <span class="badge">${esc(direction)}</span>
                <span class="transfer-path" title="${esc(tr.path)}">${esc(tr.path)}</span>
                <span class="muted small">${esc(fmtRelative(tr.ended_at))}</span>
              </div>
              <div class="transfer-meta">
                <span>${esc(fmtBytes(tr.bytes_done || 0))}</span>
                <span>${esc(fmtDuration(dur))}</span>
                <span>${esc(tr.machine_id || "")}</span>
                ${tr.error ? `<span class="transfer-error">${esc(tr.error)}</span>` : ""}
              </div>
            </div>`;
        })
        .join("");
    }
  }

  function renderLogs() {
    const feed = $("log-feed");
    const empty = $("log-empty");
    if (!feed || !empty) return;
    const level = ($("log-level") && $("log-level").value) || "";
    const source = ($("log-source") && $("log-source").value) || "";
    const machine = ($("log-machine") && $("log-machine").value) || "";
    const search = (($("log-search") && $("log-search").value) || "").trim().toLowerCase();
    const filtered = state.logs.filter((item) => {
      if (level && item.level !== level) return false;
      if (source && item.source !== source) return false;
      if (machine && item.machine_id !== machine) return false;
      if (search && !String(item.message || "").toLowerCase().includes(search)) {
        return false;
      }
      return true;
    });
    const shown = filtered.slice(-400);
    empty.classList.toggle("hidden", shown.length > 0);
    feed.innerHTML = shown
      .map((item) => {
        const meta = [item.source || "plugin"];
        if (item.machine_id) meta.push(item.machine_id);
        return `
          <div class="log-row level-${esc(item.level || "info")}">
            <span class="log-time">${esc(fmtTime(item.ts))}</span>
            <span class="log-level">${esc(item.level || "info")}</span>
            <span class="log-meta" title="${esc(meta.join(" · "))}">${esc(
              truncate(meta.join(" · "), 22)
            )}</span>
            <span class="log-msg">${esc(item.message)}</span>
          </div>`;
      })
      .join("");
    const auto = $("log-autoscroll");
    if (auto && auto.checked && !state.logPaused) {
      feed.scrollTop = feed.scrollHeight;
    }
    const pauseBtn = $("btn-log-pause");
    if (pauseBtn) {
      pauseBtn.textContent = state.logPaused ? t("btn_continue") : t("btn_pause");
      pauseBtn.classList.toggle("btn-primary", state.logPaused);
    }
  }

  function renderTail() {
    const tail = state.tail;
    const btn = $("btn-tail-toggle");
    const status = $("tail-status");
    const content = $("tail-content");
    if (btn) {
      btn.textContent = tail.active ? t("btn_tail_stop") : t("btn_tail_start");
      btn.disabled = tail.loading && !tail.active;
      btn.classList.toggle("btn-danger", tail.active);
    }
    if (status) {
      status.textContent = tail.status || t("tail_idle");
      status.style.color = tail.error ? "var(--error)" : "";
    }
    if (content) {
      content.classList.toggle("hidden", !tail.content);
      content.textContent = tail.content || "";
      if (tail.active && !tail.error) content.scrollTop = content.scrollHeight;
    }
  }


  Object.assign(A, {
    renderAll,
    renderTopbar,
    renderBanner,
    renderStats,
    statIcon,
    renderMachines,
    renderSelects,
    renderMonitor,
    renderMonitorChart,
    renderPorts,
    renderSync,
    renderLogs,
    renderTail,
  });
})();
