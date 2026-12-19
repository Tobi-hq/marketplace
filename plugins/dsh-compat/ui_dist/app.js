/* Tobi UI Bridge v1 client + interactive console for tobi-official/dsh-compat */
(function () {
  "use strict";

  var RPC_PREFIX = "ext.tobi-official.dsh-compat.";
  var nextId = 1;
  var pending = {};
  var state = {
    status: null,
    plugins: [],
    pendingPath: "",
    activeTool: null,
  };

  function postToHost(payload) {
    if (window.parent && window.parent !== window) {
      window.parent.postMessage(payload, "*");
    }
  }

  function applyTheme(msg) {
    var tokens = msg && msg.tokens;
    if (tokens && typeof tokens === "object") {
      Object.keys(tokens).forEach(function (k) {
        if (k.indexOf("--") === 0) {
          document.documentElement.style.setProperty(k, String(tokens[k]));
        }
      });
    }
    if (msg && msg.theme) {
      document.documentElement.setAttribute("data-theme", String(msg.theme));
    }
  }

  function notify(message, level) {
    postToHost({
      type: "tobi:notify",
      level: level || "info",
      message: String(message || "").slice(0, 400),
    });
  }

  function callRpc(method, params, timeoutMs) {
    return new Promise(function (resolve, reject) {
      var id = "dsh_" + String(nextId++) + "_" + Math.random().toString(36).slice(2, 7);
      var timer = window.setTimeout(function () {
        if (!pending[id]) return;
        delete pending[id];
        reject(new Error("RPC 请求超时：" + method));
      }, timeoutMs || 60000);
      pending[id] = { resolve: resolve, reject: reject, timer: timer };
      postToHost({
        type: "tobi:rpc",
        id: id,
        method: RPC_PREFIX + method,
        params: params || {},
      });
    });
  }

  window.addEventListener("message", function (event) {
    var data = event.data;
    if (!data || typeof data !== "object") return;
    if (data.type === "tobi:theme") {
      applyTheme(data);
      return;
    }
    if (data.type === "tobi:rpc:response") {
      var req = pending[data.id];
      if (!req) return;
      delete pending[data.id];
      window.clearTimeout(req.timer);
      if (data.error) {
        rejectReq(req, (data.error && data.error.message) || "RPC 调用失败");
      } else {
        req.resolve(data.result);
      }
    }
  });

  function rejectReq(req, msg) {
    req.reject(new Error(String(msg)));
  }

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  var $envBanner = document.getElementById("env-banner");
  var $pluginList = document.getElementById("plugin-list");
  var $loadedCount = document.getElementById("loaded-count");
  var $runnerSection = document.getElementById("tool-runner-section");
  var $runnerToolName = document.getElementById("runner-tool-name");
  var $runnerPluginId = document.getElementById("runner-plugin-id");
  var $runnerArgs = document.getElementById("runner-args");
  var $runnerOutput = document.getElementById("runner-output");

  var $modal = document.getElementById("modal-backdrop");
  var $inputSpec = document.getElementById("input-spec");
  var $selectRegistry = document.getElementById("select-registry");
  var $modalAudit = document.getElementById("modal-audit");
  var $modalError = document.getElementById("modal-error");
  var $btnModalInstall = document.getElementById("btn-modal-install");
  var $btnModalAudit = document.getElementById("btn-modal-audit");
  var $btnModalTheme = document.getElementById("btn-modal-theme");
  var $btnModalTrustLoad = document.getElementById("btn-modal-trust-load");

  function renderEnv() {
    var st = state.status;
    if (!st) {
      $envBanner.innerHTML = '<div class="env-items"><span class="muted">正在检测 Node.js 环境…</span></div>';
      return;
    }
    var hasNode = Boolean(st.node_binary);
    var dotClass = hasNode ? "ok" : "warn";
    var nodeLabel = hasNode
      ? "Node.js 就绪 <span class='mono muted'>" + esc(st.node_binary) + "</span>"
      : "未检测到 Node.js — 请在插件「配置」页指定 node_executable";
    var workerPill = st.worker_running
      ? '<span class="pill pill-safe">隔离 Worker 运行中</span>'
      : '<span class="pill pill-abi">Worker 待机</span>';
    $envBanner.innerHTML =
      '<div class="env-items">' +
      '<span><span class="env-dot ' + dotClass + '"></span>' + nodeLabel + "</span>" +
      workerPill +
      '<span class="pill pill-safe">宿主机密钥已清洗</span>' +
      '<span class="pill pill-abi">--ignore-scripts</span>' +
      "</div>";
  }

  function renderPlugins() {
    var list = state.plugins || [];
    $loadedCount.textContent = list.length + " 个插件";
    if (!list.length) {
      $pluginList.innerHTML =
        '<div class="empty-card">' +
        '<div class="empty-icon">🧩</div>' +
        "<h3>还没有加载 dsh 插件</h3>" +
        "<p>点击右上角「添加插件」，输入 npm 包名（如 dsh-browser-cdp、dsh-email-reader）或本地目录即可安全导入。</p>" +
        '<button id="btn-empty-add" class="btn btn-primary" type="button">＋ 添加第一个 dsh 插件</button>' +
        "</div>";
      var emptyBtn = document.getElementById("btn-empty-add");
      if (emptyBtn) emptyBtn.addEventListener("click", openModal);
      return;
    }

    $pluginList.innerHTML = list
      .map(function (p) {
        var pid = String(p.plugin_id || "unknown");
        var tools = Array.isArray(p.tools) ? p.tools : [];
        var sha = String(p.sha256 || "").slice(0, 12) || "—";
        var initial = pid.replace(/^@[^/]+\//, "").slice(0, 2).toUpperCase();
        var toolsHtml = tools.length
          ? '<div class="plugin-tools-wrap">' +
            tools
              .map(function (t) {
                return (
                  '<button class="tool-chip" data-plugin="' +
                  esc(pid) +
                  '" data-tool="' +
                  esc(t.name) +
                  '" title="' +
                  esc(t.description || t.name) +
                  '" type="button">' +
                  esc(t.name) +
                  "</button>"
                );
              })
              .join("") +
            "</div>"
          : "";
        return (
          '<div class="plugin-row">' +
          '<div class="plugin-row-top">' +
          '<div class="plugin-identity">' +
          '<div class="plugin-icon">' + esc(initial) + "</div>" +
          "<div>" +
          '<div class="plugin-name">' +
          esc(p.name || pid) +
          ' <span class="pill pill-abi">' + tools.length + " 工具</span>" +
          ' <span class="pill pill-safe mono">sha:' + esc(sha) + "</span>" +
          "</div>" +
          '<div class="plugin-meta mono">' + esc(p.entry_path || "") + "</div>" +
          "</div>" +
          "</div>" +
          '<button class="btn btn-danger-ghost" data-unload="' + esc(pid) + '" type="button">卸载</button>' +
          "</div>" +
          toolsHtml +
          "</div>"
        );
      })
      .join("");

    $pluginList.querySelectorAll("[data-unload]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var pid = btn.getAttribute("data-unload");
        unloadPlugin(pid);
      });
    });

    $pluginList.querySelectorAll(".tool-chip").forEach(function (chip) {
      chip.addEventListener("click", function () {
        openToolRunner(chip.getAttribute("data-plugin"), chip.getAttribute("data-tool"));
      });
    });
  }

  function openToolRunner(pluginId, toolName) {
    state.activeTool = { pluginId: pluginId, toolName: toolName };
    $runnerToolName.textContent = toolName;
    $runnerPluginId.textContent = pluginId;
    $runnerArgs.value = "{}";
    $runnerOutput.classList.add("hidden");
    $runnerOutput.textContent = "";
    $runnerSection.classList.remove("hidden");
  }

  async function refreshAll() {
    try {
      var results = await Promise.all([callRpc("status", {}), callRpc("list", {})]);
      state.status = results[0];
      state.plugins = (results[1] && results[1].plugins) || [];
      renderEnv();
      renderPlugins();
    } catch (err) {
      $envBanner.innerHTML = '<div class="error-box">' + esc(err.message) + "</div>";
    }
  }

  async function unloadPlugin(pid) {
    try {
      await callRpc("unload", { plugin_id: pid });
      notify("已卸载 " + pid, "info");
      await refreshAll();
    } catch (err) {
      notify(err.message, "error");
    }
  }

  function openModal() {
    $modalError.classList.add("hidden");
    $modalAudit.classList.add("hidden");
    $btnModalTrustLoad.classList.add("hidden");
    state.pendingPath = "";
    $modal.classList.remove("hidden");
    $inputSpec.focus();
  }

  function closeModal() {
    $modal.classList.add("hidden");
  }

  function setModalBusy(busy, label) {
    $btnModalInstall.disabled = busy;
    $btnModalAudit.disabled = busy;
    $btnModalTheme.disabled = busy;
    $btnModalTrustLoad.disabled = busy;
    $btnModalInstall.textContent = busy && label ? label : "安装并审计";
  }

  function showModalError(msg) {
    $modalError.textContent = msg;
    $modalError.classList.remove("hidden");
  }

  function showAuditResult(path, report) {
    state.pendingPath = path;
    var findings = (report && report.findings) || [];
    var html =
      "<div><strong>静态安全审计完成</strong></div>" +
      '<div class="mono small muted" style="margin-top:4px">SHA-256: ' +
      esc(report.sha256 || "") +
      "</div>" +
      '<div class="small" style="margin-top:4px">入口数：' +
      esc(report.entries_count) +
      " · 风险提示：" +
      findings.length +
      " 条</div>";
    if (findings.length) {
      html +=
        "<ul>" +
        findings
          .slice(0, 8)
          .map(function (f) {
            return "<li>" + esc(f) + "</li>";
          })
          .join("") +
        "</ul>";
    }
    $modalAudit.innerHTML = html;
    $modalAudit.classList.remove("hidden");
    $btnModalTrustLoad.classList.remove("hidden");
  }

  document.getElementById("btn-refresh").addEventListener("click", refreshAll);
  document.getElementById("btn-open-add").addEventListener("click", openModal);
  document.getElementById("btn-close-modal").addEventListener("click", closeModal);
  document.getElementById("btn-close-runner").addEventListener("click", function () {
    $runnerSection.classList.add("hidden");
  });

  $modal.addEventListener("click", function (e) {
    if (e.target === $modal) closeModal();
  });

  document.querySelectorAll(".chip[data-example]").forEach(function (chip) {
    chip.addEventListener("click", function () {
      $inputSpec.value = chip.getAttribute("data-example") || "";
      $inputSpec.focus();
    });
  });

  $btnModalInstall.addEventListener("click", async function () {
    var spec = $inputSpec.value.trim();
    if (!spec) return showModalError("请先输入 npm 包名或本地 .tgz 路径");
    $modalError.classList.add("hidden");
    setModalBusy(true, "安装中 (--ignore-scripts)…");
    try {
      var res = await callRpc(
        "install",
        { package_spec: spec, registry: $selectRegistry.value },
        120000
      );
      showAuditResult(res.package_path, res.audit);
      notify("已安全安装 " + spec + "，请确认审计结果后点击加载", "success");
    } catch (err) {
      showModalError(err.message);
    } finally {
      setModalBusy(false);
    }
  });

  $btnModalAudit.addEventListener("click", async function () {
    var spec = $inputSpec.value.trim();
    if (!spec) return showModalError("请先输入本地 dsh 插件目录或文件路径");
    $modalError.classList.add("hidden");
    setModalBusy(true);
    try {
      var res = await callRpc("audit", { path: spec });
      showAuditResult(spec, res.report);
    } catch (err) {
      showModalError(err.message);
    } finally {
      setModalBusy(false);
    }
  });

  $btnModalTrustLoad.addEventListener("click", async function () {
    var target = state.pendingPath || $inputSpec.value.trim();
    if (!target) return;
    $modalError.classList.add("hidden");
    setModalBusy(true);
    try {
      await callRpc("trust", { path: target });
      var loaded = await callRpc("load", { path: target });
      var ids = ((loaded && loaded.loaded) || []).map(function (x) {
        return x.plugin_id;
      });
      notify("已信任并加载：" + ids.join(", "), "success");
      closeModal();
      await refreshAll();
    } catch (err) {
      showModalError(err.message);
    } finally {
      setModalBusy(false);
    }
  });

  $btnModalTheme.addEventListener("click", async function () {
    var spec = $inputSpec.value.trim();
    if (!spec) return showModalError("请先输入本地 dsh 主题目录路径");
    $modalError.classList.add("hidden");
    setModalBusy(true);
    try {
      var res = await callRpc("import_theme", { path: spec });
      var themes = (res && res.themes) || [];
      $modalAudit.innerHTML =
        "<div><strong>零 JS 主题转换成功（共 " +
        themes.length +
        " 套）</strong></div>" +
        '<pre class="code-output">' +
        esc(JSON.stringify(themes, null, 2)) +
        "</pre>";
      $modalAudit.classList.remove("hidden");
      notify("已零 JS 提取 " + themes.length + " 套 Tobi 纯数据主题", "success");
    } catch (err) {
      showModalError(err.message);
    } finally {
      setModalBusy(false);
    }
  });

  document.getElementById("btn-exec-tool").addEventListener("click", async function () {
    if (!state.activeTool) return;
    var parsed = {};
    try {
      parsed = JSON.parse($runnerArgs.value.trim() || "{}");
    } catch (err) {
      $runnerOutput.textContent = "JSON 参数格式错误：" + err.message;
      $runnerOutput.classList.remove("hidden");
      return;
    }
    $runnerOutput.textContent = "执行中…";
    $runnerOutput.classList.remove("hidden");
    try {
      var res = await callRpc("invoke", {
        plugin_id: state.activeTool.pluginId,
        tool_name: state.activeTool.toolName,
        args: parsed,
      });
      $runnerOutput.textContent = res.output || JSON.stringify(res, null, 2);
    } catch (err) {
      $runnerOutput.textContent = "调用失败：" + err.message;
    }
  });

  postToHost({ type: "tobi:ready" });
  refreshAll();
})();
