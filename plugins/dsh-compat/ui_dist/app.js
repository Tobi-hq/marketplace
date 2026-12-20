/* Tobi UI Bridge v1 client + list/detail/modal console for tobi-official/dsh-compat v0.3.0 */
(function () {
  "use strict";

  var RPC_PREFIX = "ext.tobi-official.dsh-compat.";
  var nextId = 1;
  var pending = {};
  var state = {
    status: null,
    bundles: [],
    updates: {},
    selectedSourcePath: null,
    pendingInstallPath: "",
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

  function callHostRpc(method, params, timeoutMs) {
    return new Promise(function (resolve, reject) {
      var id = "host_" + String(nextId++) + "_" + Math.random().toString(36).slice(2, 7);
      var timer = window.setTimeout(function () {
        if (!pending[id]) return;
        delete pending[id];
        reject(new Error("RPC 请求超时：" + method));
      }, timeoutMs || 15000);
      pending[id] = { resolve: resolve, reject: reject, timer: timer };
      postToHost({
        type: "tobi:rpc",
        id: id,
        method: method,
        params: params || {},
      });
    });
  }

  function triggerHostThemeRefresh() {
    callHostRpc("theme.list", {}, 8000).catch(function () {});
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
        req.reject(new Error(String((data.error && data.error.message) || "RPC 调用失败")));
      } else {
        req.resolve(data.result);
      }
    }
  });

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // Safe Markdown renderer: strips raw HTML blocks, turns <img>/![alt] badges into clean pills,
  // and renders headings, fenced code blocks, bold, inline code, links, lists, and blockquotes.
  function renderInlineMd(raw) {
    var s = esc(raw);
    s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^)]+)\)/g, '<span class="md-link">$1</span>');
    return s;
  }

  function renderMarkdownSafe(md) {
    if (!md || !md.trim()) return '<p class="muted">该插件未提供 README 说明。</p>';
    // Strip HTML comments
    var cleaned = md.replace(/\r\n/g, "\n").replace(/<!--[\s\S]*?-->/g, "");
    var lines = cleaned.split("\n").slice(0, 160);
    var out = [];
    var inCode = false;
    var codeBuf = [];
    var badgeBuf = [];
    var tableBuf = [];

    function parseTableCells(line) {
      var s = String(line || "").trim();
      if (s.charAt(0) === "|") s = s.slice(1);
      if (s.charAt(s.length - 1) === "|") s = s.slice(0, -1);
      return s.split("|").map(function (c) { return c.trim(); });
    }

    function isTableSepLine(line) {
      var cells = parseTableCells(line);
      if (!cells.length) return false;
      return cells.every(function (c) { return /^:?-{2,}:?$/.test(c); });
    }

    function flushTable() {
      if (!tableBuf.length) return;
      if (tableBuf.length >= 2 && isTableSepLine(tableBuf[1])) {
        var headers = parseTableCells(tableBuf[0]);
        var rows = tableBuf.slice(2).map(parseTableCells);
        var thead = "<thead><tr>" + headers.map(function (h) { return "<th>" + renderInlineMd(h) + "</th>"; }).join("") + "</tr></thead>";
        var tbody = "<tbody>" + rows.map(function (r) {
          var tds = [];
          for (var c = 0; c < Math.max(headers.length, r.length); c += 1) {
            tds.push("<td>" + renderInlineMd(r[c] || "") + "</td>");
          }
          return "<tr>" + tds.join("") + "</tr>";
        }).join("") + "</tbody>";
        out.push('<div class="md-table-wrap"><table class="md-table">' + thead + tbody + "</table></div>");
      } else {
        for (var k = 0; k < tableBuf.length; k += 1) {
          out.push("<p>" + renderInlineMd(tableBuf[k]) + "</p>");
        }
      }
      tableBuf = [];
    }

    function flushBadges() {
      if (!badgeBuf.length) return;
      out.push(
        '<div class="md-badges">' +
          badgeBuf
            .map(function (label) {
              return '<span class="pill pill-abi">' + esc(label) + "</span>";
            })
            .join("") +
          "</div>"
      );
      badgeBuf = [];
    }

    for (var i = 0; i < lines.length; i += 1) {
      var rawLine = lines[i];
      var t = rawLine.trim();

      if (t.indexOf("```") === 0) {
        flushTable();
        flushBadges();
        if (inCode) {
          out.push('<pre class="code-output">' + esc(codeBuf.join("\n")) + "</pre>");
          codeBuf = [];
          inCode = false;
        } else {
          inCode = true;
        }
        continue;
      }
      if (inCode) {
        codeBuf.push(rawLine);
        continue;
      }

      // Extract alt labels from HTML <img ... alt="..."> or Markdown ![alt](url) badges
      if (/<img\b/i.test(t) || /^\[?!\[[^\]]*\]\([^)]+\)/.test(t)) {
        flushTable();
        var altMatch;
        var imgRe = /alt=["']([^"']+)["']/gi;
        while ((altMatch = imgRe.exec(t)) !== null) {
          if (altMatch[1].trim()) badgeBuf.push(altMatch[1].trim());
        }
        var mdImgRe = /!\[([^\]]+)\]\([^)]+\)/g;
        while ((altMatch = mdImgRe.exec(t)) !== null) {
          if (altMatch[1].trim()) badgeBuf.push(altMatch[1].trim());
        }
        continue;
      }

      // Skip pure HTML wrapper/tag lines (<p>, </p>, <div>, <a href...>, <br>, <picture>, etc.)
      var strippedHtml = t.replace(/<\/?[a-zA-Z][^>]*>/g, "").trim();
      if (!strippedHtml) {
        if (!t) {
          flushTable();
          flushBadges();
        }
        continue;
      }
      if (/^<\/?(?:p|div|a|img|br|hr|picture|source|table|tr|td|th|thead|tbody|span)\b/i.test(t) && strippedHtml.length < 3) {
        continue;
      }

      flushBadges();
      t = strippedHtml;

      // GFM pipe tables
      if (t.indexOf("|") !== -1 && (/^\|.*\|$/.test(t) || (tableBuf.length > 0 && /\|/.test(t)))) {
        tableBuf.push(t);
        continue;
      }
      flushTable();

      if (/^---+$/.test(t) || /^\*\*\*+$/.test(t)) {
        out.push('<hr class="md-hr" />');
      } else if (/^###\s+/.test(t)) {
        out.push("<h3>" + renderInlineMd(t.replace(/^###\s+/, "")) + "</h3>");
      } else if (/^##\s+/.test(t)) {
        out.push("<h2>" + renderInlineMd(t.replace(/^##\s+/, "")) + "</h2>");
      } else if (/^#\s+/.test(t)) {
        out.push("<h1>" + renderInlineMd(t.replace(/^#\s+/, "")) + "</h1>");
      } else if (/^>\s*/.test(t)) {
        out.push("<blockquote>" + renderInlineMd(t.replace(/^>\s*/, "")) + "</blockquote>");
      } else if (/^[-*+]\s+/.test(t)) {
        out.push("<p>• " + renderInlineMd(t.replace(/^[-*+]\s+/, "")) + "</p>");
      } else {
        out.push("<p>" + renderInlineMd(t) + "</p>");
      }
    }
    flushTable();
    flushBadges();
    if (inCode && codeBuf.length) {
      out.push('<pre class="code-output">' + esc(codeBuf.join("\n")) + "</pre>");
    }
    return out.join("") || '<p class="muted">该插件未提供可读 README 文本。</p>';
  }

  function renderIconHtml(bundle) {
    if (bundle.icon_data_url) {
      return '<div class="plugin-icon"><img src="' + esc(bundle.icon_data_url) + '" alt="" /></div>';
    }
    var initial = String(bundle.name || "DS").replace(/^@[^/]+\//, "").slice(0, 2).toUpperCase();
    return '<div class="plugin-icon">' + esc(initial) + "</div>";
  }

  // DOM refs
  var $listView = document.getElementById("list-view");
  var $detailView = document.getElementById("detail-view");
  var $detailContent = document.getElementById("detail-content");
  var $envBanner = document.getElementById("env-banner");
  var $pluginList = document.getElementById("plugin-list");
  var $loadedCount = document.getElementById("loaded-count");
  var $runnerSection = document.getElementById("tool-runner-section");
  var $runnerToolName = document.getElementById("runner-tool-name");
  var $runnerPluginId = document.getElementById("runner-plugin-id");
  var $runnerArgs = document.getElementById("runner-args");
  var $runnerOutput = document.getElementById("runner-output");

  var $modal = document.getElementById("modal-backdrop");
  var $modalTitle = document.getElementById("modal-title");
  var $modalSub = document.getElementById("modal-sub");
  var $stepInput = document.getElementById("modal-step-input");
  var $stepDone = document.getElementById("modal-step-done");
  var $footInput = document.getElementById("modal-foot-input");
  var $footDone = document.getElementById("modal-foot-done");
  var $inputSpec = document.getElementById("input-spec");
  var $selectRegistry = document.getElementById("select-registry");
  var $modalError = document.getElementById("modal-error");
  var $modalDoneError = document.getElementById("modal-done-error");
  var $summaryCard = document.getElementById("installed-summary-card");
  var $auditBox = document.getElementById("installed-audit-box");
  var $detailsBody = document.getElementById("installed-details-body");
  var $btnModalInstall = document.getElementById("btn-modal-install");
  var $btnModalAudit = document.getElementById("btn-modal-audit");
  var $btnModalTheme = document.getElementById("btn-modal-theme");
  var $btnModalTrustEnable = document.getElementById("btn-modal-trust-enable");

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

  function renderList() {
    var list = state.bundles || [];
    $loadedCount.textContent = list.length + " 个插件";
    if (!list.length) {
      $pluginList.innerHTML =
        '<div class="empty-card">' +
        '<div class="empty-icon">🧩</div>' +
        "<h3>还没有安装 dsh 插件</h3>" +
        "<p>点击右上角「添加插件」，输入 npm 包名（如 dsh-browser-cdp、dsh-email-reader）或本地目录即可安全导入。</p>" +
        '<button id="btn-empty-add" class="btn btn-primary" type="button">＋ 添加第一个 dsh 插件</button>' +
        "</div>";
      var emptyBtn = document.getElementById("btn-empty-add");
      if (emptyBtn) emptyBtn.addEventListener("click", openModal);
      return;
    }

    $pluginList.innerHTML = list
      .map(function (b) {
        var enabled = Boolean(b.enabled);
        var runningCount = Number(b.running_count || 0);
        var totalTools = Number(b.total_tools || 0);
        var statusCls = runningCount > 0 ? "running" : "";
        var statusTxt =
          runningCount > 0
            ? "运行中 · " + totalTools + " 工具"
            : enabled
              ? "已启用（恢复中…）"
              : "已停用";
        var upd = state.updates && state.updates[b.source_path];
        var hasUpd = Boolean(upd && upd.has_update && upd.latest_version);
        return (
          '<div class="plugin-row">' +
          '<div class="plugin-row-main" data-open-detail="' + esc(b.source_path) + '">' +
          renderIconHtml(b) +
          '<div class="plugin-info">' +
          '<div class="plugin-name">' +
          esc(b.name) +
          ' <span class="pill pill-abi">v' + esc(b.version || "0.0.0") + "</span>" +
          (hasUpd ? ' <span class="pill pill-update">新版 v' + esc(upd.latest_version) + "</span>" : "") +
          (b.trusted ? '<span class="pill pill-safe">SHA-256 已校验</span>' : "") +
          "</div>" +
          '<div class="plugin-desc">' + esc(b.description || b.source_path) + "</div>" +
          "</div>" +
          "</div>" +
          '<div class="plugin-row-right">' +
          (hasUpd
            ? '<button class="btn btn-primary btn-sm" data-update-bundle="' + esc(b.source_path) + '" type="button">更新</button>'
            : "") +
          '<span class="status-dot-label ' + statusCls + '"><span class="status-dot"></span>' + esc(statusTxt) + "</span>" +
          '<label class="switch">' +
          '<input type="checkbox" data-toggle-bundle="' + esc(b.source_path) + '"' + (enabled ? " checked" : "") + " />" +
          '<span class="slider"></span>' +
          "</label>" +
          "</div>" +
          "</div>"
        );
      })
      .join("");

    $pluginList.querySelectorAll("[data-open-detail]").forEach(function (el) {
      el.addEventListener("click", function () {
        openDetail(el.getAttribute("data-open-detail"));
      });
    });

    $pluginList.querySelectorAll("[data-update-bundle]").forEach(function (btn) {
      btn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        runBundleUpdate(btn.getAttribute("data-update-bundle"), btn);
      });
    });

    $pluginList.querySelectorAll("[data-toggle-bundle]").forEach(function (inp) {
      inp.addEventListener("change", async function () {
        var sp = inp.getAttribute("data-toggle-bundle");
        var want = inp.checked;
        inp.disabled = true;
        try {
          if (want) {
            await callRpc("trust", { path: sp });
          }
          await callRpc("toggle_bundle", { source_path: sp, enabled: want });
          notify(want ? "已启用插件" : "已停用插件", "info");
          await refreshAll();
        } catch (err) {
          inp.checked = !want;
          notify(err.message, "error");
        } finally {
          inp.disabled = false;
        }
      });
    });
  }

  function renderDetail() {
    if (!state.selectedSourcePath) return;
    var bundle = state.bundles.find(function (b) {
      return b.source_path === state.selectedSourcePath;
    });
    if (!bundle) {
      closeDetail();
      return;
    }

    var comps = Array.isArray(bundle.components) ? bundle.components : [];
    var runningCnt = comps.filter(function (c) {
      return c.running;
    }).length;

    var compsHtml = comps
      .map(function (c) {
        var tools = Array.isArray(c.tools) ? c.tools : [];
        var schema = c.config_schema || {};
        var cfg = c.config || {};
        var schemaKeys = Object.keys(schema);

        var toolsHtml = tools.length
          ? '<div class="component-tools">' +
            tools
              .map(function (t) {
                return (
                  '<button class="tool-chip" data-plugin="' +
                  esc(c.plugin_id) +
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

        var configHtml = "";
        if (schemaKeys.length) {
          var fieldsHtml = schemaKeys
            .map(function (key) {
              var meta = schema[key] || {};
              var val = cfg[key] !== undefined ? cfg[key] : meta.default !== undefined ? meta.default : "";
              return (
                '<div class="config-field">' +
                "<label>" + esc(key) + ' <span class="muted small">(' + esc(meta.type || "string") + ")</span></label>" +
                (meta.description ? '<div class="hint">' + esc(meta.description) + "</div>" : "") +
                '<input class="text-input" data-cfg-key="' + esc(key) + '" data-cfg-type="' + esc(meta.type || "string") + '" value="' + esc(val) + '" />' +
                "</div>"
              );
            })
            .join("");
          configHtml =
            '<details class="config-details">' +
            "<summary>组件配置（" + schemaKeys.length + " 项）</summary>" +
            '<div class="config-form" data-cfg-form="' + esc(c.plugin_id) + '">' +
            fieldsHtml +
            '<div><button class="btn btn-secondary btn-sm" data-save-cfg="' + esc(c.plugin_id) + '" type="button">保存并重载</button></div>' +
            "</div>" +
            "</details>";
        }

        return (
          '<div class="component-card">' +
          '<div class="component-top">' +
          "<div>" +
          '<button class="component-title-btn" data-open-comp-settings="' + esc(c.plugin_id) + '" type="button">' +
          esc(c.plugin_id) +
          ' <span class="muted">›</span></button>' +
          '<div class="muted small mono">' + esc(c.entry_path) + "</div>" +
          "</div>" +
          '<div class="plugin-row-right">' +
          '<button class="btn btn-secondary btn-sm" data-open-comp-settings="' + esc(c.plugin_id) + '" type="button">组件设置</button>' +
          '<span class="status-dot-label ' + (c.running ? "running" : "") + '"><span class="status-dot"></span>' + (c.running ? "运行中" : "已停用") + "</span>" +
          '<label class="switch">' +
          '<input type="checkbox" data-toggle-comp="' + esc(c.plugin_id) + '"' + (c.running ? " checked" : "") + " />" +
          '<span class="slider"></span>' +
          "</label>" +
          "</div>" +
          "</div>" +
          toolsHtml +
          configHtml +
          "</div>"
        );
      })
      .join("");

      var detailUpd = state.updates && state.updates[bundle.source_path];
      var detailHasUpd = Boolean(detailUpd && detailUpd.has_update && detailUpd.latest_version);
      $detailContent.innerHTML =
      '<div class="detail-header">' +
      renderIconHtml(bundle) +
      "<div>" +
      "<h1>" + esc(bundle.name) + "</h1>" +
      '<div class="detail-badges">' +
      '<span class="pill pill-abi">版本 ' + esc(bundle.version || "0.0.0") + "</span>" +
      (detailHasUpd ? '<span class="pill pill-update">可更新至 v' + esc(detailUpd.latest_version) + "</span>" : "") +
      (bundle.trusted ? '<span class="pill pill-safe">SHA-256 已校验</span>' : '<span class="pill pill-warn">未校验</span>') +
      '<span class="pill pill-abi">' + Number(bundle.total_tools || 0) + " 个工具</span>" +
      '<button class="btn ' + (detailHasUpd ? "btn-primary" : "btn-secondary") + ' btn-sm" id="btn-detail-update" type="button">' +
      (detailHasUpd ? "更新到 v" + esc(detailUpd.latest_version) : "检查并更新") +
      "</button>" +
      (/(theme|wallpaper|skin)/i.test(String(bundle.name || ""))
        ? '<button class="btn btn-primary btn-sm" id="btn-register-tobi-theme" type="button">零 JS 注册到 Tobi 外观主题</button>'
        : "") +
      "</div>" +
      "</div>" +
      "</div>" +
      '<div class="readme-card">' + renderMarkdownSafe((state.readmeCache && state.readmeCache[bundle.source_path]) || bundle.readme_markdown || bundle.description) + "</div>" +
      '<section class="section">' +
      '<div class="section-head"><h2>包含的组件</h2><span class="muted small">共 ' + comps.length + " 个 · " + runningCnt + " 运行中</span></div>" +
      compsHtml +
      "</section>" +
      '<section class="section">' +
      '<div class="section-head"><h2>来源信息</h2></div>' +
      '<div class="source-table">' +
      '<div class="source-row"><span class="source-key">代码来源</span><span class="source-val mono">' + esc(bundle.package_spec || bundle.name) + "</span></div>" +
      '<div class="source-row"><span class="source-key">当前版本</span><span class="source-val mono">' + esc(bundle.version || "0.0.0") + "</span></div>" +
      '<div class="source-row"><span class="source-key">本地路径</span><span class="source-val mono">' + esc(bundle.source_path) + "</span></div>" +
      '<div class="source-row"><span class="source-key">SHA-256</span><span class="source-val mono">' + esc(bundle.sha256 || "") + "</span></div>" +
      "</div>" +
      "</section>";

    var $btnDetailUpdate = $detailContent.querySelector("#btn-detail-update");
    if ($btnDetailUpdate) {
      $btnDetailUpdate.addEventListener("click", function () {
        runBundleUpdate(bundle.source_path, $btnDetailUpdate);
      });
    }

    var $btnRegTheme = $detailContent.querySelector("#btn-register-tobi-theme");
    if ($btnRegTheme) {
      $btnRegTheme.addEventListener("click", async function () {
        $btnRegTheme.disabled = true;
        $btnRegTheme.textContent = "正在提取并注册…";
        try {
          var res = await callRpc("import_theme", { path: bundle.source_path });
          var themes = (res && res.themes) || [];
          triggerHostThemeRefresh();
          notify("已零 JS 注册 " + themes.length + " 套主题到 ~/.tobi/themes/，可在 Tobi「设置 → 外观」切换或删除", "success");
        } catch (err) {
          notify("注册主题失败：" + err.message, "error");
        } finally {
          $btnRegTheme.disabled = false;
          $btnRegTheme.textContent = "零 JS 注册到 Tobi 外观主题";
        }
      });
    }

    $detailContent.querySelectorAll("[data-open-comp-settings]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var pid = btn.getAttribute("data-open-comp-settings");
        var comp = comps.find(function (x) { return x.plugin_id === pid; });
        if (comp && window.TobiDshComponentSettings) {
          window.TobiDshComponentSettings.open(bundle, comp, {
            onBack: function () { refreshAll(); },
          });
        }
      });
    });

    $detailContent.querySelectorAll("[data-toggle-comp]").forEach(function (inp) {
      inp.addEventListener("change", async function () {
        var pid = inp.getAttribute("data-toggle-comp");
        var want = inp.checked;
        inp.disabled = true;
        try {
          await callRpc("toggle_component", {
            source_path: bundle.source_path,
            plugin_id: pid,
            enabled: want,
          });
          await refreshAll();
        } catch (err) {
          inp.checked = !want;
          notify(err.message, "error");
        } finally {
          inp.disabled = false;
        }
      });
    });

    $detailContent.querySelectorAll("[data-save-cfg]").forEach(function (btn) {
      btn.addEventListener("click", async function () {
        var pid = btn.getAttribute("data-save-cfg");
        var form = $detailContent.querySelector('[data-cfg-form="' + CSS.escape(pid) + '"]');
        var nextCfg = {};
        if (form) {
          form.querySelectorAll("[data-cfg-key]").forEach(function (inp) {
            var k = inp.getAttribute("data-cfg-key");
            var typ = inp.getAttribute("data-cfg-type");
            var raw = inp.value;
            if (typ === "boolean") nextCfg[k] = raw === "true" || raw === "1";
            else if (typ === "number" || typ === "natural") nextCfg[k] = Number(raw);
            else nextCfg[k] = raw;
          });
        }
        btn.disabled = true;
        try {
          await callRpc("update_config", {
            source_path: bundle.source_path,
            plugin_id: pid,
            config: nextCfg,
          });
          notify("配置已保存并重载 " + pid, "success");
          await refreshAll();
        } catch (err) {
          notify(err.message, "error");
        } finally {
          btn.disabled = false;
        }
      });
    });

    $detailContent.querySelectorAll(".tool-chip").forEach(function (chip) {
      chip.addEventListener("click", function () {
        openToolRunner(chip.getAttribute("data-plugin"), chip.getAttribute("data-tool"));
      });
    });
  }

  function openDetail(sourcePath) {
    state.selectedSourcePath = sourcePath;
    $listView.classList.add("hidden");
    $detailView.classList.remove("hidden");
    renderDetail();
    callRpc("readme", { source_path: sourcePath })
      .then(function (res) {
        if (res && res.readme_markdown) {
          state.readmeCache = state.readmeCache || {};
          state.readmeCache[sourcePath] = res.readme_markdown;
        }
        if (state.selectedSourcePath !== sourcePath) return;
        var cardEl = $detailContent.querySelector(".readme-card");
        if (cardEl && res && res.readme_markdown) {
          cardEl.innerHTML = renderMarkdownSafe(res.readme_markdown);
        }
      })
      .catch(function () {});
  }

  function closeDetail() {
    state.selectedSourcePath = null;
    $detailView.classList.add("hidden");
    $listView.classList.remove("hidden");
  }

  function openToolRunner(pluginId, toolName) {
    state.activeTool = { pluginId: pluginId, toolName: toolName };
    $runnerToolName.textContent = toolName;
    $runnerPluginId.textContent = pluginId;
    $runnerArgs.value = "{}";
    $runnerOutput.classList.add("hidden");
    $runnerOutput.textContent = "";
    $runnerSection.classList.remove("hidden");
    $runnerSection.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  var restorePollTimer = null;
  var restorePollAttempts = 0;

  async function refreshAll() {
    try {
      var results = await Promise.all([callRpc("status", {}), callRpc("registry", {})]);
      state.status = results[0];
      state.bundles = (results[1] && results[1].bundles) || [];
      renderEnv();
      renderList();
      if (state.selectedSourcePath) renderDetail();
      var stillRestoring = state.bundles.some(function (b) {
        return b.enabled && !(Number(b.running_count || 0) > 0);
      });
      if (restorePollTimer) {
        clearTimeout(restorePollTimer);
        restorePollTimer = null;
      }
      if (stillRestoring && restorePollAttempts < 8) {
        restorePollAttempts += 1;
        restorePollTimer = setTimeout(refreshAll, 2000);
      } else if (!stillRestoring) {
        restorePollAttempts = 0;
      }
    } catch (err) {
      $envBanner.innerHTML = '<div class="error-box">' + esc(err.message) + "</div>";
    }
  }

  // Modal helpers
  function openModal() {
    state.pendingInstallPath = "";
    $modalTitle.textContent = "添加 dsh 插件";
    $modalSub.classList.remove("hidden");
    $stepInput.classList.remove("hidden");
    $footInput.classList.remove("hidden");
    $stepDone.classList.add("hidden");
    $footDone.classList.add("hidden");
    $modalError.classList.add("hidden");
    $modalDoneError.classList.add("hidden");
    var $logWrap = document.getElementById("modal-log-wrap");
    if ($logWrap) $logWrap.classList.add("hidden");
    $modal.classList.remove("hidden");
    $inputSpec.focus();
  }

  function closeModal() {
    if (state.activeInstallJobId) {
      var cancelId = state.activeInstallJobId;
      state.activeInstallJobId = "";
      callRpc("install_cancel", { job_id: cancelId }, 5000).catch(function () {});
    }
    $modal.classList.add("hidden");
  }

  function setModalBusy(busy, label, cancellable) {
    $btnModalInstall.disabled = busy && !cancellable;
    $btnModalAudit.disabled = busy;
    $btnModalTheme.disabled = busy;
    $btnModalTrustEnable.disabled = busy;
    $btnModalInstall.textContent = busy && label ? label : "安装并审计";
  }

  function showModalDoneStep(info) {
    state.pendingInstallPath = info.path;
    $modalTitle.textContent = "";
    $modalSub.classList.add("hidden");
    $stepInput.classList.add("hidden");
    $footInput.classList.add("hidden");
    $stepDone.classList.remove("hidden");
    $footDone.classList.remove("hidden");
    $modalDoneError.classList.add("hidden");

    $summaryCard.innerHTML =
      '<div class="pkg-title">' + esc(info.name) + "</div>" +
      (info.description ? '<div class="pkg-desc">' + esc(info.description.slice(0, 220)) + "</div>" : "") +
      '<div class="muted small">版本 ' + esc(info.version || "0.0.0") + " · SHA-256 " + esc((info.sha256 || "").slice(0, 14)) + "…</div>";

    var findings = info.findings || [];
    if (findings.length) {
      $auditBox.innerHTML =
        "<strong>静态安全审计提示（" + findings.length + " 条）</strong>" +
        "<ul>" +
        findings.slice(0, 6).map(function (f) { return "<li>" + esc(f) + "</li>"; }).join("") +
        "</ul>";
      $auditBox.classList.remove("hidden");
    } else {
      $auditBox.classList.add("hidden");
    }

    $detailsBody.innerHTML =
      "<div>安装位置：<span class='mono'>" + esc(info.path) + "</span></div>" +
      (info.installCmd ? '<div class="cmd-box">$ ' + esc(info.installCmd) + "</div>" : "");
  }

  async function checkAllUpdates() {
    var $btn = document.getElementById("btn-check-updates");
    if ($btn) {
      $btn.disabled = true;
      $btn.textContent = "检查中…";
    }
    try {
      var res = await callRpc("check_updates", {}, 30000);
      var map = {};
      var count = 0;
      ((res && res.updates) || []).forEach(function (u) {
        if (u && u.source_path) {
          map[u.source_path] = u;
          if (u.has_update) count += 1;
        }
      });
      state.updates = map;
      renderList();
      if (state.selectedSourcePath) renderDetail();
      notify(count > 0 ? "发现 " + count + " 个插件有新版本，可点击「更新」一键升级" : "所有已安装插件均为最新版本", count > 0 ? "success" : "info");
    } catch (err) {
      notify("检查更新失败：" + err.message, "error");
    } finally {
      if ($btn) {
        $btn.disabled = false;
        $btn.innerHTML = "<span>↑</span><span>检查更新</span>";
      }
    }
  }

  async function runBundleUpdate(sourcePath, btnEl) {
    if (!sourcePath) return;
    var origText = btnEl ? btnEl.textContent : "";
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.textContent = "正在更新…";
    }
    try {
      var started = await callRpc("update_start", { source_path: sourcePath }, 15000);
      var jobId = started && started.job_id;
      if (!jobId) throw new Error("未能启动更新任务");
      var job = started;
      while (job.status === "running") {
        if (btnEl) {
          var sec = job.elapsed_s && job.elapsed_s.toFixed ? job.elapsed_s.toFixed(0) : "0";
          btnEl.textContent = "更新中 " + sec + "s…";
        }
        await new Promise(function (r) { setTimeout(r, 500); });
        job = await callRpc("install_status", { job_id: jobId }, 15000);
      }
      if (job.status === "error") {
        throw new Error(job.error || "更新失败");
      }
      if (job.status === "cancelled") {
        notify("已取消更新", "info");
        return;
      }
      var r = job.result || {};
      delete state.updates[sourcePath];
      var msg =
        "已更新 " +
        (r.package_spec || "插件") +
        "（v" +
        (r.old_version || "?") +
        " → v" +
        (r.new_version || "?") +
        "）";
      if (r.theme_updated) {
        triggerHostThemeRefresh();
        msg += "，并已原地更新 Tobi 外观主题（保留你的自定义设置）";
      }
      notify(msg, "success");
      await refreshAll();
    } catch (err) {
      notify("更新失败：" + err.message, "error");
    } finally {
      if (btnEl) {
        btnEl.disabled = false;
        btnEl.textContent = origText;
      }
    }
  }

  // Event bindings
  var $btnCheckUpdates = document.getElementById("btn-check-updates");
  if ($btnCheckUpdates) $btnCheckUpdates.addEventListener("click", checkAllUpdates);
  document.getElementById("btn-refresh").addEventListener("click", refreshAll);
  document.getElementById("btn-open-add").addEventListener("click", openModal);
  document.getElementById("btn-close-modal").addEventListener("click", closeModal);
  document.getElementById("btn-back-list").addEventListener("click", closeDetail);
  document.getElementById("btn-close-runner").addEventListener("click", function () {
    $runnerSection.classList.add("hidden");
  });

  document.getElementById("btn-detail-remove").addEventListener("click", async function () {
    if (!state.selectedSourcePath) return;
    try {
      await callRpc("remove", { source_path: state.selectedSourcePath });
      notify("已彻底卸载该 dsh 插件", "info");
      closeDetail();
      await refreshAll();
    } catch (err) {
      notify(err.message, "error");
    }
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
    if (state.activeInstallJobId) {
      var jid = state.activeInstallJobId;
      state.activeInstallJobId = "";
      $btnModalInstall.disabled = true;
      $btnModalInstall.textContent = "正在取消…";
      callRpc("install_cancel", { job_id: jid }, 5000).catch(function () {});
      return;
    }
    var spec = $inputSpec.value.trim();
    if (!spec) {
      $modalError.textContent = "请先输入 npm 包名或本地 .tgz 路径";
      $modalError.classList.remove("hidden");
      return;
    }
    var $logWrap = document.getElementById("modal-log-wrap");
    var $logStatus = document.getElementById("modal-log-status");
    var $logElapsed = document.getElementById("modal-log-elapsed");
    var $logOutput = document.getElementById("modal-log-output");

    $modalError.classList.add("hidden");
    if ($logWrap) {
      $logWrap.classList.remove("hidden");
      $logStatus.textContent = "正在拉取并安装 " + spec + " …";
      $logElapsed.textContent = "0.0s";
      $logOutput.textContent = "$ npm install --ignore-scripts --legacy-peer-deps " + spec;
      var $mb = $logWrap.closest(".modal-body");
      if ($mb) $mb.scrollTop = $mb.scrollHeight;
    }
    setModalBusy(true, "取消安装", true);
    try {
      var started = await callRpc(
        "install_start",
        { package_spec: spec, registry: $selectRegistry.value },
        15000
      );
      var jobId = started && started.job_id;
      if (!jobId) throw new Error("未能启动安装任务");
      state.activeInstallJobId = jobId;

      var job = started;
      var scrollLogToBottom = function () {
        if (!$logOutput) return;
        $logOutput.scrollTop = $logOutput.scrollHeight;
        requestAnimationFrame(function () {
          $logOutput.scrollTop = $logOutput.scrollHeight;
        });
      };
      while (job.status === "running") {
        if ($logWrap) {
          $logElapsed.textContent = String((job.elapsed_s || 0).toFixed ? job.elapsed_s.toFixed(1) : job.elapsed_s) + "s";
          $logOutput.textContent = (job.logs || []).join("\n");
          scrollLogToBottom();
        }
        await new Promise(function (r) { setTimeout(r, 450); });
        job = await callRpc("install_status", { job_id: jobId }, 15000);
      }

      if ($logWrap) {
        $logElapsed.textContent = String((job.elapsed_s || 0).toFixed ? job.elapsed_s.toFixed(1) : job.elapsed_s) + "s";
        $logOutput.textContent = (job.logs || []).join("\n");
        scrollLogToBottom();
      }

      if (job.status === "cancelled") {
        if ($logStatus) $logStatus.textContent = "已取消安装";
        return;
      }
      if (job.status !== "done" || !job.result) {
        if ($logStatus) $logStatus.textContent = "安装失败";
        throw new Error(job.error || "安装失败");
      }

      if ($logStatus) $logStatus.textContent = "安装并审计完成";
      var res = job.result;
      var rec = res.record || {};
      var audit = res.audit || {};
      showModalDoneStep({
        path: res.package_path,
        name: rec.name || spec,
        version: rec.version || "0.0.0",
        description: rec.description || "",
        sha256: audit.sha256 || "",
        findings: audit.findings || [],
        installCmd: res.install_cmd || "",
      });
      await refreshAll();
    } catch (err) {
      $modalError.textContent = err.message;
      $modalError.classList.remove("hidden");
    } finally {
      state.activeInstallJobId = "";
      setModalBusy(false);
    }
  });

  $btnModalAudit.addEventListener("click", async function () {
    var spec = $inputSpec.value.trim();
    if (!spec) {
      $modalError.textContent = "请先输入本地 dsh 插件目录或文件路径";
      $modalError.classList.remove("hidden");
      return;
    }
    $modalError.classList.add("hidden");
    setModalBusy(true);
    try {
      var res = await callRpc("audit", { path: spec });
      var rep = res.report || {};
      showModalDoneStep({
        path: rep.source_path || spec,
        name: spec,
        version: "local",
        description: "本地插件目录静态审计完成",
        sha256: rep.sha256 || "",
        findings: rep.findings || [],
        installCmd: "",
      });
    } catch (err) {
      $modalError.textContent = err.message;
      $modalError.classList.remove("hidden");
    } finally {
      state.activeInstallJobId = "";
      setModalBusy(false);
    }
  });

  $btnModalTrustEnable.addEventListener("click", async function () {
    var target = state.pendingInstallPath;
    if (!target) return;
    $modalDoneError.classList.add("hidden");
    $btnModalTrustEnable.disabled = true;
    $btnModalTrustEnable.textContent = "正在启用…";
    try {
      await callRpc("trust", { path: target });
      await callRpc("load", { path: target });
      notify("已信任 SHA-256 并启用插件", "success");
      closeModal();
      await refreshAll();
      openDetail(target);
    } catch (err) {
      $modalDoneError.textContent = err.message;
      $modalDoneError.classList.remove("hidden");
    } finally {
      $btnModalTrustEnable.disabled = false;
      $btnModalTrustEnable.textContent = "信任 SHA-256 并立即启用";
    }
  });

  $btnModalTheme.addEventListener("click", async function () {
    var spec = $inputSpec.value.trim();
    if (!spec) {
      $modalError.textContent = "请先输入本地 dsh 主题目录路径";
      $modalError.classList.remove("hidden");
      return;
    }
    $modalError.classList.add("hidden");
    setModalBusy(true);
    try {
      var res = await callRpc("import_theme", { path: spec });
      var themes = (res && res.themes) || [];
      notify("已零 JS 提取 " + themes.length + " 套 Tobi 纯数据主题", "success");
      $runnerToolName.textContent = "零 JS 主题导入结果";
      $runnerPluginId.textContent = spec;
      $runnerArgs.value = "{}";
      $runnerOutput.textContent = JSON.stringify(themes, null, 2);
      $runnerOutput.classList.remove("hidden");
      $runnerSection.classList.remove("hidden");
      closeModal();
    } catch (err) {
      $modalError.textContent = err.message;
      $modalError.classList.remove("hidden");
    } finally {
      state.activeInstallJobId = "";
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
