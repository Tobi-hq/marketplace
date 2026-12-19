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
      pushHitRects(true);
      setTimeout(function () {
        pushHitRects(false);
      }, 100);
    } catch (_) {
      // keep polling quietly
    }
  }

  // 4. Full-viewport click-through hit-region bridge (tobi:hit_rects)
  //    The sandboxed iframe spans 100vw x 100vh so dsh client.js plugins get native
  //    independent drag, detach, resize, and drawer layout with zero iframe resize flash,
  //    while Tobi Desktop clips pointer hit-testing strictly to visible widget rects via
  //    CSS clip-path: path(...), passing all other clicks straight through to Tobi Desktop.
  var isPointerDown = false;
  var lastHitSig = "";
  var hitTimer = null;
  var SHADOW_PAD = 36;

  function collectVisibleHitRects() {
    var rects = [];
    var children = document.body ? document.body.children : [];
    var vw = window.innerWidth || 0;
    var vh = window.innerHeight || 0;
    for (var i = 0; i < children.length; i += 1) {
      var el = children[i];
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
      if (w > 0 && h > 0) {
        rects.push({ x: x, y: y, w: w, h: h });
      }
    }
    return rects;
  }

  function pushHitRects(force) {
    var rects = isPointerDown ? [] : collectVisibleHitRects();
    var sig = (isPointerDown ? "F:" : "R:") + JSON.stringify(rects);
    if (!force && sig === lastHitSig) return;
    lastHitSig = sig;
    postToHost({ type: "tobi:hit_rects", rects: rects, full: isPointerDown });
  }

  // Use setTimeout (never requestAnimationFrame) because Chromium throttles rAF inside
  // opaque-origin sandboxed iframes while clip-path is empty (0 visible pixels).
  function scheduleHitSync() {
    if (hitTimer) return;
    hitTimer = setTimeout(function () {
      hitTimer = null;
      pushHitRects(false);
    }, 16);
  }

  if (typeof MutationObserver !== "undefined" && document.body) {
    new MutationObserver(scheduleHitSync).observe(document.body, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["hidden", "class", "style"],
    });
  }

  document.addEventListener(
    "pointerdown",
    function () {
      isPointerDown = true;
      pushHitRects(true);
    },
    true,
  );

  function releasePointer() {
    if (!isPointerDown) return;
    isPointerDown = false;
    pushHitRects(true);
    setTimeout(function () {
      pushHitRects(false);
    }, 60);
  }
  window.addEventListener("pointerup", releasePointer, true);
  window.addEventListener("pointercancel", releasePointer, true);
  window.addEventListener("blur", releasePointer);
  window.addEventListener("resize", scheduleHitSync);
  document.addEventListener("transitionend", scheduleHitSync, true);

  postToHost({ type: "tobi:ready" });
  // Promote overlay iframe to full-viewport stage immediately before mounting client.js
  // so plugins initialize against real window.innerWidth / window.innerHeight.
  pushHitRects(true);
  setTimeout(function () {
    syncOverlays();
  }, 80);
  setInterval(syncOverlays, 6000);
})();
