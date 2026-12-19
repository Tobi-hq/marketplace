/* Shared state, formatting helpers, RPC wrapper, and selectors for InstaBox UI. */
(function () {
  "use strict";

  const bridge = window.InstaBridge;
  const i18n = window.InstaI18n;
  const t = (key, vars) => (i18n && i18n.t ? i18n.t(key, vars) : key);
  const POLL = { overview: 4000, logs: 2000, sample: 5000, tail: 3000 };

  const state = {
    overview: null,
    options: null,
    optionsLoading: false,
    optionsError: "",
    optionsPromise: null,
    connectionError: "",
    refreshEnabled: true,
    busy: "",
    overviewLoading: false,
    overviewDirty: false,
    lastOverviewAt: 0,
    logs: [],
    logLastSeq: 0,
    logPaused: false,
    logsLoading: false,
    lastLogsAt: 0,
    focusMachine: "",
    monitorMachine: "",
    monitorAuto: true,
    monitorSample: null,
    monitorHistory: [],
    monitorError: "",
    sampleLoading: false,
    lastSampleAt: 0,
    tail: {
      active: false,
      machineId: "",
      path: "",
      content: "",
      size: 0,
      mtime: null,
      truncated: false,
      error: "",
      status: "",
      loading: false,
      lastAt: 0,
    },
    topo: {
      x: 0,
      y: 0,
      scale: 1,
      dragging: false,
      selected: "",
      signature: "",
      height: 520,
    },
    modal: null,
    modalClose: null,
  };

  const $ = (id) => document.getElementById(id);
  const SVG_NS = "http://www.w3.org/2000/svg";

  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function truncate(value, max) {
    const text = String(value == null ? "" : value);
    return text.length > max ? text.slice(0, Math.max(1, max - 1)) + "…" : text;
  }

  function pad2(n) {
    return String(n).padStart(2, "0");
  }

  function fmtTime(ts) {
    if (!ts) return "--:--:--";
    const d = new Date(Number(ts) * 1000);
    if (Number.isNaN(d.getTime())) return "--:--:--";
    return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
  }

  function fmtDateTime(ts) {
    if (!ts) return "—";
    const d = new Date(typeof ts === "number" ? ts * 1000 : ts);
    if (Number.isNaN(d.getTime())) return String(ts);
    return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(
      d.getHours()
    )}:${pad2(d.getMinutes())}`;
  }

  function fmtRelative(ts) {
    if (!ts) return "—";
    const sec = Math.max(0, Math.round(Date.now() / 1000 - Number(ts)));
    if (sec < 5) return t("rel_just_now");
    if (sec < 60) return t("rel_sec_ago", { n: sec });
    if (sec < 3600) return t("rel_min_ago", { n: Math.floor(sec / 60) });
    return t("rel_hr_ago", { n: Math.floor(sec / 3600) });
  }

  function fmtBytes(value) {
    const n = Number(value);
    if (!Number.isFinite(n) || n <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    const idx = Math.min(units.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
    const amount = n / Math.pow(1024, idx);
    return `${idx === 0 ? Math.round(amount) : amount.toFixed(amount >= 100 ? 0 : amount >= 10 ? 1 : 2)} ${units[idx]}`;
  }

  function fmtPct(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return "—";
    return `${Math.max(0, Math.min(100, n)).toFixed(0)}%`;
  }

  function clampPct(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return 0;
    return Math.max(0, Math.min(100, n));
  }

  function fmtUptime(seconds) {
    const s = Number(seconds);
    if (!Number.isFinite(s) || s <= 0) return "—";
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d > 0) return t("uptime_d_h", { d, h });
    if (h > 0) return t("uptime_h_m", { h, m });
    return t("uptime_m", { m });
  }

  function fmtDuration(seconds) {
    const s = Number(seconds);
    if (!Number.isFinite(s) || s < 0) return "—";
    if (s < 0.1) return `${Math.round(s * 1000)} ms`;
    if (s < 60) return `${s.toFixed(s < 10 ? 1 : 0)} s`;
    return t("dur_m_s", { m: Math.floor(s / 60), s: Math.round(s % 60) });
  }

  function fmtMem(memMiB) {
    const n = Number(memMiB);
    if (!Number.isFinite(n) || n <= 0) return "—";
    return n % 1024 === 0 ? `${n / 1024} GiB` : `${n} MiB`;
  }

  function stateTone(value) {
    const s = String(value || "").toLowerCase();
    if (s === "running" || s === "ready") return "running";
    if (s === "suspended" || s === "starting") return "suspended";
    if (s === "failed" || s === "error") return "failed";
    return "stopped";
  }

  function stateLabel(value) {
    const key = String(value || "").toLowerCase();
    const known = {
      running: "state_running",
      suspended: "state_suspended",
      stopped: "state_stopped",
      failed: "state_failed",
      error: "state_error",
      starting: "state_starting",
      deleting: "state_deleting",
      deleted: "state_deleted",
      ready: "state_ready",
    };
    if (known[key]) return t(known[key]);
    return String(value || t("state_unknown"));
  }

  function cleanError(message) {
    return String(message || "")
      .replace(/^(ValueError|RuntimeError|OSError|PermissionError|TypeError|KeyError):\s*/, "")
      .trim();
  }

  async function rpc(method, params, options) {
    try {
      const res = await bridge.callRpc(method, params || {}, options || {});
      if (res && res.ok === false) {
        throw new Error(res.error || t("op_failed"));
      }
      return res;
    } catch (err) {
      throw new Error(cleanError((err && err.message) || String(err)));
    }
  }

  function toast(message, tone) {
    const root = $("toast-root");
    if (!root) return;
    const div = document.createElement("div");
    div.className = `toast ${tone || ""}`.trim();
    const text = document.createElement("span");
    text.textContent = String(message || "");
    div.appendChild(text);
    root.appendChild(div);
    window.setTimeout(() => {
      if (div.parentNode) div.parentNode.removeChild(div);
    }, 4200);
  }

  async function copyText(text) {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch (err) {
      /* fall back below */
    }
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(ta);
      return ok;
    } catch (err) {
      return false;
    }
  }


  // ---------------------------------------------------------------------------
  // Derived data helpers
  // ---------------------------------------------------------------------------

  function machines() {
    const ov = state.overview;
    return ov && Array.isArray(ov.machines) ? ov.machines : [];
  }

  function findMachine(id) {
    return machines().find((m) => m.id === id) || null;
  }

  function tunnels() {
    const ov = state.overview;
    return ov && Array.isArray(ov.tunnels) ? ov.tunnels : [];
  }

  function sessions() {
    const ov = state.overview;
    return ov && Array.isArray(ov.sessions) ? ov.sessions : [];
  }

  function syncData() {
    return (state.overview && state.overview.sync) || {
      active: [],
      recent: [],
      stats: {},
      totals: {},
      engine: "tobi-core-fallback",
    };
  }

  function tunnelUrl(t) {
    if (t.local_url) return t.local_url;
    return `${t.protocol || "tcp"}://${t.local_host || "127.0.0.1"}:${t.local_port}`;
  }

  function diskGiB(m) {
    if (!m) return null;
    const spec = m.spec || {};
    const gib =
      spec.persistentDiskGiB != null
        ? spec.persistentDiskGiB
        : m.persistentDiskGiB != null
          ? m.persistentDiskGiB
          : null;
    if (Number.isFinite(Number(gib)) && Number(gib) > 0) return Math.round(Number(gib));
    const mib = spec.diskMiB != null ? spec.diskMiB : m.diskMiB;
    if (Number.isFinite(Number(mib)) && Number(mib) > 0) return Math.round(Number(mib) / 1024);
    return null;
  }

  function specText(m) {
    const spec = (m && m.spec) || {};
    const cpu = spec.vcpus != null ? spec.vcpus : m.vcpus;
    const mem = spec.memMiB != null ? spec.memMiB : m.memMiB;
    const disk = diskGiB(m);
    const base = `${cpu != null ? cpu : "?"} vCPU · ${fmtMem(mem)}`;
    return disk != null ? `${base} · ${disk} GiB` : base;
  }

  function ensureSelections() {
    const ov = state.overview || {};
    const list = machines();
    const ids = list.map((m) => m.id);
    if (state.focusMachine && !ids.includes(state.focusMachine)) {
      state.focusMachine = "";
    }
    if (!state.focusMachine) {
      const selected = ov.selected && ids.includes(ov.selected) ? ov.selected : "";
      const running = list.find((m) => m.state === "running");
      state.focusMachine = selected || (running ? running.id : ids[0] || "");
    }
    if (!state.monitorMachine || !ids.includes(state.monitorMachine)) {
      const selected = ov.selected && ids.includes(ov.selected) ? ov.selected : "";
      const running = list.find((m) => m.state === "running");
      const next = selected || (running ? running.id : ids[0] || "");
      if (next !== state.monitorMachine) {
        state.monitorMachine = next;
        state.monitorSample =
          (ov.samples && next && ov.samples[next]) || null;
        state.monitorHistory = state.monitorSample ? [state.monitorSample] : [];
        state.monitorError = "";
      }
    } else if (!state.monitorSample) {
      const latest = ov.samples && ov.samples[state.monitorMachine];
      if (latest) {
        state.monitorSample = latest;
        if (!state.monitorHistory.length) state.monitorHistory = [latest];
      }
    }
    const monitor = list.find((m) => m.id === state.monitorMachine);
    if (monitor && monitor.state !== "running") {
      state.monitorSample = null;
      state.monitorHistory = [];
      state.monitorError = "";
    }
    if (!state.tail.machineId || !ids.includes(state.tail.machineId)) {
      state.tail.machineId =
        state.monitorMachine || state.focusMachine || ids[0] || "";
    }
    if (state.topo.selected) {
      const data = buildTopologyData();
      if (!data.nodes.some((n) => n.id === state.topo.selected)) {
        state.topo.selected = "";
      }
    }
  }

  function setSelectOptions(select, options, value) {
    if (!select) return;
    const sig = JSON.stringify(options);
    if (select.dataset.sig !== sig) {
      select.dataset.sig = sig;
      select.innerHTML = options
        .map(
          (o) =>
            `<option value="${esc(o.value)}">${esc(o.label)}</option>`
        )
        .join("");
    }
    const desired = value == null ? "" : String(value);
    const exists = Array.prototype.some.call(select.options, (o) => o.value === desired);
    select.value = exists ? desired : select.options.length ? select.options[0].value : "";
  }


  window.InstaApp = {
    bridge,
    i18n,
    t,
    POLL,
    state,
    $,
    SVG_NS,
    esc,
    truncate,
    pad2,
    fmtTime,
    fmtDateTime,
    fmtRelative,
    fmtBytes,
    fmtPct,
    clampPct,
    fmtUptime,
    fmtDuration,
    fmtMem,
    stateTone,
    stateLabel,
    cleanError,
    rpc,
    toast,
    copyText,
    machines,
    findMachine,
    tunnels,
    sessions,
    syncData,
    tunnelUrl,
    diskGiB,
    specText,
    ensureSelections,
    setSelectOptions,
  };
})();
