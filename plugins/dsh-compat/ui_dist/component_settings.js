/* Dedicated settings.section host view inside dsh Bridge console.
 * Renders DSH plugins' custom React settings pages (registered via ctx.slots.register({ name: "settings.section" }))
 * inside the sandboxed dsh Bridge WebView without touching Tobi Desktop host DOM.
 */
(function () {
  "use strict";

  var rt = window.TobiDshRuntime;
  if (!rt) return;

  var $detailView = null;
  var $compView = null;
  var $compTitle = null;
  var $compSub = null;
  var $compBack = null;
  var $compMount = null;

  var activeDisposers = [];
  var activeScriptEl = null;
  var currentBackCb = null;

  function ensureDom() {
    if ($compView) return true;
    $detailView = document.getElementById("detail-view");
    $compView = document.getElementById("component-settings-view");
    $compTitle = document.getElementById("comp-settings-title");
    $compSub = document.getElementById("comp-settings-sub");
    $compBack = document.getElementById("btn-back-detail");
    $compMount = document.getElementById("component-settings-mount");
    if ($compBack) {
      $compBack.addEventListener("click", function () {
        close();
        if (typeof currentBackCb === "function") currentBackCb();
      });
    }
    return Boolean($compView && $compMount);
  }

  function cleanupMounted() {
    for (var i = activeDisposers.length - 1; i >= 0; i -= 1) {
      try { activeDisposers[i](); } catch (_) {}
    }
    activeDisposers = [];
    if ($compMount) {
      try {
        if (window.preact && typeof window.preact.render === "function") {
          window.preact.render(null, $compMount);
        }
      } catch (_) {}
      $compMount.innerHTML = "";
    }
    if (activeScriptEl && activeScriptEl.parentNode) {
      activeScriptEl.parentNode.removeChild(activeScriptEl);
    }
    activeScriptEl = null;
  }

  function createWritableScope(bundle, comp) {
    var value = Object.assign({}, (comp && comp.config) || {});
    var listeners = [];
    var saveTimer = null;

    function emit() {
      listeners.forEach(function (fn) {
        try { fn(); } catch (_) {}
      });
    }

    function persist(nextVal) {
      value = Object.assign({}, nextVal || {});
      emit();
      if (saveTimer) clearTimeout(saveTimer);
      saveTimer = setTimeout(function () {
        saveTimer = null;
        rt.callPluginRpc("update_config", {
          source_path: bundle.source_path,
          plugin_id: comp.plugin_id,
          config: value,
        }).catch(function () {});
      }, 350);
    }

    return {
      subscribe: function (fn) {
        if (typeof fn === "function") listeners.push(fn);
        return function () {
          var idx = listeners.indexOf(fn);
          if (idx >= 0) listeners.splice(idx, 1);
        };
      },
      getSnapshot: function () {
        return { value: value, writable: true };
      },
      set: function (nextVal) {
        persist(nextVal);
      },
      update: function (updater) {
        var nextVal = typeof updater === "function" ? updater(value) : Object.assign({}, value, updater || {});
        persist(nextVal);
      },
      patch: function (partial) {
        persist(Object.assign({}, value, partial || {}));
      },
    };
  }

  function close() {
    cleanupMounted();
    if ($compView) $compView.classList.add("hidden");
    if ($detailView) $detailView.classList.remove("hidden");
  }

  async function open(bundle, comp, opts) {
    if (!ensureDom()) return;
    cleanupMounted();
    currentBackCb = opts && typeof opts.onBack === "function" ? opts.onBack : null;

    if ($detailView) $detailView.classList.add("hidden");
    $compView.classList.remove("hidden");
    if ($compTitle) $compTitle.textContent = (comp && comp.plugin_id) || (bundle && bundle.name) || "组件设置";
    if ($compSub) $compSub.textContent = (bundle && bundle.description) || "";
    if ($compBack) $compBack.textContent = "← 返回 " + ((bundle && bundle.name) || "插件详情");
    $compMount.innerHTML = '<div class="muted small" style="padding: 16px 0;">正在加载组件专属设置页面…</div>';

    try {
      var res = await rt.callPluginRpc("client_entries", {});
      var entries = (res && res.entries) || [];
      var target = entries.find(function (e) {
        return e && (e.source_path === bundle.source_path || e.name === bundle.name || e.name === comp.plugin_id);
      });
      if (!target || !target.staged_url) {
        $compMount.innerHTML =
          '<div class="empty-state">该组件未提供自定义前端设置页（<code>settings.section</code>），请返回上一页使用 Schema 配置表单。</div>';
        return;
      }

      rt.takeLastLoadedModule();
      var scriptEl = await rt.loadExternalScript(target.staged_url);
      activeScriptEl = scriptEl;
      var mod = rt.takeLastLoadedModule();
      if (!mod || typeof mod.apply !== "function") {
        $compMount.innerHTML = '<div class="empty-state">该组件的前端模块未导出 <code>apply()</code> 入口。</div>';
        return;
      }

      var sectionEntries = [];
      var ctx = rt.createVirtualClientContext(activeDisposers, {
        onRegisterSlot: function (meta, Comp, _disp) {
          if (meta && meta.name === "settings.section" && typeof Comp === "function") {
            sectionEntries.push({ meta: meta, Comp: Comp });
          }
          return function () {};
        },
      });
      await mod.apply(ctx);

      if (!sectionEntries.length) {
        $compMount.innerHTML =
          '<div class="empty-state">该组件未注册 <code>settings.section</code> 自定义设置页，请返回上一页查看 Schema 配置。</div>';
        return;
      }

      $compMount.innerHTML = "";
      var writableScope = createWritableScope(bundle, comp);
      sectionEntries.forEach(function (item) {
        var host = document.createElement("div");
        host.className = "comp-settings-section";
        $compMount.appendChild(host);
        var props = { scope: writableScope };
        if (item.meta && typeof item.meta.inject === "function") {
          try {
            var extra = item.meta.inject();
            if (extra && typeof extra === "object") {
              Object.keys(extra).forEach(function (k) {
                if (extra[k] !== undefined) props[k] = extra[k];
              });
            }
          } catch (_) {}
        }
        try {
          if (window.preact && typeof window.preact.render === "function") {
            window.preact.render(rt.reactImpl.createElement(item.Comp, props), host);
            activeDisposers.push(function () {
              try { window.preact.render(null, host); } catch (_) {}
            });
          }
        } catch (err) {
          host.innerHTML =
            '<div class="error-box">组件设置页渲染异常：' + String((err && err.message) || err) + "</div>";
        }
      });
    } catch (err) {
      $compMount.innerHTML =
        '<div class="error-box">加载组件设置页失败：' + String((err && err.message) || err) + "</div>";
    }
  }

  window.TobiDshComponentSettings = {
    open: open,
    close: close,
  };
})();
