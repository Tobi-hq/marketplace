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

  function mountOverlaySlotComponent(Comp, disposers, meta) {
    if (typeof Comp !== "function") return function () {};
    var host = document.createElement("div");
    host.setAttribute("data-dsh-slot", "shell.overlay");
    document.body.appendChild(host);
    var injectedProps = { scope: defaultScope };
    if (meta && typeof meta.inject === "function") {
      try {
        var extra = meta.inject();
        if (extra && typeof extra === "object") {
          Object.keys(extra).forEach(function (k) { injectedProps[k] = extra[k]; });
        }
      } catch (_) {}
    }
    try {
      if (window.preact && typeof window.preact.render === "function") {
        window.preact.render(rt.reactImpl.createElement(Comp, injectedProps), host);
      } else {
        Comp(injectedProps);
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
              return mountOverlaySlotComponent(Comp, disp, meta);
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

  var mountedTapAssets = {};

  async function mountTapAsset(asset) {
    if (!asset || !asset.path || asset.path.indexOf("/") !== 0 || asset.path.indexOf("//") === 0) return;
    var key = String(asset.plugin_id || "") + "::" + String(asset.kind || "script") + "::" + String(asset.path);
    if (mountedTapAssets[key]) return;
    mountedTapAssets[key] = { loading: true };
    try {
      if (asset.kind === "style") {
        var resp = await window.fetch(asset.path, { cache: "no-store" });
        if (!resp || !resp.ok) {
          delete mountedTapAssets[key];
          return;
        }
        var cssText = await resp.text();
        if (!cssText) {
          delete mountedTapAssets[key];
          return;
        }
        var styleEl = document.createElement("style");
        styleEl.setAttribute("data-dsh-tap-asset", key);
        styleEl.textContent = cssText;
        document.head.appendChild(styleEl);
        mountedTapAssets[key] = { el: styleEl };
      } else if (asset.staged_url) {
        var scriptEl = await rt.loadExternalScript(asset.staged_url);
        mountedTapAssets[key] = { el: scriptEl };
      } else {
        delete mountedTapAssets[key];
      }
    } catch (err) {
      delete mountedTapAssets[key];
      if (typeof console !== "undefined" && console.warn) {
        console.warn("[dsh-compat] sandboxed tapIndex asset skipped (" + asset.path + "):", err);
      }
    }
  }

  async function syncOverlays() {
    try {
      var res = await rt.callPluginRpc("client_entries", {});
      var entries = (res && res.entries) || [];
      var tapAssets = (res && res.tap_assets) || [];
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
      var activeTapKeys = {};
      for (var t = 0; t < tapAssets.length; t += 1) {
        var tk = String(tapAssets[t].plugin_id || "") + "::" + String(tapAssets[t].kind || "script") + "::" + String(tapAssets[t].path || "");
        activeTapKeys[tk] = true;
        await mountTapAsset(tapAssets[t]);
      }
      Object.keys(mountedTapAssets).forEach(function (k) {
        if (!activeTapKeys[k]) {
          var rec = mountedTapAssets[k];
          if (rec && rec.el && rec.el.parentNode) {
            try { rec.el.parentNode.removeChild(rec.el); } catch (_) {}
          }
          delete mountedTapAssets[k];
        }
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
  var lingerTimer = null;
  var SHADOW_PAD = 36;
  var LINGER_MS = 70;
  var animatingEls = typeof WeakSet !== "undefined" ? new WeakSet() : null;
  var trackedRects = typeof Map !== "undefined" ? new Map() : null;

  function scheduleLingerSync(delayMs) {
    var wait = Math.max(16, delayMs || LINGER_MS);
    if (lingerTimer) clearTimeout(lingerTimer);
    lingerTimer = setTimeout(function () {
      lingerTimer = null;
      pushHitRects(false);
    }, wait);
  }

  function hasActiveTransition(st) {
    if (!st || !st.transitionDuration) return false;
    var parts = String(st.transitionDuration).split(",");
    for (var i = 0; i < parts.length; i += 1) {
      if (parseFloat(parts[i]) > 0) return true;
    }
    return false;
  }

  function collectVisibleHitRects() {
    var rects = [];
    var vw = window.innerWidth || 0;
    var vh = window.innerHeight || 0;
    var now = Date.now();
    var seenThisPass = typeof Set !== "undefined" ? new Set() : null;

    function addRect(x, y, w, h) {
      if (w <= 0 || h <= 0) return;
      var r2 = x + w;
      var b2 = y + h;
      // Skip if already completely covered by an existing rect (prevents child elements
      // inside open panels like CDP Browser from exhausting the 32-rect host limit).
      for (var i = 0; i < rects.length; i += 1) {
        var existing = rects[i];
        if (x >= existing.x && y >= existing.y && r2 <= existing.x + existing.w && b2 <= existing.y + existing.h) {
          return;
        }
      }
      // Drop any previously added smaller rects completely covered by this larger rect.
      for (var j = rects.length - 1; j >= 0; j -= 1) {
        var prev = rects[j];
        if (prev.x >= x && prev.y >= y && prev.x + prev.w <= r2 && prev.y + prev.h <= b2) {
          rects.splice(j, 1);
        }
      }
      rects.push({ x: x, y: y, w: w, h: h });
    }

    function holdFadingRect(el, stillAnimated) {
      if (!trackedRects) return;
      var rec = trackedRects.get(el);
      if (!rec) return;
      if (!rec.holdUntil && (stillAnimated || rec.wasAnimated)) {
        rec.holdUntil = now + LINGER_MS;
      }
      if (rec.holdUntil && rec.holdUntil > now) {
        if (seenThisPass) seenThisPass.add(el);
        addRect(rec.rect.x, rec.rect.y, rec.rect.w, rec.rect.h);
        scheduleLingerSync(rec.holdUntil - now + 10);
      }
    }

    function visit(parent, depth) {
      if (!parent || !parent.children || depth > 12) return;
      for (var c = 0; c < parent.children.length; c += 1) {
        var el = parent.children[c];
        if (!el || el.tagName === "SCRIPT" || el.tagName === "STYLE") continue;
        var st = window.getComputedStyle(el);
        var rect = el.getBoundingClientRect();
        var isHidden = el.hidden || !st || st.display === "none" || st.visibility === "hidden";
        var isSlotWrapper = el.hasAttribute && el.hasAttribute("data-dsh-slot");
        var isPassThrough = st && st.pointerEvents === "none";
        var isZeroBox = rect.width <= 4 || rect.height <= 4;
        var isFullViewport = vw > 0 && vh > 0 && rect.width >= vw * 0.85 && rect.height >= vh * 0.85;
        var hasVisibleChrome =
          st &&
          ((st.backgroundColor && st.backgroundColor !== "rgba(0, 0, 0, 0)" && st.backgroundColor !== "transparent") ||
            (st.boxShadow && st.boxShadow !== "none") ||
            (parseFloat(st.borderTopWidth || "0") > 0) ||
            el.tagName === "IMG" ||
            el.tagName === "VIDEO" ||
            el.tagName === "CANVAS" ||
            el.tagName === "SVG");

        var isAnimName = Boolean(st && st.animationName && st.animationName !== "none");
        var isTrackedAnim = Boolean(animatingEls && animatingEls.has(el));
        var isAnimatedOrTrans = isAnimName || isTrackedAnim || hasActiveTransition(st);

        if (isHidden) {
          holdFadingRect(el, isAnimatedOrTrans);
          continue;
        }

        // Never turn a full-viewport backdrop, slot wrapper, zero-size wrapper, or
        // transparent pointer-events:none stage into a hit rect; drill into children.
        // Keep small visible pointer-events:none elements (like pet speech bubbles)
        // in the clip-path so they are not visually cropped!
        if (isSlotWrapper || isZeroBox || isFullViewport || (isPassThrough && !hasVisibleChrome)) {
          visit(el, depth + 1);
          continue;
        }
        if (parseFloat(st.opacity || "1") <= 0.02) {
          holdFadingRect(el, isAnimatedOrTrans);
          continue;
        }

        var hasShadow = Boolean(st.boxShadow && st.boxShadow !== "none");
        var hasFilter = Boolean(st.filter && st.filter !== "none");
        var pad = (hasShadow || hasFilter || isAnimName || isTrackedAnim) ? 42 : 4;
        var x = Math.max(0, Math.floor(rect.left - pad));
        var y = Math.max(0, Math.floor(rect.top - pad));
        var right = Math.min(vw > 0 ? vw : rect.right + pad, Math.ceil(rect.right + pad));
        var bottom = Math.min(vh > 0 ? vh : rect.bottom + pad, Math.ceil(rect.bottom + pad));
        var box = { x: x, y: y, w: right - x, h: bottom - y };
        if (trackedRects) {
          trackedRects.set(el, {
            rect: box,
            lastSeenAt: now,
            holdUntil: 0,
            wasAnimated: isAnimatedOrTrans,
          });
          if (seenThisPass) seenThisPass.add(el);
        }
        addRect(box.x, box.y, box.w, box.h);
        // Also visit children in case a visible widget has overflow/absolute children (e.g. speech bubble above pet)
        if (el.children && el.children.length > 0 && depth < 6) {
          visit(el, depth + 1);
        }
      }
    }

    visit(document.body, 0);

    // Keep rects briefly for recently animated elements that were detached from DOM
    if (trackedRects) {
      trackedRects.forEach(function (rec, el) {
        if (seenThisPass && seenThisPass.has(el)) return;
        if (!rec.holdUntil && rec.wasAnimated && now - rec.lastSeenAt < 300) {
          rec.holdUntil = now + LINGER_MS;
        }
        if (rec.holdUntil && rec.holdUntil > now) {
          addRect(rec.rect.x, rec.rect.y, rec.rect.w, rec.rect.h);
          scheduleLingerSync(rec.holdUntil - now + 10);
        } else if (now - rec.lastSeenAt > 2000) {
          trackedRects.delete(el);
        }
      });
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
      if (!rawSrc || rawSrc.indexOf("data:") === 0 || rawSrc.indexOf("blob:") === 0 || img.getAttribute("data-tobi-proxied") === rawSrc) continue;
      if (rawSrc.indexOf("/overlay.html/") === -1 && rawSrc.indexOf("dsh-") === -1) continue;
      img.setAttribute("data-tobi-proxied", rawSrc);
      if (proxiedImgCache[rawSrc]) {
        img.src = proxiedImgCache[rawSrc];
        continue;
      }
      var fetchPath = rawSrc;
      if (!/^https?:\/\//i.test(fetchPath) && fetchPath.charAt(0) !== "/") {
        fetchPath = "/" + fetchPath.replace(/^\.\//, "");
      }
      (function (el, cacheKey, url) {
        window.fetch(url)
          .then(function (resp) {
            if (!resp || !resp.ok) return null;
            return resp.blob().then(function (blob) {
              if (!blob || !blob.size) return;
              var burl = URL.createObjectURL(blob);
              proxiedImgCache[cacheKey] = burl;
              el.src = burl;
            });
          })
          .catch(function () {});
      })(img, rawSrc, fetchPath);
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
  function onMotionStart(ev) {
    var target = ev && ev.target;
    if (animatingEls && target && target.nodeType === 1) {
      animatingEls.add(target);
    }
    scheduleHitSync();
  }

  function onMotionEnd(ev) {
    var target = ev && ev.target;
    if (target && target.nodeType === 1) {
      if (animatingEls) animatingEls.delete(target);
      if (trackedRects && trackedRects.has(target)) {
        var rec = trackedRects.get(target);
        rec.holdUntil = Math.max(rec.holdUntil || 0, Date.now() + LINGER_MS);
        scheduleLingerSync(LINGER_MS + 10);
      }
    }
    scheduleHitSync();
  }

  window.addEventListener("resize", scheduleHitSync);
  document.addEventListener("animationstart", onMotionStart, true);
  document.addEventListener("animationend", onMotionEnd, true);
  document.addEventListener("animationcancel", onMotionEnd, true);
  document.addEventListener("transitionstart", onMotionStart, true);
  document.addEventListener("transitionend", onMotionEnd, true);
  document.addEventListener("transitioncancel", onMotionEnd, true);

  rt.postToHost({ type: "tobi:ready" });
  pushHitRects(true);
  rt.refreshSessions();
  setTimeout(syncOverlays, 80);
  setTimeout(syncOverlays, 1200);
  setInterval(syncOverlays, 6000);
  setInterval(rt.refreshSessions, 15000);
  // Keep clip-path hit_rects synced even when widgets move via CSS/WAAPI animations without DOM mutations
  setInterval(function () { pushHitRects(false); }, 250);
})();
