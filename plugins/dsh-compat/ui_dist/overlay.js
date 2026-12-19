/* CSP-compliant sandboxed dsh client.js Virtual-DOM stage (zero inline script, zero eval). */
(function () {
  "use strict";

  // 0. In-memory localStorage / sessionStorage polyfill for opaque-origin sandbox="allow-scripts" iframes.
  function makeMemStorage() {
    var store = Object.create(null);
    return {
      get length() {
        return Object.keys(store).length;
      },
      key: function (i) {
        return Object.keys(store)[i] || null;
      },
      getItem: function (k) {
        return Object.prototype.hasOwnProperty.call(store, String(k)) ? store[String(k)] : null;
      },
      setItem: function (k, v) {
        store[String(k)] = String(v);
      },
      removeItem: function (k) {
        delete store[String(k)];
      },
      clear: function () {
        Object.keys(store).forEach(function (k) {
          delete store[k];
        });
      },
    };
  }
  ["localStorage", "sessionStorage"].forEach(function (prop) {
    try {
      void window[prop];
    } catch (_) {
      try {
        Object.defineProperty(window, prop, {
          value: makeMemStorage(),
          configurable: true,
          enumerable: true,
        });
      } catch (_e2) {}
    }
  });

  var RPC_PREFIX = "ext.tobi-official.dsh-compat.";
  var nextId = 1;
  var pending = {};
  var mountedClients = {}; // source_path -> { sha256, disposers: [], scriptEl }

  function postToHost(payload) {
    if (window.parent && window.parent !== window) {
      window.parent.postMessage(payload, "*");
    }
  }

  function callRpc(method, params, timeoutMs) {
    return new Promise(function (resolve, reject) {
      var id = "ov_" + String(nextId++) + "_" + Math.random().toString(36).slice(2, 6);
      var timer = setTimeout(function () {
        if (!pending[id]) return;
        delete pending[id];
        reject(new Error("RPC timeout: " + method));
      }, timeoutMs || 20000);
      pending[id] = { resolve: resolve, reject: reject, timer: timer };
      postToHost({
        type: "tobi:rpc",
        id: id,
        method: RPC_PREFIX + method,
        params: params || {},
      });
    });
  }

  window.addEventListener("message", function (ev) {
    var d = ev.data;
    if (!d || typeof d !== "object") return;
    if (d.type === "tobi:theme") {
      if (d.tokens && typeof d.tokens === "object") {
        Object.keys(d.tokens).forEach(function (k) {
          if (k.indexOf("--") === 0) {
            document.documentElement.style.setProperty(k, String(d.tokens[k]));
          }
        });
      }
      if (d.theme) {
        document.documentElement.setAttribute("data-theme", String(d.theme));
      }
      return;
    }
    if (d.type === "tobi:rpc:response" && pending[d.id]) {
      var req = pending[d.id];
      delete pending[d.id];
      clearTimeout(req.timer);
      if (d.error) {
        req.reject(new Error(String((d.error && d.error.message) || "RPC failed")));
      } else {
        req.resolve(d.result);
      }
    }
  });

  // 1. Virtual fetch() proxy -> routes relative /api/*, /bcdp/*, /canvas/* calls
  //    through tobi:rpc("http_proxy") to the worker's in-memory ctx.webServer.
  var origFetch = window.fetch ? window.fetch.bind(window) : null;
  window.fetch = async function (input, init) {
    var urlStr = typeof input === "string" ? input : (input && input.url) || "";
    var isRelative = urlStr.indexOf("/") === 0 || urlStr.indexOf("http://127.0.0.1") === 0;
    if (!isRelative) {
      if (origFetch) return origFetch(input, init);
      throw new Error("Blocked external fetch in sandboxed dsh overlay: " + urlStr);
    }
    var path =
      urlStr.indexOf("/") === 0 ? urlStr : new URL(urlStr).pathname + new URL(urlStr).search;
    var method = (init && init.method) || (input && input.method) || "GET";
    var headers = {};
    if (init && init.headers) {
      if (typeof init.headers.forEach === "function") {
        init.headers.forEach(function (v, k) {
          headers[k] = v;
        });
      } else if (typeof init.headers === "object") {
        Object.keys(init.headers).forEach(function (k) {
          headers[k] = String(init.headers[k]);
        });
      }
    }
    var body = "";
    if (init && init.body != null) {
      body = typeof init.body === "string" ? init.body : JSON.stringify(init.body);
    }
    var proxied = await callRpc("http_proxy", {
      method: method,
      path: path,
      headers: headers,
      body: body,
    });
    var respBody = proxied.body || "";
    if (proxied.is_base64 && respBody) {
      var bin = atob(respBody);
      var bytes = new Uint8Array(bin.length);
      for (var i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
      return new Response(bytes, { status: proxied.status || 200, headers: proxied.headers || {} });
    }
    return new Response(respBody, { status: proxied.status || 200, headers: proxied.headers || {} });
  };

  // 2. Non-crashing EventSource shim under CSP connect-src 'none'
  window.EventSource = function VirtualEventSource(url) {
    this.url = url;
    this.readyState = 1;
    this._listeners = {};
    this.addEventListener = function (ev, fn) {
      (this._listeners[ev] = this._listeners[ev] || []).push(fn);
    };
    this.removeEventListener = function () {};
    this.close = function () {
      this.readyState = 2;
    };
  };

  // 3. Minimal virtual require() + window.__ModuleLoader__ for dsh client.js bundles
  var reactStub = {
    createElement: function () {
      return null;
    },
    Fragment: Symbol("Fragment"),
    useState: function (v) {
      return [typeof v === "function" ? v() : v, function () {}];
    },
    useEffect: function () {},
    useMemo: function (fn) {
      return fn();
    },
    useCallback: function (fn) {
      return fn;
    },
    useRef: function (v) {
      return { current: v };
    },
  };
  var jsxStub = {
    jsx: reactStub.createElement,
    jsxs: reactStub.createElement,
    Fragment: reactStub.Fragment,
  };

  function virtualRequire(spec) {
    if (spec === "react") return reactStub;
    if (spec === "react/jsx-runtime" || spec === "react/jsx-dev-runtime") return jsxStub;
    return {};
  }

  var lastLoadedModule = null;
  window.__ModuleLoader__ = {
    load: function (desc) {
      if (desc && typeof desc.factory === "function") {
        lastLoadedModule = desc.factory(virtualRequire);
        return lastLoadedModule;
      }
      return {};
    },
  };

  function createVirtualClientContext(disposers) {
    var ctx = {
      get: function () {
        // Return undefined for betterSidebar so floating-watch overlays mount natively!
        return undefined;
      },
      inject: function () {
        return ctx;
      },
      effect: function (fn) {
        if (typeof fn === "function") {
          var cleanup = fn();
          if (typeof cleanup === "function") disposers.push(cleanup);
        }
        return function () {};
      },
      on: function () {
        return function () {};
      },
      logger: {
        info: function () {},
        warn: function () {},
        error: function () {},
        debug: function () {},
      },
    };
    return ctx;
  }

  function loadExternalScript(src) {
    return new Promise(function (resolve, reject) {
      var el = document.createElement("script");
      el.src = src;
      el.async = true;
      el.onload = function () {
        resolve(el);
      };
      el.onerror = function () {
        reject(new Error("Failed to load staged client script: " + src));
      };
      document.head.appendChild(el);
    });
  }

  function unmountClient(sourcePath) {
    var rec = mountedClients[sourcePath];
    if (!rec) return;
    delete mountedClients[sourcePath];
    for (var i = rec.disposers.length - 1; i >= 0; i -= 1) {
      try {
        rec.disposers[i]();
      } catch (_) {}
    }
    if (rec.scriptEl && rec.scriptEl.parentNode) {
      rec.scriptEl.parentNode.removeChild(rec.scriptEl);
    }
  }

  async function mountClientEntry(entry) {
    var key = entry.source_path;
    if (!entry.staged_url) return;
    if (mountedClients[key] && mountedClients[key].sha256 === entry.sha256) return;
    unmountClient(key);
    lastLoadedModule = null;
    var disposers = [];
    try {
      var scriptEl = await loadExternalScript(entry.staged_url);
      var mod = lastLoadedModule;
      if (mod && typeof mod.apply === "function") {
        await mod.apply(createVirtualClientContext(disposers));
        mountedClients[key] = { sha256: entry.sha256, disposers: disposers, scriptEl: scriptEl };
      }
    } catch (err) {
      postToHost({
        type: "tobi:notify",
        level: "warn",
        message: "dsh overlay mount failed (" + entry.name + "): " + (err && err.message ? err.message : String(err)),
      });
    }
  }

  async function syncOverlays() {
    try {
      var res = await callRpc("client_entries", {});
      var entries = (res && res.entries) || [];
      var activeKeys = {};
      for (var i = 0; i < entries.length; i += 1) {
        activeKeys[entries[i].source_path] = true;
        await mountClientEntry(entries[i]);
      }
      Object.keys(mountedClients).forEach(function (k) {
        if (!activeKeys[k]) unmountClient(k);
      });
      scheduleResizeCheck();
    } catch (_) {
      // keep polling quietly
    }
  }

  // 4. Dynamic sandboxed overlay auto-sizing (posts clamped tobi:resize to Tobi Desktop)
  var lastSentW = -1;
  var lastSentH = -1;
  var shrinkTimer = null;
  var userPanelW = 408;
  var userPanelH = null; // null = auto height (~320px default)
  var isUserResizing = false;

  function sendSize(w, h, delayShrink) {
    w = Math.round(w);
    h = Math.round(h);
    if (Math.abs(w - lastSentW) <= 1 && Math.abs(h - lastSentH) <= 1) return;
    if (shrinkTimer) {
      clearTimeout(shrinkTimer);
      shrinkTimer = null;
    }
    var isShrinking = lastSentW > 0 && (w < lastSentW || h < lastSentH);
    if (delayShrink && isShrinking && !isUserResizing) {
      shrinkTimer = setTimeout(function () {
        shrinkTimer = null;
        lastSentW = w;
        lastSentH = h;
        postToHost({ type: "tobi:resize", width: w, height: h });
      }, 280);
      return;
    }
    lastSentW = w;
    lastSentH = h;
    postToHost({ type: "tobi:resize", width: w, height: h });
  }

  function isElVisible(el) {
    if (!el || el.hidden) return false;
    var st = window.getComputedStyle(el);
    if (!st || st.display === "none" || st.visibility === "hidden") return false;
    return true;
  }

  function computeDesiredSize() {
    var fab = document.getElementById("dsh-ego-fab");
    var panel = document.getElementById("dsh-ego-panel");
    if (fab || panel) {
      var panelOpen =
        panel &&
        isElVisible(panel) &&
        (panel.classList.contains("dsh-ego-panel-open") || !panel.hidden);
      if (panelOpen) {
        var hasDrawer = panel.classList.contains("open-drawer");
        var targetPanelW = hasDrawer ? Math.max(640, userPanelW) : userPanelW;
        if (panel.style.width !== targetPanelW + "px") {
          panel.style.width = targetPanelW + "px";
        }
        if (userPanelH !== null) {
          if (panel.style.height !== userPanelH + "px") {
            panel.style.height = userPanelH + "px";
            panel.style.maxHeight = "none";
          }
        }
        var targetPanelH = userPanelH !== null ? userPanelH : Math.max(hasDrawer ? 360 : 320, panel.offsetHeight || 320);
        return { width: targetPanelW + 64, height: Math.max(460, targetPanelH + 128) };
      }
      if (fab && isElVisible(fab)) {
        return { width: 96, height: 96 };
      }
    }

    // Generic fallback for any other mounted dsh client.js floating widgets
    var maxW = 0;
    var maxH = 0;
    var children = document.body ? document.body.children : [];
    for (var i = 0; i < children.length; i += 1) {
      var el = children[i];
      if (el.tagName === "SCRIPT" || el.tagName === "STYLE" || !isElVisible(el)) continue;
      var rect = el.getBoundingClientRect();
      if (rect.width <= 1 && rect.height <= 1) continue;
      maxW = Math.max(maxW, Math.ceil(rect.width) + 48);
      maxH = Math.max(maxH, Math.ceil(rect.height) + 48);
    }
    if (maxW === 0 || maxH === 0) return { width: 0, height: 0 };
    return { width: Math.min(920, maxW), height: Math.min(760, maxH) };
  }

  var resizeRaf = null;
  function scheduleResizeCheck() {
    if (isUserResizing || resizeRaf) return;
    resizeRaf = requestAnimationFrame(function () {
      resizeRaf = null;
      if (isUserResizing) return;
      var next = computeDesiredSize();
      sendSize(next.width, next.height, true);
    });
  }

  if (typeof MutationObserver !== "undefined" && document.body) {
    new MutationObserver(scheduleResizeCheck).observe(document.body, {
      childList: true,
      subtree: true,
      attributes: true,
      // Observe hidden/class only (never style) to prevent resize->clampPanelSize->observer flash loops
      attributeFilter: ["hidden", "class"],
    });
  }
  document.addEventListener("click", function () {
    setTimeout(scheduleResizeCheck, 20);
  });

  // 5. Sandboxed drag & resize bridge:
  //    - Dragging #dsh-ego-head / #dsh-ego-fab forwards screenX/screenY deltas via tobi:move.
  //    - Dragging .dsh-ego-panel-resize-* resizes both the panel and the overlay iframe via tobi:resize
  //      without hitting the iframe's innerWidth/innerHeight clamp wall.
  var dragState = null;
  var resizeState = null;
  document.addEventListener(
    "pointerdown",
    function (ev) {
      if (ev.button !== 0) return;
      var target = ev.target;
      if (!target || typeof target.closest !== "function") return;

      // 5a. Panel resize grips (corner / right / bottom)
      var grip = target.closest(".dsh-ego-panel-resize");
      if (grip) {
        var panel = document.getElementById("dsh-ego-panel");
        if (!panel) return;
        var horiz =
          grip.classList.contains("dsh-ego-panel-resize-right") ||
          grip.classList.contains("dsh-ego-panel-resize-corner");
        var vert =
          grip.classList.contains("dsh-ego-panel-resize-bottom") ||
          grip.classList.contains("dsh-ego-panel-resize-corner");
        isUserResizing = true;
        resizeState = {
          pointerId: ev.pointerId,
          startX: ev.screenX,
          startY: ev.screenY,
          baseW: panel.offsetWidth || userPanelW,
          baseH: panel.offsetHeight || userPanelH || 320,
          horiz: horiz,
          vert: vert,
          grip: grip,
          panel: panel,
        };
        try {
          grip.setPointerCapture(ev.pointerId);
        } catch (_) {}
        grip.classList.add("dsh-ego-dragging");
        ev.preventDefault();
        ev.stopImmediatePropagation();
        return;
      }

      // 5b. Panel title-bar / FAB drag handles
      if (target.closest("button, a, input, textarea, select")) return;
      var handle = target.closest("#dsh-ego-head, #dsh-ego-fab, [data-dsh-drag-handle]");
      if (!handle) return;
      dragState = {
        pointerId: ev.pointerId,
        lastX: ev.screenX,
        lastY: ev.screenY,
        moved: 0,
        handle: handle,
      };
      try {
        handle.setPointerCapture(ev.pointerId);
      } catch (_) {}
    },
    true,
  );

  window.addEventListener(
    "pointermove",
    function (ev) {
      if (resizeState && ev.pointerId === resizeState.pointerId) {
        var rdx = ev.screenX - resizeState.startX;
        var rdy = ev.screenY - resizeState.startY;
        var minW = resizeState.panel.classList.contains("open-drawer") ? 520 : 340;
        var nextW = resizeState.horiz
          ? Math.max(minW, Math.min(880, Math.round(resizeState.baseW + rdx)))
          : resizeState.baseW;
        var nextH = resizeState.vert
          ? Math.max(240, Math.min(680, Math.round(resizeState.baseH + rdy)))
          : resizeState.baseH;
        userPanelW = nextW;
        userPanelH = nextH;
        resizeState.panel.style.width = nextW + "px";
        resizeState.panel.style.height = nextH + "px";
        resizeState.panel.style.maxHeight = "none";
        sendSize(nextW + 64, Math.max(460, nextH + 128), false);
        ev.preventDefault();
        ev.stopImmediatePropagation();
        return;
      }
      if (!dragState || ev.pointerId !== dragState.pointerId) return;
      var dx = ev.screenX - dragState.lastX;
      var dy = ev.screenY - dragState.lastY;
      if (dx === 0 && dy === 0) return;
      dragState.lastX = ev.screenX;
      dragState.lastY = ev.screenY;
      dragState.moved += Math.abs(dx) + Math.abs(dy);
      postToHost({ type: "tobi:move", dx: dx, dy: dy });
    },
    true,
  );

  function finishDrag(ev) {
    if (resizeState && (!ev || ev.pointerId === undefined || ev.pointerId === resizeState.pointerId)) {
      resizeState.grip.classList.remove("dsh-ego-dragging");
      try {
        resizeState.grip.releasePointerCapture(resizeState.pointerId);
      } catch (_) {}
      resizeState = null;
      isUserResizing = false;
      return;
    }
    if (!dragState || (ev && ev.pointerId !== undefined && ev.pointerId !== dragState.pointerId)) {
      return;
    }
    var wasDragged = dragState.moved >= 5;
    try {
      dragState.handle.releasePointerCapture(dragState.pointerId);
    } catch (_) {}
    dragState = null;
    if (wasDragged) {
      var swallowClick = function (clickEv) {
        clickEv.stopPropagation();
        clickEv.preventDefault();
      };
      window.addEventListener("click", swallowClick, true);
      setTimeout(function () {
        window.removeEventListener("click", swallowClick, true);
      }, 60);
    }
  }
  window.addEventListener("pointerup", finishDrag, true);
  window.addEventListener("pointercancel", finishDrag, true);

  postToHost({ type: "tobi:ready" });
  sendSize(0, 0, false);
  syncOverlays();
  setInterval(syncOverlays, 6000);
})();
