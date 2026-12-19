/* Sandboxed workbench.overlay stage for dsh client.js bundles.
 * Uses TobiDshRuntime (dsh_client_runtime.js) + tobi:hit_rects full-viewport click-through.
 */
(function () {
  "use strict";

  var rt = window.TobiDshRuntime;
  if (!rt) return;

  var mountedClients = {}; // source_path -> { sha256, disposers: [], scriptEl }
  var failedClients = {}; // source_path -> sha256

  var defaultScope = {
    subscribe: function () { return function () {}; },
    getSnapshot: function () { return { value: {}, writable: false }; },
  };

  function mountOverlaySlotComponent(Comp, disposers) {
    if (typeof Comp !== "function") return function () {};
    var host = document.createElement("div");
    host.setAttribute("data-dsh-slot", "shell.overlay");
    document.body.appendChild(host);
    try {
      if (window.preact && typeof window.preact.render === "function") {
        window.preact.render(rt.reactImpl.createElement(Comp, { scope: defaultScope }), host);
      } else {
        Comp({ scope: defaultScope });
      }
    } catch (err) {
      if (typeof console !== "undefined" && console.warn) {
        console.warn("[dsh-compat] slot component render error:", err);
      }
    }
    var dispose = function () {
      try {
        if (window.preact && typeof window.preact.render === "function") {
          window.preact.render(null, host);
        }
      } catch (_) {}
      if (host.parentNode) host.parentNode.removeChild(host);
    };
    disposers.push(dispose);
    return dispose;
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
          onRegisterSlot: function (meta, Comp, disp) {
            if (meta && meta.name === "shell.overlay" && typeof Comp === "function") {
              return mountOverlaySlotComponent(Comp, disp);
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
        console.warn("[dsh-compat] optional client overlay skipped (" + entry.name + "):", err);
      }
    }
  }

  async function syncOverlays() {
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
      pushHitRects(true);
      setTimeout(function () { pushHitRects(false); }, 100);
    } catch (_) {}
  }

  // Full-viewport click-through hit-region bridge (tobi:hit_rects)
  var isPointerDown = false;
  var pointerWatchdog = null;
  var lastHitSig = "";
  var hitTimer = null;
  var SHADOW_PAD = 36;

  function collectVisibleHitRects() {
    var rects = [];
    var candidates = [];

    function enqueueVisible(parent, depth) {
      if (!parent || !parent.children || depth > 3) return;
      for (var c = 0; c < parent.children.length; c += 1) {
        var child = parent.children[c];
        if (!child || child.tagName === "SCRIPT" || child.tagName === "STYLE" || child.hidden) continue;
        var st = window.getComputedStyle(child);
        if (!st || st.display === "none" || st.visibility === "hidden") continue;
        var r = child.getBoundingClientRect();
        if (
          (child.hasAttribute && child.hasAttribute("data-dsh-slot")) ||
          (r.width <= 4 && r.height <= 4 && child.children && child.children.length > 0)
        ) {
          enqueueVisible(child, depth + 1);
        } else {
          candidates.push(child);
        }
      }
    }
    enqueueVisible(document.body, 0);

    var vw = window.innerWidth || 0;
    var vh = window.innerHeight || 0;
    for (var i = 0; i < candidates.length; i += 1) {
      var el = candidates[i];
      if (!el || el.tagName === "SCRIPT" || el.tagName === "STYLE" || el.hidden) continue;
      var st = window.getComputedStyle(el);
      if (!st || st.display === "none" || st.visibility === "hidden") continue;
      if (st.pointerEvents === "none" && parseFloat(st.opacity || "1") <= 0.02) continue;
      var rect = el.getBoundingClientRect();
      if (rect.width <= 4 || rect.height <= 4) continue;
      var x = Math.max(0, Math.floor(rect.left - SHADOW_PAD));
      var y = Math.max(0, Math.floor(rect.top - SHADOW_PAD));
      var right = Math.min(vw > 0 ? vw : rect.right + SHADOW_PAD, Math.ceil(rect.right + SHADOW_PAD));
      var bottom = Math.min(vh > 0 ? vh : rect.bottom + SHADOW_PAD, Math.ceil(rect.bottom + SHADOW_PAD));
      var w = right - x;
      var h = bottom - y;
      if (w > 0 && h > 0) rects.push({ x: x, y: y, w: w, h: h });
    }
    return rects;
  }

  function pushHitRects(force) {
    var rects = isPointerDown ? [] : collectVisibleHitRects();
    var sig = (isPointerDown ? "F:" : "R:") + JSON.stringify(rects);
    if (!force && sig === lastHitSig) return;
    lastHitSig = sig;
    rt.postToHost({ type: "tobi:hit_rects", rects: rects, full: isPointerDown });
  }

  function scheduleHitSync() {
    if (hitTimer) return;
    hitTimer = setTimeout(function () {
      hitTimer = null;
      pushHitRects(false);
    }, 16);
  }

  var proxiedImgCache = {};
  function proxyVirtualMediaInDom() {
    var imgs = document.querySelectorAll ? document.querySelectorAll("img[src]") : [];
    for (var i = 0; i < imgs.length; i += 1) {
      var img = imgs[i];
      var rawSrc = img.getAttribute("src") || "";
      if (!rawSrc || rawSrc.indexOf("data:") === 0 || img.getAttribute("data-tobi-proxied") === rawSrc) continue;
      if (rawSrc.indexOf("/overlay.html/") === -1 && rawSrc.indexOf("/dsh-") === -1) continue;
      img.setAttribute("data-tobi-proxied", rawSrc);
      if (proxiedImgCache[rawSrc]) {
        img.src = proxiedImgCache[rawSrc];
        continue;
      }
      (function (el, url) {
        window.fetch(url)
          .then(function (resp) {
            if (!resp || !resp.ok) return null;
            var ct = (resp.headers && resp.headers.get && resp.headers.get("content-type")) || "image/png";
            return resp.arrayBuffer().then(function (buf) {
              var bytes = new Uint8Array(buf);
              var bin = "";
              for (var j = 0; j < bytes.length; j += 1) bin += String.fromCharCode(bytes[j]);
              var dataUrl = "data:" + ct + ";base64," + btoa(bin);
              proxiedImgCache[url] = dataUrl;
              el.src = dataUrl;
            });
          })
          .catch(function () {});
      })(img, rawSrc);
    }
  }

  if (typeof MutationObserver !== "undefined" && document.body) {
    new MutationObserver(function () {
      proxyVirtualMediaInDom();
      scheduleHitSync();
    }).observe(document.body, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["hidden", "class", "style", "src"],
    });
  }

  function armPointerWatchdog() {
    if (pointerWatchdog) clearTimeout(pointerWatchdog);
    pointerWatchdog = setTimeout(function () {
      pointerWatchdog = null;
      releasePointer();
    }, 3500);
  }

  document.addEventListener("pointerdown", function (ev) {
    // Only primary button drag needs temporary full-stage capture; right-click menus must never lock the host UI
    if (ev && typeof ev.button === "number" && ev.button !== 0) return;
    isPointerDown = true;
    armPointerWatchdog();
    pushHitRects(true);
  }, true);

  function releasePointer() {
    if (pointerWatchdog) {
      clearTimeout(pointerWatchdog);
      pointerWatchdog = null;
    }
    if (!isPointerDown) return;
    isPointerDown = false;
    pushHitRects(true);
    setTimeout(function () { pushHitRects(false); }, 60);
  }
  window.addEventListener("pointermove", function (ev) {
    if (!isPointerDown) return;
    if (ev && typeof ev.buttons === "number" && ev.buttons === 0) {
      releasePointer();
    } else {
      armPointerWatchdog();
    }
  }, true);
  window.addEventListener("pointerup", releasePointer, true);
  window.addEventListener("mouseup", releasePointer, true);
  window.addEventListener("pointercancel", releasePointer, true);
  window.addEventListener("contextmenu", releasePointer, true);
  window.addEventListener("blur", releasePointer);
  window.addEventListener("resize", scheduleHitSync);
  document.addEventListener("transitionend", scheduleHitSync, true);

  rt.postToHost({ type: "tobi:ready" });
  pushHitRects(true);
  rt.refreshSessions();
  setTimeout(syncOverlays, 80);
  setTimeout(syncOverlays, 1200);
  setInterval(syncOverlays, 6000);
  setInterval(rt.refreshSessions, 15000);
})();
