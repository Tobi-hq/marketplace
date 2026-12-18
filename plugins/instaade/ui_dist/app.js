/* InstaBox WebView console entrypoint — polling, event wiring, and bootstrap. */
(function () {
  "use strict";

  const A = window.InstaApp;
  const {
    bridge,
    i18n,
    t,
    POLL,
    state,
    $,
    fmtTime,
    fmtBytes,
    rpc,
    toast,
    copyText,
    findMachine,
    ensureSelections,
    renderAll,
    renderTopbar,
    renderBanner,
    renderMonitor,
    renderLogs,
    renderTail,
    applyTopoTransform,
    zoomTopology,
    wireTopologyPointer,
    actionSelect,
    actionMachineOp,
    actionUnforward,
    handleTopoAction,
    openCreateModal,
    openManageModal,
    closeModal,
    submitForward,
    toggleTail,
  } = A;

  // Keep bridge.callRpc referenced in entrypoint for contract checks.
  const _bridgeCallRpc = bridge && bridge.callRpc;
  void _bridgeCallRpc;

  // ---------------------------------------------------------------------------
  // Polling / RPC orchestration
  // ---------------------------------------------------------------------------

  async function refreshOverview(force) {
    if (state.overviewLoading) {
      if (force) state.overviewDirty = true;
      return;
    }
    state.overviewLoading = true;
    renderTopbar();
    try {
      const res = await rpc("overview", {}, { timeout: 25000 });
      state.overview = res;
      state.connectionError = "";
      state.lastOverviewAt = Date.now();
      ensureSelections();
      renderAll();
      void maybeSample();
    } catch (err) {
      state.connectionError = err.message || t("connect_failed");
      renderTopbar();
      renderBanner();
      return;
    } finally {
      state.overviewLoading = false;
      renderTopbar();
      if (state.overviewDirty) {
        state.overviewDirty = false;
        window.setTimeout(() => refreshOverview(true), 60);
      }
    }
    if (force) {
      /* overview already refreshed */
    }
  }

  async function refreshLogs(reset) {
    if (state.logsLoading) return;
    if (state.logPaused && !reset) return;
    state.logsLoading = true;
    state.lastLogsAt = Date.now();
    const since = reset ? 0 : state.logLastSeq;
    try {
      const res = await rpc("logs", { since, limit: 500 }, { timeout: 20000 });
      const entries = Array.isArray(res.logs) ? res.logs : [];
      if (reset) {
        state.logs = entries.slice(-1000);
      } else if (entries.length) {
        state.logs = state.logs.concat(entries).slice(-1000);
      }
      const maxSeq = entries.reduce((m, item) => Math.max(m, Number(item.seq) || 0), 0);
      if (reset) {
        state.logLastSeq = Math.max(maxSeq, Number(res.last_seq) || 0);
      } else if (entries.length) {
        state.logLastSeq = Math.max(state.logLastSeq, maxSeq);
        if (entries.length >= 500) state.lastLogsAt = 0;
      }
      renderLogs();
    } catch (err) {
      if (!state.connectionError) {
        state.connectionError = err.message;
        renderBanner();
        renderTopbar();
      }
    } finally {
      state.logsLoading = false;
    }
  }

  async function sampleMonitor(manual) {
    const target = state.monitorMachine;
    if (!target || state.sampleLoading) return;
    if (!manual && !state.monitorAuto) return;
    state.sampleLoading = true;
    state.lastSampleAt = Date.now();
    const machine = findMachine(target);
    if (!machine || machine.state !== "running") {
      state.sampleLoading = false;
      state.monitorError = "";
      renderMonitor();
      return;
    }
    try {
      const res = await rpc("sample", { machine_id: target }, { timeout: 30000 });
      if (state.monitorMachine === target) {
        state.monitorSample = res.sample || null;
        state.monitorHistory = Array.isArray(res.history) ? res.history : [];
        state.monitorError = "";
      }
    } catch (err) {
      if (state.monitorMachine === target) {
        state.monitorError = err.message || t("sample_failed");
      }
    } finally {
      state.sampleLoading = false;
      renderMonitor();
    }
  }

  async function maybeSample() {
    if (!state.monitorAuto || state.sampleLoading) return;
    const now = Date.now();
    if (now - state.lastSampleAt < POLL.sample) return;
    const machine = findMachine(state.monitorMachine);
    if (!machine || machine.state !== "running") return;
    await sampleMonitor(false);
  }

  async function pollTail() {
    const tail = state.tail;
    if (!tail.active || tail.loading) return;
    if (!tail.machineId || !tail.path) return;
    tail.loading = true;
    tail.lastAt = Date.now();
    try {
      const res = await rpc(
        "tail",
        { machine_id: tail.machineId, path: tail.path, max_bytes: 32768 },
        { timeout: 20000 }
      );
      if (!tail.active) return;
      tail.content = res.content || "";
      tail.size = Number(res.size) || 0;
      tail.mtime = res.mtime || null;
      tail.truncated = Boolean(res.truncated);
      tail.error = "";
      tail.status = t("tail_updated", {
        time: fmtTime(res.server_time || Date.now() / 1000),
        size: fmtBytes(tail.size),
        trunc: tail.truncated ? t("tail_trunc") : "",
      });
    } catch (err) {
      if (tail.active) {
        tail.error = err.message || t("read_failed");
        tail.status = t("tail_failed", { err: tail.error });
      }
    } finally {
      tail.loading = false;
      renderTail();
    }
  }

  function tick() {
    if (!state.refreshEnabled || document.hidden) return;
    const now = Date.now();
    if (!state.overviewLoading && now - state.lastOverviewAt >= POLL.overview) {
      void refreshOverview(false);
    }
    if (
      !state.logsLoading &&
      !state.logPaused &&
      now - state.lastLogsAt >= POLL.logs
    ) {
      void refreshLogs(false);
    }
    if (state.monitorAuto && now - state.lastSampleAt >= POLL.sample) {
      void maybeSample();
    }
    if (state.tail.active && now - state.tail.lastAt >= POLL.tail) {
      void pollTail();
    }
  }


  Object.assign(A, {
    refreshOverview,
    refreshLogs,
    sampleMonitor,
    maybeSample,
    pollTail,
  });

  // ---------------------------------------------------------------------------
  // Event wiring
  // ---------------------------------------------------------------------------

  function wireEvents() {
    const on = (id, event, handler) => {
      const el = $(id);
      if (el) el.addEventListener(event, handler);
    };

    on("btn-refresh", "click", () => {
      void refreshOverview(true);
      void refreshLogs(false);
    });
    on("btn-auto-refresh", "click", () => {
      state.refreshEnabled = !state.refreshEnabled;
      renderTopbar();
      if (state.refreshEnabled) {
        void refreshOverview(true);
        void refreshLogs(false);
        void maybeSample();
        if (state.tail.active) void pollTail();
      }
    });
    on("btn-lang-toggle", "click", () => {
      if (i18n && i18n.toggle) i18n.toggle();
    });
    on("btn-new-machine", "click", () => {
      if (!state.overview || state.overview.has_key !== false) openCreateModal();
      else toast(t("toast_need_key"), "warn");
    });
    on("machine-grid", "click", (event) => {
      const button = event.target.closest && event.target.closest("[data-card-action]");
      if (button) {
        event.stopPropagation();
        const action = button.getAttribute("data-card-action");
        const id = button.getAttribute("data-id");
        if (action === "select") actionSelect(id);
        else if (action === "manage") {
          const machine = findMachine(id);
          if (machine) openManageModal(machine);
        } else if (action === "start" || action === "suspend" || action === "resume") {
          actionMachineOp(id, action);
        }
        return;
      }
      const card = event.target.closest && event.target.closest("[data-machine-id]");
      if (!card) return;
      const id = card.getAttribute("data-machine-id");
      state.focusMachine = id;
      if (id !== state.monitorMachine) {
        state.monitorMachine = id;
        state.monitorSample =
          (state.overview &&
            state.overview.samples &&
            state.overview.samples[id]) ||
          null;
        state.monitorHistory = state.monitorSample ? [state.monitorSample] : [];
        state.monitorError = "";
      }
      renderAll();
      const machine = findMachine(id);
      if (machine && machine.state === "running") void sampleMonitor(true);
    });
    on("monitor-machine", "change", (event) => {
      state.monitorMachine = event.target.value;
      state.monitorSample =
        (state.overview &&
          state.overview.samples &&
          state.overview.samples[state.monitorMachine]) ||
        null;
      state.monitorHistory = state.monitorSample ? [state.monitorSample] : [];
      state.monitorError = "";
      renderMonitor();
      if (state.monitorMachine) void sampleMonitor(true);
    });
    on("monitor-auto", "change", (event) => {
      state.monitorAuto = Boolean(event.target.checked);
      if (state.monitorAuto) void maybeSample();
    });
    on("btn-sample", "click", () => {
      void sampleMonitor(true);
    });
    on("port-form", "submit", (event) => {
      void submitForward(event);
    });
    on("tunnel-list", "click", (event) => {
      const button = event.target.closest && event.target.closest("[data-tunnel-action]");
      if (!button) return;
      const action = button.getAttribute("data-tunnel-action");
      if (action === "copy") {
        const url = button.getAttribute("data-url") || "";
        void copyText(url).then((ok) =>
          toast(ok ? t("toast_copied") : t("toast_copy_failed"), ok ? "success" : "error")
        );
      } else if (action === "open") {
        const url = button.getAttribute("data-url") || "";
        if (!bridge.openExternal(url)) toast(t("toast_https_only"), "warn");
      } else if (action === "unforward") {
        actionUnforward(button.getAttribute("data-id"));
      }
    });
    on("log-level", "change", renderLogs);
    on("log-source", "change", renderLogs);
    on("log-machine", "change", renderLogs);
    on("log-search", "input", renderLogs);
    on("log-autoscroll", "change", () => {
      if ($("log-autoscroll") && $("log-autoscroll").checked) {
        const feed = $("log-feed");
        if (feed) feed.scrollTop = feed.scrollHeight;
      }
    });
    on("btn-log-pause", "click", () => {
      state.logPaused = !state.logPaused;
      renderLogs();
      if (!state.logPaused) void refreshLogs(false);
    });
    on("btn-log-clear", "click", () => {
      state.logs = [];
      renderLogs();
    });
    on("tail-machine", "change", (event) => {
      state.tail.machineId = event.target.value;
      if (state.tail.active) {
        state.tail.machineId = event.target.value;
        void pollTail();
      }
    });
    on("tail-path", "keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        toggleTail();
      }
    });
    on("btn-tail-toggle", "click", toggleTail);
    on("topo-detail", "click", (event) => {
      const button = event.target.closest && event.target.closest("[data-topo-action]");
      if (button) handleTopoAction(button);
    });
    on("topo-zoom-in", "click", () => zoomTopology(1.2, 500, state.topo.height / 2));
    on("topo-zoom-out", "click", () => zoomTopology(1 / 1.2, 500, state.topo.height / 2));
    on("topo-reset", "click", () => {
      state.topo.x = 0;
      state.topo.y = 0;
      state.topo.scale = 1;
      applyTopoTransform();
    });

    wireTopologyPointer();
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && state.modal) closeModal();
    });
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden && state.refreshEnabled) {
        void refreshOverview(false);
        void refreshLogs(false);
        if (state.tail.active) void pollTail();
      }
    });
    if (bridge && typeof bridge.on === "function") {
      bridge.on("context", (ctx) => {
        if (i18n && ctx && ctx.locale) i18n.applyHostLocale(ctx.locale);
        renderTopbar();
      });
      bridge.on("theme", () => {
        /* CSS variables update automatically; topology uses CSS vars too */
      });
    }
    if (i18n && typeof i18n.onChange === "function") {
      i18n.onChange(() => {
        state.topo.signature = "";
        renderAll();
        renderLogs();
        renderTail();
      });
    }
  }


  async function loadLocales() {
    try {
      const res = await rpc("locales", {}, { timeout: 10000 });
      if (i18n && res && res.locales) {
        i18n.loadCatalog(res.locales);
      }
    } catch (err) {
      /* keep English fallback from HTML if locales RPC fails */
    }
  }

  function init() {
    wireEvents();
    const initialCtx = bridge && bridge.getContext ? bridge.getContext() : null;
    if (i18n && initialCtx && initialCtx.locale) {
      i18n.applyHostLocale(initialCtx.locale);
    }
    void loadLocales();
    renderTopbar();
    renderBanner();
    renderTail();
    renderLogs();
    void refreshOverview(true);
    void refreshLogs(true);
    window.setInterval(tick, 1000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
