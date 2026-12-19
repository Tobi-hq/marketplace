/* Sandboxed workbench.side_panel stage for DSH plugins' sidebarRightTabs. */
(function () {
  "use strict";

  var rt = window.TobiDshRuntime;
  if (!rt) return;

  var $tabs = document.getElementById("sp-tabs");
  var $body = document.getElementById("sp-body");

  var mountedClients = {};
  var failedClients = {};
  var registeredTabs = []; // [{ id, title, Comp }]
  var slotBodyById = {}; // tabId -> Comp (for 2-stage sidebar.right.pane.tab registrations)
  var activeTabId = "";
  var currentContext = { threadId: "", workspace: "" };

  window.addEventListener("message", function (ev) {
    var d = ev.data;
    if (!d || typeof d !== "object") return;
    if (d.type === "tobi:context") {
      var nextTid = String(d.thread_id || d.threadId || "");
      var nextWs = String(d.workspace || d.workspace_root || "");
      if (nextTid !== currentContext.threadId || nextWs !== currentContext.workspace) {
        currentContext.threadId = nextTid;
        currentContext.workspace = nextWs;
        renderTabs();
      }
      return;
    }
    if (d.type === "tobi:side_panel:open") {
      var p = (d.params && typeof d.params === "object") ? d.params : {};
      var wantTab = String(p.tab || "").toLowerCase();
      var wantFile = String(p.file || p.path || "").trim().replace(/^\/+/, "");
      var wantSid = String(p.session_id || currentContext.threadId || "tobi-session");
      if (p.session_id) currentContext.threadId = String(p.session_id);
      var matched = registeredTabs.find(function (t) {
        return wantTab && String(t.id || "").toLowerCase().indexOf(wantTab) !== -1;
      });
      if (matched) {
        activeTabId = matched.id;
        if (wantFile) {
          matched.filePath = wantFile;
          var encPath = wantFile.split("/").map(encodeURIComponent).join("/");
          matched.contentId = String(p.contentId || ("dsh-resource://file/session/" + encodeURIComponent(wantSid) + "/" + encPath));
        } else if (p.contentId) {
          matched.contentId = String(p.contentId);
        }
        renderTabs();
      }
    }
  });

  function renderTabs() {
    if (!registeredTabs.length) {
      $tabs.innerHTML = "";
      $body.innerHTML =
        '<div class="sp-empty">暂无已启用的 dsh 右侧栏标签页。<br />启用带有 <code>sidebarRightTabs</code> 的 dsh 插件后会自动出现在此处。</div>';
      return;
    }
    if (!registeredTabs.some(function (t) { return t.id === activeTabId; })) {
      activeTabId = registeredTabs[0].id;
    }
    $tabs.innerHTML = "";
    registeredTabs.forEach(function (tab) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "sp-tab" + (tab.id === activeTabId ? " active" : "");
      btn.textContent = tab.title || tab.id;
      btn.addEventListener("click", function () {
        activeTabId = tab.id;
        renderTabs();
      });
      $tabs.appendChild(btn);
    });

    var current = registeredTabs.find(function (t) { return t.id === activeTabId; });
    $body.innerHTML = "";
    var slotRec = current ? slotBodyById[current.id] : null;
    var CompFn = current && (typeof current.Comp === "function" ? current.Comp : (slotRec && slotRec.Comp));
    if (!current || typeof CompFn !== "function") {
      $body.innerHTML = '<div class="sp-empty">正在加载标签页内容…</div>';
      return;
    }
    var mountEl = document.createElement("div");
    mountEl.style.width = "100%";
    mountEl.style.height = "100%";
    mountEl.style.display = "flex";
    mountEl.style.flexDirection = "column";
    $body.appendChild(mountEl);

    var compMount = mountEl;
    if (String(current.id || "").toLowerCase().indexOf("univer") !== -1) {
      var bar = document.createElement("div");
      bar.style.cssText =
        "display:flex;gap:6px;padding:8px 10px;border-bottom:1px solid var(--border);flex-shrink:0;align-items:center;";
      var inp = document.createElement("input");
      inp.type = "text";
      inp.value = current.filePath || "";
      inp.placeholder = "输入 .univer 路径，例如 univer-demo/demo.univer";
      inp.style.cssText =
        "flex:1;min-width:0;padding:5px 8px;border:1px solid var(--border);border-radius:6px;background:var(--bg);font-size:12px;";
      var openBtn = document.createElement("button");
      openBtn.type = "button";
      openBtn.textContent = "打开";
      openBtn.style.cssText =
        "padding:5px 10px;border:1px solid var(--border);border-radius:6px;background:var(--card);cursor:pointer;font-size:12px;";
      var triggerOpen = function () {
        var fp = inp.value.trim().replace(/^\/+/, "");
        current.filePath = fp;
        if (fp) {
          var sid = encodeURIComponent(currentContext.threadId || "tobi-session");
          var encPath = fp.split("/").map(encodeURIComponent).join("/");
          current.contentId = "dsh-resource://file/session/" + sid + "/" + encPath;
        } else {
          current.contentId = "";
        }
        renderTabs();
      };
      openBtn.addEventListener("click", triggerOpen);
      inp.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") triggerOpen();
      });
      bar.appendChild(inp);
      bar.appendChild(openBtn);
      mountEl.appendChild(bar);

      compMount = document.createElement("div");
      compMount.style.cssText = "flex:1;min-height:0;overflow:auto;position:relative;";
      mountEl.appendChild(compMount);
      if (!current.contentId) {
        compMount.innerHTML =
          '<div class="sp-empty">在上方输入工作区内的 <code>.univer</code> 文件路径后回车，即可在右侧栏预览表格/文档。</div>';
        return;
      }
    }

    try {
      if (window.preact && typeof window.preact.render === "function") {
        var defaultScope = {
          subscribe: function () { return function () {}; },
          getSnapshot: function () { return { value: {}, writable: false }; },
        };
        var tabObj = {
          id: current.id,
          title: current.title || current.id,
          contentId: current.contentId || "",
          active: true,
          params: {},
        };
        var props = {
          scope: defaultScope,
          tabId: current.id,
          tab: tabObj,
          sessionId: currentContext.threadId || "",
          useTabInfo: function () {
            return {
              tab: tabObj,
              id: tabObj.id,
              title: tabObj.title,
              active: true,
              params: {},
            };
          },
        };
        var slotMeta = (slotRec && slotRec.meta) || current.meta;
        if (slotMeta && typeof slotMeta.inject === "function") {
          try {
            var extra = slotMeta.inject(currentContext.threadId || "");
            if (extra && typeof extra === "object") {
              Object.keys(extra).forEach(function (k) { props[k] = extra[k]; });
            }
          } catch (_) {}
        }
        window.preact.render(rt.reactImpl.createElement(CompFn, props), compMount);
      }
    } catch (err) {
      compMount.textContent = "侧栏组件渲染失败：" + (err && err.message ? err.message : String(err));
    }
  }

  function unmountClient(sourcePath) {
    var rec = mountedClients[sourcePath];
    if (!rec) return;
    delete mountedClients[sourcePath];
    for (var i = rec.disposers.length - 1; i >= 0; i -= 1) {
      try { rec.disposers[i](); } catch (_) {}
    }
    if (rec.scriptEl && rec.scriptEl.parentNode) {
      rec.scriptEl.parentNode.removeChild(rec.scriptEl);
    }
    renderTabs();
  }

  async function mountClientEntry(entry) {
    var key = entry.source_path;
    if (!entry.staged_url) return;
    if (mountedClients[key] && mountedClients[key].sha256 === entry.sha256) return;
    if (failedClients[key] && failedClients[key] === entry.sha256) return;
    unmountClient(key);
    rt.takeLastLoadedModule();
    var disposers = [];
    try {
      var scriptEl = await rt.loadExternalScript(entry.staged_url);
      var mod = rt.takeLastLoadedModule();
      if (mod && typeof mod.apply === "function") {
        var ctx = rt.createVirtualClientContext(disposers, {
          onRegisterSideTab: function (meta, Comp, disp) {
            var tabId = String((meta && (meta.id || meta.key || meta.name)) || entry.name + "_" + registeredTabs.length);
            var rawTitle = meta && (meta.title || meta.label || meta.name);
            if (typeof rawTitle === "function") {
              try { rawTitle = rawTitle(); } catch (_) { rawTitle = ""; }
            }
            var title = String(rawTitle || entry.name);
            var CompFn = typeof Comp === "function" ? Comp : (meta && (meta.component || meta.render || meta.Component));
            var existing = registeredTabs.find(function (t) { return t.id === tabId; });
            var preSlot = slotBodyById[tabId];
            var item = existing || {
              id: tabId,
              title: title,
              Comp: CompFn || (preSlot && preSlot.Comp) || null,
              meta: (preSlot && preSlot.meta) || meta,
            };
            if (existing) {
              existing.title = title;
              if (CompFn) existing.Comp = CompFn;
            } else {
              registeredTabs.push(item);
            }
            renderTabs();
            var remove = function () {
              var idx = registeredTabs.indexOf(item);
              if (idx >= 0) registeredTabs.splice(idx, 1);
              renderTabs();
            };
            disp.push(remove);
            return remove;
          },
          onRegisterSlot: function (meta, Comp, disp) {
            if (meta && meta.name === "sidebar.right.pane.tab" && typeof Comp === "function") {
              var keyId = String(meta.id || meta.key || meta.tabId || meta.tab || entry.name);
              slotBodyById[keyId] = { Comp: Comp, meta: meta };
              registeredTabs.forEach(function (t) {
                if (t.id === keyId && !t.Comp) {
                  t.Comp = Comp;
                  t.meta = meta;
                }
              });
              renderTabs();
              var removeSlot = function () {
                delete slotBodyById[keyId];
              };
              disp.push(removeSlot);
              return removeSlot;
            }
            return function () {};
          },
        });
        await mod.apply(ctx);
        mountedClients[key] = { sha256: entry.sha256, disposers: disposers, scriptEl: scriptEl };
        delete failedClients[key];
      }
    } catch (err) {
      failedClients[key] = entry.sha256;
      if (typeof console !== "undefined" && console.warn) {
        console.warn("[dsh-compat] side_panel mount skipped (" + entry.name + "):", err);
      }
    }
  }

  async function syncSidePanels() {
    try {
      var res = await rt.callPluginRpc("client_entries", {});
      var entries = (res && res.entries) || [];
      var activeKeys = {};
      for (var i = 0; i < entries.length; i += 1) {
        activeKeys[entries[i].source_path] = true;
        await mountClientEntry(entries[i]);
      }
      Object.keys(mountedClients).forEach(function (k) {
        if (!activeKeys[k]) unmountClient(k);
      });
      Object.keys(failedClients).forEach(function (k) {
        if (!activeKeys[k]) delete failedClients[k];
      });
    } catch (_) {}
  }

  rt.postToHost({ type: "tobi:ready" });
  rt.refreshSessions();
  setTimeout(syncSidePanels, 100);
  setInterval(syncSidePanels, 6000);
})();
