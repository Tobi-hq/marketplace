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
  var activeTabId = "";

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
    if (!current || typeof current.Comp !== "function") return;
    var mountEl = document.createElement("div");
    mountEl.style.width = "100%";
    mountEl.style.height = "100%";
    $body.appendChild(mountEl);
    try {
      if (window.preact && typeof window.preact.render === "function") {
        var defaultScope = {
          subscribe: function () { return function () {}; },
          getSnapshot: function () { return { value: {}, writable: false }; },
        };
        window.preact.render(rt.reactImpl.createElement(current.Comp, { scope: defaultScope }), mountEl);
      }
    } catch (err) {
      mountEl.textContent = "侧栏组件渲染失败：" + (err && err.message ? err.message : String(err));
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
            var tabId = String((meta && (meta.id || meta.name)) || entry.name + "_" + registeredTabs.length);
            var title = String((meta && (meta.title || meta.label || meta.name)) || entry.name);
            var CompFn = typeof Comp === "function" ? Comp : (meta && (meta.component || meta.render));
            if (typeof CompFn !== "function") return function () {};
            var item = { id: tabId, title: title, Comp: CompFn };
            registeredTabs.push(item);
            renderTabs();
            var remove = function () {
              var idx = registeredTabs.indexOf(item);
              if (idx >= 0) registeredTabs.splice(idx, 1);
              renderTabs();
            };
            disp.push(remove);
            return remove;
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
