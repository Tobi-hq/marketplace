/* Shared sandboxed client runtime for Tobi dsh-compat (Wine layer).
 * Bridges:
 *   - In-memory localStorage/sessionStorage (opaque sandbox="allow-scripts" origin)
 *   - tobi:rpc (dsh-compat namespace + permission-gated read-only thread.list)
 *   - tobi:shortcut:register / unregister / triggered (core-conflict-protected keybindings)
 *   - tobi:navigate_thread (uiWorkspace.openSession)
 *   - tobi:composer:insert (draft-only composer.insert / attachments)
 *   - Virtual fetch() / navigator.sendBeacon() -> http_proxy (under CSP connect-src 'none')
 *   - Preact-backed virtual require("react" | "react/jsx-runtime" | "react-dom" | "react-dom/client")
 *   - Cordis-compatible client ctx (locale, provide, slots, sidebarRightTabs, shortcuts, sessions, uiWorkspace, composer)
 */
(function () {
  "use strict";

  // 1. In-memory storage polyfill for opaque-origin sandboxed iframes
  function makeMemStorage() {
    var store = Object.create(null);
    return {
      get length() { return Object.keys(store).length; },
      key: function (i) { return Object.keys(store)[i] || null; },
      getItem: function (k) { return Object.prototype.hasOwnProperty.call(store, String(k)) ? store[String(k)] : null; },
      setItem: function (k, v) { store[String(k)] = String(v); },
      removeItem: function (k) { delete store[String(k)]; },
      clear: function () { Object.keys(store).forEach(function (k) { delete store[k]; }); },
    };
  }
  ["localStorage", "sessionStorage"].forEach(function (prop) {
    try {
      void window[prop];
    } catch (_) {
      try {
        Object.defineProperty(window, prop, { value: makeMemStorage(), configurable: true, enumerable: true });
      } catch (_e2) {}
    }
  });

  var RPC_PREFIX = "ext.tobi-official.dsh-compat.";
  var nextId = 1;
  var pending = {};
  var shortcutHandlers = {}; // id -> fn
  var sessionCache = { byId: {}, items: [], listeners: [] };

  function postToHost(payload) {
    if (window.parent && window.parent !== window) {
      window.parent.postMessage(payload, "*");
    }
  }

  function callRawRpc(method, params, timeoutMs) {
    return new Promise(function (resolve, reject) {
      var id = "dshc_" + String(nextId++) + "_" + Math.random().toString(36).slice(2, 6);
      var timer = setTimeout(function () {
        if (!pending[id]) return;
        delete pending[id];
        reject(new Error("RPC timeout: " + method));
      }, timeoutMs || 20000);
      pending[id] = { resolve: resolve, reject: reject, timer: timer };
      postToHost({ type: "tobi:rpc", id: id, method: method, params: params || {} });
    });
  }

  function callPluginRpc(method, params, timeoutMs) {
    return callRawRpc(RPC_PREFIX + method, params, timeoutMs);
  }

  // Permission-gated read-only thread metadata hydration (requires rpc_read_thread = true)
  function refreshSessions() {
    callRawRpc("thread.list", { limit: 60 }, 8000)
      .then(function (res) {
        var rows = (res && (res.threads || res.items || (Array.isArray(res) ? res : []))) || [];
        var byId = {};
        for (var i = 0; i < rows.length; i += 1) {
          var row = rows[i];
          if (row && row.thread_id) {
            byId[row.thread_id] = {
              id: row.thread_id,
              thread_id: row.thread_id,
              title: row.title || row.thread_id,
              updatedAt: row.updated_at || "",
              workspace: row.workspace || row.workspace_root || "",
            };
          }
        }
        sessionCache.byId = byId;
        sessionCache.items = Object.keys(byId).map(function (k) { return byId[k]; });
        sessionCache.listeners.forEach(function (fn) {
          try { fn(sessionCache); } catch (_) {}
        });
      })
      .catch(function () {
        // Unauthorized (-32012) or unavailable: stay empty safely (least privilege).
      });
  }

  window.addEventListener("message", function (ev) {
    var d = ev.data;
    if (!d || typeof d !== "object") return;
    if (d.type === "tobi:theme") {
      if (d.tokens && typeof d.tokens === "object") {
        Object.keys(d.tokens).forEach(function (k) {
          if (k.indexOf("--") === 0) document.documentElement.style.setProperty(k, String(d.tokens[k]));
        });
      }
      if (d.theme) document.documentElement.setAttribute("data-theme", String(d.theme));
      return;
    }
    if (d.type === "tobi:shortcut:triggered" && d.id && shortcutHandlers[d.id]) {
      try { shortcutHandlers[d.id](); } catch (_) {}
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

  // 2. Virtual fetch() + navigator.sendBeacon() + EventSource / WebSocket shims
  var origFetch = window.fetch ? window.fetch.bind(window) : null;
  window.fetch = async function (input, init) {
    var urlStr = typeof input === "string" ? input : (input && input.url) || "";
    var isRelative = urlStr.indexOf("/") === 0 || urlStr.indexOf("http://127.0.0.1") === 0;
    if (!isRelative) {
      if (origFetch) return origFetch(input, init);
      throw new Error("Blocked external fetch in sandboxed dsh client: " + urlStr);
    }
    var path = urlStr.indexOf("/") === 0 ? urlStr : new URL(urlStr).pathname + new URL(urlStr).search;
    path = path.replace(/^\/plugin-ui\/[^/]+\/[^/]+\/[^/]+\/[^/]+\/[^/?#]+/, "");
    if (!path || path.charAt(0) !== "/") path = "/" + path;
    var method = (init && init.method) || (input && input.method) || "GET";
    var headers = {};
    if (init && init.headers) {
      if (typeof init.headers.forEach === "function") {
        init.headers.forEach(function (v, k) { headers[k] = v; });
      } else if (typeof init.headers === "object") {
        Object.keys(init.headers).forEach(function (k) { headers[k] = String(init.headers[k]); });
      }
    }
    var body = "";
    if (init && init.body != null) {
      body = typeof init.body === "string" ? init.body : JSON.stringify(init.body);
    }
    var proxied = await callPluginRpc("http_proxy", { method: method, path: path, headers: headers, body: body });
    var respBody = proxied.body || "";
    if (proxied.blob_id && proxied.total_len && respBody.length < proxied.total_len) {
      var parts = [respBody];
      var off = proxied.next_offset || respBody.length;
      while (off < proxied.total_len) {
        var ch = await callPluginRpc("http_proxy_chunk", { blob_id: proxied.blob_id, offset: off }, 15000);
        if (!ch || !ch.chunk) break;
        parts.push(ch.chunk);
        off = ch.next_offset || (off + ch.chunk.length);
        if (ch.eof) break;
      }
      respBody = parts.join("");
    }
    if (proxied.is_base64 && respBody) {
      var bin = atob(respBody);
      var bytes = new Uint8Array(bin.length);
      for (var i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
      return new Response(bytes, { status: proxied.status || 200, headers: proxied.headers || {} });
    }
    return new Response(respBody, { status: proxied.status || 200, headers: proxied.headers || {} });
  };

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
      try { body = JSON.stringify(data); } catch (_) { body = String(data); }
    }
    window.fetch(String(url), { method: "POST", body: body }).catch(function () {});
    return true;
  };
  if (typeof Navigator !== "undefined" && Navigator.prototype) {
    try { Object.defineProperty(Navigator.prototype, "sendBeacon", { value: virtualSendBeacon, configurable: true, writable: true }); } catch (_) {}
  }
  if (typeof navigator !== "undefined") {
    try { Object.defineProperty(navigator, "sendBeacon", { value: virtualSendBeacon, configurable: true, writable: true }); } catch (_) {}
  }

  window.EventSource = function VirtualEventSource(url) {
    this.url = url;
    this.readyState = 1;
    this._listeners = {};
    this.addEventListener = function (ev, fn) { (this._listeners[ev] = this._listeners[ev] || []).push(fn); };
    this.removeEventListener = function () {};
    this.close = function () { this.readyState = 2; };
  };
  window.WebSocket = function VirtualWebSocket(url) {
    this.url = url;
    this.readyState = 3;
    this.send = function () {};
    this.close = function () {};
    this.addEventListener = function () {};
    this.removeEventListener = function () {};
  };
  window.WebSocket.CONNECTING = 0;
  window.WebSocket.OPEN = 1;
  window.WebSocket.CLOSING = 2;
  window.WebSocket.CLOSED = 3;

  // 3. Real Preact-backed virtual require() + window.__ModuleLoader__
  var reactImpl = window.preactCompat || {
    createElement: function () { return null; },
    Fragment: Symbol("Fragment"),
    render: function () {},
    createPortal: function (v) { return v; },
    useState: function (v) { return [typeof v === "function" ? v() : v, function () {}]; },
    useEffect: function () {},
    useMemo: function (fn) { return fn(); },
    useCallback: function (fn) { return fn; },
    useRef: function (v) { return { current: v }; },
  };
  var jsxImpl = window.jsxRuntime || { jsx: reactImpl.createElement, jsxs: reactImpl.createElement, Fragment: reactImpl.Fragment };
  var reactDomImpl = {
    render: reactImpl.render,
    createPortal: reactImpl.createPortal || function (v) { return v; },
    flushSync: function (fn) { return typeof fn === "function" ? fn() : undefined; },
  };
  var reactDomClientImpl = {
    createRoot: function (container) {
      return {
        render: function (vnode) { if (reactImpl.render) reactImpl.render(vnode, container); },
        unmount: function () { if (reactImpl.render) reactImpl.render(null, container); },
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

  function loadExternalScript(src) {
    return new Promise(function (resolve, reject) {
      var el = document.createElement("script");
      el.src = src;
      el.async = true;
      el.onload = function () { resolve(el); };
      el.onerror = function () { reject(new Error("Failed to load staged client script: " + src)); };
      document.head.appendChild(el);
    });
  }

  function createVirtualClientContext(disposers, opts) {
    opts = opts || {};
    var localeDicts = {};
    var services = {};

    var shortcutsService = {
      register: function (def, handler) {
        if (!def) return function () {};
        var id = String(typeof def === "string" ? def : (def.id || def.name || ""));
        var accelerator = String(typeof def === "object" ? (def.accelerator || def.shortcut || def.keys || def.key || "") : "");
        var label = String(typeof def === "object" ? (def.label || def.title || def.description || id) : id);
        var fn = typeof handler === "function" ? handler : (def && (def.handler || def.action || def.onTrigger));
        if (!id || !accelerator) return function () {};
        if (typeof fn === "function") shortcutHandlers[id] = fn;
        postToHost({ type: "tobi:shortcut:register", id: id, accelerator: accelerator, label: label });
        var dispose = function () {
          delete shortcutHandlers[id];
          postToHost({ type: "tobi:shortcut:unregister", id: id });
        };
        disposers.push(dispose);
        return dispose;
      },
    };

    var sessionsService = {
      list: {
        getSnapshot: function () { return { byId: sessionCache.byId, items: sessionCache.items }; },
        subscribe: function (fn) {
          if (typeof fn === "function") sessionCache.listeners.push(fn);
          return function () {
            var idx = sessionCache.listeners.indexOf(fn);
            if (idx >= 0) sessionCache.listeners.splice(idx, 1);
          };
        },
      },
    };

    var uiWorkspaceService = {
      openSession: function (threadId) {
        if (threadId) postToHost({ type: "tobi:navigate_thread", thread_id: String(threadId) });
      },
    };

    var composerService = {
      insert: function (text, mode) {
        if (text != null) postToHost({ type: "tobi:composer:insert", text: String(text), mode: mode || "append" });
      },
      append: function (text) {
        if (text != null) postToHost({ type: "tobi:composer:insert", text: String(text), mode: "append" });
      },
    };

    var sidebarRightTabsService = opts.onRegisterSideTab
      ? {
          register: function (meta, Comp) {
            return opts.onRegisterSideTab(meta, Comp, disposers);
          },
        }
      : undefined;

    services.shortcuts = shortcutsService;
    services.sessions = sessionsService;
    services.uiWorkspace = uiWorkspaceService;
    services.composer = composerService;
    services.attachments = composerService;
    if (sidebarRightTabsService) services.sidebarRightTabs = sidebarRightTabsService;

    var ctx = {
      shortcuts: shortcutsService,
      sessions: sessionsService,
      uiWorkspace: uiWorkspaceService,
      composer: composerService,
      sidebarRightTabs: sidebarRightTabsService,
      get: function (name) {
        if (name && Object.prototype.hasOwnProperty.call(services, name)) return services[name];
        return undefined;
      },
      provide: function (name, value) {
        if (name) services[name] = value;
        return function () { if (name) delete services[name]; };
      },
      inject: function () { return ctx; },
      locale: {
        register: function (ns, dicts) {
          localeDicts[ns] = dicts || {};
          return function () { delete localeDicts[ns]; };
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
          if (opts.onRegisterSlot) return opts.onRegisterSlot(meta, Comp, disposers);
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
      on: function () { return function () {}; },
      logger: { info: function () {}, warn: function () {}, error: function () {}, debug: function () {} },
    };
    return ctx;
  }

  window.TobiDshRuntime = {
    postToHost: postToHost,
    callRawRpc: callRawRpc,
    callPluginRpc: callPluginRpc,
    refreshSessions: refreshSessions,
    reactImpl: reactImpl,
    loadExternalScript: loadExternalScript,
    takeLastLoadedModule: function () {
      var m = lastLoadedModule;
      lastLoadedModule = null;
      return m;
    },
    createVirtualClientContext: createVirtualClientContext,
  };
})();
