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
  var failedClients = {}; // source_path -> sha256 (avoid spamming notify every 6s)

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
    // Strip Tobi's /plugin-ui/<token>/<pub>/<name>/<view>/overlay.html prefix if a plugin
    // derives routes from document.baseURI (e.g. dsh-pet's mountPrefixOf(document.baseURI)).
    path = path.replace(/^\/plugin-ui\/[^/]+\/[^/]+\/[^/]+\/[^/]+\/[^/?#]+/, "");
    if (!path || path.charAt(0) !== "/") path = "/" + path;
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

  // 1b. Virtual navigator.sendBeacon() proxy -> routes through window.fetch() so
  //     lifecycle beacons like /page-visible work cleanly under CSP connect-src 'none'.
  var virtualSendBeacon = function (url, data) {
    var body = "";
    if (typeof data === "string") {
      body = data;
    } else if (data && typeof Blob !== "undefined" && data instanceof Blob) {
      data.text().then(function (txt) {
        window.fetch(String(url), { method: "POST", body: txt }).catch(function () {});
      }).catch(function () {});
      return true;
    } else if (data != null) {
      try {
        body = JSON.stringify(data);
      } catch (_) {
        body = String(data);
      }
    }
    window.fetch(String(url), { method: "POST", body: body }).catch(function () {});
    return true;
  };
  if (typeof Navigator !== "undefined" && Navigator.prototype) {
    try {
      Object.defineProperty(Navigator.prototype, "sendBeacon", {
        value: virtualSendBeacon,
        configurable: true,
        writable: true,
      });
    } catch (_) {}
  }
  if (typeof navigator !== "undefined") {
    try {
      Object.defineProperty(navigator, "sendBeacon", {
        value: virtualSendBeacon,
        configurable: true,
        writable: true,
      });
    } catch (_) {}
  }

  // 2. Non-crashing EventSource & WebSocket shims under CSP connect-src 'none'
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
  window.WebSocket = function VirtualWebSocket(url) {
    this.url = url;
    this.readyState = 3; // CLOSED
    this.send = function () {};
    this.close = function () {};
    this.addEventListener = function () {};
    this.removeEventListener = function () {};
  };
  window.WebSocket.CONNECTING = 0;
  window.WebSocket.OPEN = 1;
  window.WebSocket.CLOSING = 2;
  window.WebSocket.CLOSED = 3;

  // 3. Real Preact-backed virtual require() + window.__ModuleLoader__ for dsh client.js bundles
  var reactImpl = window.preactCompat || {
    createElement: function () {
      return null;
    },
    Fragment: Symbol("Fragment"),
    render: function () {},
    createPortal: function (v) {
      return v;
    },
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
  var jsxImpl = window.jsxRuntime || {
    jsx: reactImpl.createElement,
    jsxs: reactImpl.createElement,
    Fragment: reactImpl.Fragment,
  };
  var reactDomImpl = {
    render: reactImpl.render,
    createPortal: reactImpl.createPortal || function (v) { return v; },
    flushSync: function (fn) {
      return typeof fn === "function" ? fn() : undefined;
    },
  };
  var reactDomClientImpl = {
    createRoot: function (container) {
      return {
        render: function (vnode) {
          if (reactImpl.render) reactImpl.render(vnode, container);
        },
        unmount: function () {
          if (reactImpl.render) reactImpl.render(null, container);
        },
      };
    },
  };

  function virtualRequire(spec) {
    if (spec === "react") return reactImpl;
    if (spec === "react/jsx-runtime" || spec === "react/jsx-dev-runtime") return jsxImpl;
    if (spec === "react-dom") return reactDomImpl;
    if (spec === "react-dom/client") return reactDomClientImpl;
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
    var localeDicts = {};
    var services = {};
    var slotHosts = [];

    function mountOverlayComponent(Comp) {
      if (typeof Comp !== "function") return function () {};
      var host = document.createElement("div");
      host.setAttribute("data-dsh-slot", "shell.overlay");
      document.body.appendChild(host);
      slotHosts.push(host);
      try {
        if (window.preact && typeof window.preact.render === "function") {
          window.preact.render(reactImpl.createElement(Comp, null), host);
        } else {
          Comp({});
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

    var ctx = {
      get: function (name) {
        if (name && Object.prototype.hasOwnProperty.call(services, name)) return services[name];
        // Return undefined for betterSidebar so floating-watch overlays mount natively!
        return undefined;
      },
      provide: function (name, value) {
        if (name) services[name] = value;
        return function () {
          if (name) delete services[name];
        };
      },
      inject: function () {
        return ctx;
      },
      locale: {
        register: function (ns, dicts) {
          localeDicts[ns] = dicts || {};
          return function () {
            delete localeDicts[ns];
          };
        },
        bind: function (ns) {
          return function (key) {
            var d = localeDicts[ns] || {};
            var zh = d["zh-CN"] || d.zh || {};
            var en = d["en-US"] || d.en || {};
            return (zh && zh[key]) || (en && en[key]) || String(key || "");
          };
        },
      },
      slots: {
        inject: function (_slotName, genFn) {
          if (typeof genFn === "function") {
            try {
              var iter = genFn();
              if (iter && typeof iter.next === "function") {
                while (!iter.next().done) {}
              }
            } catch (_) {}
          }
          return function () {};
        },
        register: function (meta, Comp) {
          if (meta && meta.name === "shell.overlay" && typeof Comp === "function") {
            return mountOverlayComponent(Comp);
          }
          return function () {};
        },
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
    if (failedClients[key] && failedClients[key] === entry.sha256) return;
    unmountClient(key);
    lastLoadedModule = null;
    var disposers = [];
    try {
      var scriptEl = await loadExternalScript(entry.staged_url);
      var mod = lastLoadedModule;
      if (mod && typeof mod.apply === "function") {
        await mod.apply(createVirtualClientContext(disposers));
        mountedClients[key] = { sha256: entry.sha256, disposers: disposers, scriptEl: scriptEl };
        delete failedClients[key];
      }
    } catch (err) {
      failedClients[key] = entry.sha256;
      // Optional ./client bundles (e.g. DSH settings-page panels) may reference host-only
      // services outside the overlay stage; log quietly instead of alarming the user.
      if (typeof console !== "undefined" && console.warn) {
        console.warn("[dsh-compat] optional client overlay skipped (" + entry.name + "):", err);
      }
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
      Object.keys(failedClients).forEach(function (k) {
        if (!activeKeys[k]) delete failedClients[k];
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

  // Rewrite virtual webServer <img src="/plugin-ui/.../overlay.html/..."> URLs to data: URLs
  // via window.fetch() -> http_proxy so plugin-served images render under Tobi's strict CSP.
  var proxiedImgCache = {};
  function proxyVirtualMediaInDom() {
    var imgs = document.querySelectorAll ? document.querySelectorAll("img[src]") : [];
    for (var i = 0; i < imgs.length; i += 1) {
      var img = imgs[i];
      var rawSrc = img.getAttribute("src") || "";
      if (!rawSrc || rawSrc.indexOf("data:") === 0 || img.getAttribute("data-tobi-proxied") === rawSrc) {
        continue;
      }
      if (rawSrc.indexOf("/overlay.html/") === -1 && rawSrc.indexOf("/dsh-") === -1) {
        continue;
      }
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
