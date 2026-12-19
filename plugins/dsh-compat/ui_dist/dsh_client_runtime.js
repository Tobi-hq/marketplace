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
  var composerActionHandlers = {}; // id -> fn(draft)
  var sessionCache = { byId: {}, items: [], listeners: [] };
  var activeContext = { threadId: "", workspace: "" };
  var latestAssetBaseUrl = "";

  function updateAssetBaseFromUrl(urlStr) {
    if (!urlStr || typeof urlStr !== "string") return;
    var clean = urlStr.split("#")[0].split("?")[0];
    var slash = clean.lastIndexOf("/");
    if (slash > 0) latestAssetBaseUrl = clean.slice(0, slash + 1);
  }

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
    if (d.type === "tobi:context") {
      if (d.thread_id || d.threadId) activeContext.threadId = String(d.thread_id || d.threadId);
      if (d.workspace || d.workspace_root) activeContext.workspace = String(d.workspace || d.workspace_root);
      return;
    }
    if (d.type === "tobi:token_refreshed" && d.url) {
      updateAssetBaseFromUrl(String(d.url));
      return;
    }
    if (d.type === "tobi:shortcut:triggered" && d.id && shortcutHandlers[d.id]) {
      try { shortcutHandlers[d.id](); } catch (_) {}
      return;
    }
    if (d.type === "tobi:composer:action_triggered" && d.id && composerActionHandlers[d.id]) {
      try { composerActionHandlers[d.id](String(d.draft || "")); } catch (_) {}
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
    var sessRow = activeContext.threadId && sessionCache.byId[activeContext.threadId];
    var resolvedCwd = activeContext.workspace || (sessRow && sessRow.workspace) || "";
    var proxied = await callPluginRpc("http_proxy", {
      method: method,
      path: path,
      headers: headers,
      body: body,
      session_id: activeContext.threadId || "",
      cwd: resolvedCwd,
    });
    var respBody = proxied.body || "";
    if (proxied.blob_id && proxied.total_len && respBody.length < proxied.total_len) {
      var chunkLen = proxied.chunk_len || 46000;
      var offsets = [];
      for (var off = proxied.next_offset || respBody.length; off < proxied.total_len; off += chunkLen) {
        offsets.push(off);
      }
      var fetchedChunks = new Array(offsets.length);
      var CONCURRENCY = 4;
      for (var batch = 0; batch < offsets.length; batch += CONCURRENCY) {
        var slice = offsets.slice(batch, batch + CONCURRENCY);
        var results = await Promise.all(
          slice.map(function (o) {
            return callPluginRpc("http_proxy_chunk", { blob_id: proxied.blob_id, offset: o, length: chunkLen }, 15000);
          })
        );
        for (var rIdx = 0; rIdx < results.length; rIdx += 1) {
          fetchedChunks[batch + rIdx] = (results[rIdx] && results[rIdx].chunk) || "";
        }
      }
      respBody = respBody + fetchedChunks.join("");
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

  // 2b. Virtual @font-face CSS & FontFace proxy (avoids opaque-origin CORS/404 for DSH fonts)
  var fontDataUrlCache = {};
  var VIRTUAL_FONT_EXT_RE = /\.(ttf|otf|woff2?|eot)(?:[?#].*)?$/i;
  var FONT_URL_RE = /url\(\s*(['"]?)([^'")]+)\1\s*\)/gi;

  function guessFontMime(pathStr) {
    var lower = String(pathStr || "").toLowerCase().split("?")[0];
    if (lower.endsWith(".woff2")) return "font/woff2";
    if (lower.endsWith(".woff")) return "font/woff";
    if (lower.endsWith(".otf")) return "font/otf";
    return "font/ttf";
  }

  function bytesToBase64(bytes) {
    var chunks = [];
    var CHUNK = 8192;
    for (var i = 0; i < bytes.length; i += CHUNK) {
      chunks.push(String.fromCharCode.apply(null, bytes.subarray(i, i + CHUNK)));
    }
    return btoa(chunks.join(""));
  }

  function toVirtualFontPath(rawUrl) {
    var u = String(rawUrl || "").trim();
    if (!u || u.indexOf("data:") === 0 || u.indexOf("blob:") === 0) return null;
    if (/^https?:\/\//i.test(u) && u.indexOf("http://127.0.0.1") !== 0 && u.indexOf("http://localhost") !== 0) {
      return null;
    }
    if (!VIRTUAL_FONT_EXT_RE.test(u)) return null;
    var path = u;
    if (/^https?:\/\//i.test(u)) {
      try {
        var parsed = new URL(u);
        path = parsed.pathname + parsed.search;
      } catch (_) {
        return null;
      }
    }
    path = path.replace(/^\/plugin-ui\/[^/]+\/[^/]+\/[^/]+\/[^/]+\/[^/?#]+/, "");
    path = path.replace(/^\.\//, "");
    if (!path) return null;
    if (path.charAt(0) !== "/") path = "/" + path;
    return path;
  }

  function fetchFontAsDataUrl(vPath) {
    if (fontDataUrlCache[vPath]) {
      return Promise.resolve(fontDataUrlCache[vPath]);
    }
    return window.fetch(vPath)
      .then(function (resp) {
        if (!resp || !resp.ok) return null;
        var ct = (resp.headers && resp.headers.get && resp.headers.get("content-type")) || guessFontMime(vPath);
        if (ct.indexOf("application/octet-stream") === 0) ct = guessFontMime(vPath);
        return resp.arrayBuffer().then(function (buf) {
          if (!buf || !buf.byteLength) return null;
          var dataUrl = "data:" + ct + ";base64," + bytesToBase64(new Uint8Array(buf));
          fontDataUrlCache[vPath] = dataUrl;
          return dataUrl;
        });
      })
      .catch(function () { return null; });
  }

  function rewriteVirtualFontStyle(styleEl) {
    if (!styleEl || styleEl.tagName !== "STYLE") return;
    var rawCss = styleEl.textContent || "";
    if (rawCss.indexOf("@font-face") === -1) return;
    var found = [];
    var sanitized = rawCss.replace(FONT_URL_RE, function (match, _q, rawUrl) {
      var vPath = toVirtualFontPath(rawUrl);
      if (!vPath) return match;
      if (fontDataUrlCache[vPath]) {
        return 'url("' + fontDataUrlCache[vPath] + '")';
      }
      var token = "__TOBI_DSH_FONT_" + found.length + "__";
      found.push({ token: token, vPath: vPath });
      return 'local("' + token + '")';
    });
    if (sanitized !== rawCss) {
      styleEl.textContent = sanitized;
    }
    if (!found.length) return;
    // Defer large font fetches slightly so first-paint media (e.g. pet idle .webm) loads immediately
    setTimeout(function () {
      Promise.all(found.map(function (item) {
        return fetchFontAsDataUrl(item.vPath).then(function (dataUrl) {
          return { token: item.token, dataUrl: dataUrl };
        });
      })).then(function (results) {
        var updated = styleEl.textContent || "";
        var changed = false;
        for (var i = 0; i < results.length; i += 1) {
          if (results[i].dataUrl) {
            updated = updated.replace('local("' + results[i].token + '")', 'url("' + results[i].dataUrl + '")');
            changed = true;
          }
        }
        if (changed) styleEl.textContent = updated;
      });
    }, 1200);
  }

  // Intercept <style> insertion synchronously before the browser fires a 404/CORS font request
  if (typeof Node !== "undefined" && Node.prototype) {
    var origAppendChild = Node.prototype.appendChild;
    var origInsertBefore = Node.prototype.insertBefore;
    Node.prototype.appendChild = function (child) {
      if (child && child.tagName === "STYLE") rewriteVirtualFontStyle(child);
      return origAppendChild.call(this, child);
    };
    Node.prototype.insertBefore = function (child, ref) {
      if (child && child.tagName === "STYLE") rewriteVirtualFontStyle(child, ref);
      return origInsertBefore.call(this, child, ref);
    };
  }

  // Also observe textContent mutations on already-mounted <style> tags
  if (typeof MutationObserver !== "undefined" && document.documentElement) {
    new MutationObserver(function (mutations) {
      for (var i = 0; i < mutations.length; i += 1) {
        var m = mutations[i];
        if (m.target && m.target.tagName === "STYLE") {
          rewriteVirtualFontStyle(m.target);
        } else if (m.addedNodes) {
          for (var j = 0; j < m.addedNodes.length; j += 1) {
            if (m.addedNodes[j] && m.addedNodes[j].tagName === "STYLE") {
              rewriteVirtualFontStyle(m.addedNodes[j]);
            }
          }
        }
      }
    }).observe(document.documentElement, { childList: true, subtree: true, characterData: true });
  }

  // Also proxy JS new FontFace(family, "url(...)") when pointing to a virtual DSH route
  if (typeof window.FontFace === "function") {
    var OrigFontFace = window.FontFace;
    window.FontFace = function VirtualFontFace(family, source, descriptors) {
      if (typeof source === "string") {
        var matchedPath = null;
        source.replace(FONT_URL_RE, function (_m, _q, rawUrl) {
          if (!matchedPath) matchedPath = toVirtualFontPath(rawUrl);
          return _m;
        });
        if (matchedPath) {
          var placeholder = new OrigFontFace(family, 'local("__TOBI_DSH_FONT_PENDING__")', descriptors);
          var origLoad = placeholder.load.bind(placeholder);
          placeholder.load = function () {
            return fetchFontAsDataUrl(matchedPath).then(function (dataUrl) {
              if (!dataUrl) return origLoad();
              var realFace = new OrigFontFace(family, 'url("' + dataUrl + '")', descriptors);
              return realFace.load().then(function (loaded) {
                try { if (document.fonts) document.fonts.add(loaded); } catch (_) {}
                return loaded;
              });
            });
          };
          return placeholder;
        }
      }
      return new OrigFontFace(family, source, descriptors);
    };
    window.FontFace.prototype = OrigFontFace.prototype;
  }

  // 2c. Virtual window.Audio proxy (e.g. dsh-pet click-duck.wav -> blob: URL cache)
  var audioBlobUrlCache = {};
  var audioBlobInflight = {};
  var VIRTUAL_AUDIO_EXT_RE = /\.(wav|mp3|ogg|m4a|aac|flac)(?:[?#].*)?$/i;

  function toVirtualAudioPath(rawUrl) {
    var u = String(rawUrl || "").trim();
    if (!u || u.indexOf("data:") === 0 || u.indexOf("blob:") === 0) return null;
    if (/^https?:\/\//i.test(u) && u.indexOf("http://127.0.0.1") !== 0 && u.indexOf("http://localhost") !== 0) {
      return null;
    }
    if (!VIRTUAL_AUDIO_EXT_RE.test(u)) return null;
    var path = u;
    if (/^https?:\/\//i.test(u)) {
      try {
        var parsed = new URL(u);
        path = parsed.pathname + parsed.search;
      } catch (_) {
        return null;
      }
    }
    path = path.replace(/^\/plugin-ui\/[^/]+\/[^/]+\/[^/]+\/[^/]+\/[^/?#]+/, "");
    path = path.replace(/^\.\//, "");
    if (!path) return null;
    if (path.charAt(0) !== "/") path = "/" + path;
    return path;
  }

  function fetchAudioBlobUrl(vPath) {
    if (audioBlobUrlCache[vPath]) return Promise.resolve(audioBlobUrlCache[vPath]);
    if (audioBlobInflight[vPath]) return audioBlobInflight[vPath];
    audioBlobInflight[vPath] = window.fetch(vPath)
      .then(function (resp) {
        if (!resp || !resp.ok) return null;
        return resp.blob().then(function (blob) {
          if (!blob || !blob.size) return null;
          var burl = URL.createObjectURL(blob);
          audioBlobUrlCache[vPath] = burl;
          return burl;
        });
      })
      .catch(function () { return null; })
      .finally(function () { delete audioBlobInflight[vPath]; });
    return audioBlobInflight[vPath];
  }

  if (typeof window.Audio === "function") {
    var OrigAudio = window.Audio;
    window.Audio = function VirtualAudio(src) {
      var vPath = src ? toVirtualAudioPath(src) : null;
      if (!vPath) return new OrigAudio(src);
      var el = new OrigAudio();
      var origPlay = el.play.bind(el);
      var readyPromise = null;
      if (audioBlobUrlCache[vPath]) {
        el.src = audioBlobUrlCache[vPath];
      } else {
        readyPromise = fetchAudioBlobUrl(vPath).then(function (burl) {
          if (burl) el.src = burl;
          return burl;
        });
        el.play = function () {
          if (el.src) return origPlay();
          return readyPromise.then(function (burl) {
            if (!burl) return undefined;
            if (!el.src) el.src = burl;
            return origPlay();
          });
        };
      }
      return el;
    };
    window.Audio.prototype = OrigAudio.prototype;
  }

  // 2d. Virtual Image / HTMLImageElement.src proxy (e.g. dsh-pet sticker preloading & <img> stickers)
  var imgBlobUrlCache = {};
  var imgBlobInflight = {};
  var VIRTUAL_IMG_EXT_RE = /\.(png|jpe?g|gif|webp|svg|avif)(?:[?#].*)?$/i;

  function toVirtualImgPath(rawUrl) {
    var u = String(rawUrl || "").trim();
    if (!u || u.indexOf("data:") === 0 || u.indexOf("blob:") === 0) return null;
    if (/^https?:\/\//i.test(u) && u.indexOf("http://127.0.0.1") !== 0 && u.indexOf("http://localhost") !== 0) {
      return null;
    }
    if (!VIRTUAL_IMG_EXT_RE.test(u)) return null;
    if (u.indexOf("dsh-") === -1 && u.indexOf("/overlay.html/") === -1) return null;
    var path = u;
    if (/^https?:\/\//i.test(u)) {
      try {
        var parsed = new URL(u);
        path = parsed.pathname + parsed.search;
      } catch (_) {
        return null;
      }
    }
    path = path.replace(/^\/plugin-ui\/[^/]+\/[^/]+\/[^/]+\/[^/]+\/[^/?#]+/, "");
    path = path.replace(/^\.\//, "");
    if (!path) return null;
    if (path.charAt(0) !== "/") path = "/" + path;
    return path;
  }

  function fetchImgBlobUrl(vPath) {
    if (imgBlobUrlCache[vPath]) return Promise.resolve(imgBlobUrlCache[vPath]);
    if (imgBlobInflight[vPath]) return imgBlobInflight[vPath];
    imgBlobInflight[vPath] = window.fetch(vPath)
      .then(function (resp) {
        if (!resp || !resp.ok) return null;
        return resp.blob().then(function (blob) {
          if (!blob || !blob.size) return null;
          var burl = URL.createObjectURL(blob);
          imgBlobUrlCache[vPath] = burl;
          return burl;
        });
      })
      .catch(function () { return null; })
      .finally(function () { delete imgBlobInflight[vPath]; });
    return imgBlobInflight[vPath];
  }

  if (typeof HTMLImageElement !== "undefined" && HTMLImageElement.prototype) {
    var origImgSrcDesc = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, "src");
    if (origImgSrcDesc && origImgSrcDesc.set && origImgSrcDesc.get) {
      Object.defineProperty(HTMLImageElement.prototype, "src", {
        configurable: true,
        enumerable: true,
        get: function () {
          return origImgSrcDesc.get.call(this);
        },
        set: function (val) {
          var vPath = toVirtualImgPath(val);
          if (!vPath) {
            origImgSrcDesc.set.call(this, val);
            return;
          }
          var self = this;
          self._tobiVirtualImgPath = vPath;
          if (imgBlobUrlCache[vPath]) {
            origImgSrcDesc.set.call(self, imgBlobUrlCache[vPath]);
            return;
          }
          fetchImgBlobUrl(vPath).then(function (burl) {
            if (burl && self._tobiVirtualImgPath === vPath) {
              origImgSrcDesc.set.call(self, burl);
            }
          });
        },
      });
    }
  }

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
      var resolvedSrc = src;
      if (latestAssetBaseUrl && typeof src === "string" && !/^https?:\/\//i.test(src) && src.indexOf("/") !== 0) {
        resolvedSrc = latestAssetBaseUrl + src.replace(/^\.\//, "");
      }
      var el = document.createElement("script");
      el.src = resolvedSrc;
      el.async = true;
      el.onload = function () { resolve(el); };
      el.onerror = function () { reject(new Error("Failed to load staged client script: " + resolvedSrc)); };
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

    var uiConversationService = {
      events: {
        register: function () { return function () {}; },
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
    services.uiConversation = uiConversationService;
    services.composer = composerService;
    services.attachments = composerService;
    // Tobi's dsh Bridge console natively renders declarative config forms; advertise configForms
    // so plugins don't mount deprecated Gen-1 floating settings gears that crash/lock the overlay.
    services.configForms = {
      get: function () { return undefined; },
      register: function () { return function () {}; },
      has: function () { return true; },
    };
    if (sidebarRightTabsService) services.sidebarRightTabs = sidebarRightTabsService;

    var ctx = {
      shortcuts: shortcutsService,
      sessions: sessionsService,
      uiWorkspace: uiWorkspaceService,
      uiConversation: uiConversationService,
      composer: composerService,
      configForms: services.configForms,
      sidebarRightTabs: sidebarRightTabsService,
      get: function (name) {
        if (name && Object.prototype.hasOwnProperty.call(services, name)) return services[name];
        return undefined;
      },
      provide: function (name, value) {
        if (name) services[name] = value;
        return function () { if (name) delete services[name]; };
      },
      inject: function (deps, callback) {
        var reqList = Array.isArray(deps) ? deps : (typeof deps === "string" ? [deps] : []);
        var fn = typeof deps === "function" ? deps : callback;
        var allPresent = true;
        for (var i = 0; i < reqList.length; i += 1) {
          var depName = reqList[i];
          if (!depName) continue;
          if (!Object.prototype.hasOwnProperty.call(services, depName) || services[depName] === undefined) {
            allPresent = false;
            break;
          }
        }
        if (allPresent && typeof fn === "function") {
          try {
            var res = fn(ctx);
            if (typeof res === "function") disposers.push(res);
          } catch (_) {}
        }
        return ctx;
      },
      locale: {
        getSnapshot: function () { return { locale: "zh-CN" }; },
        subscribe: function () { return function () {}; },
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
    services.slots = ctx.slots;
    services.locale = ctx.locale;
    return ctx;
  }

  function registerComposerAction(def, handler) {
    if (!def || !def.id || !def.label) return function () {};
    var id = String(def.id);
    if (typeof handler === "function") composerActionHandlers[id] = handler;
    postToHost({
      type: "tobi:composer:register_action",
      id: id,
      label: String(def.label),
      icon: def.icon ? String(def.icon) : undefined,
      tooltip: def.tooltip ? String(def.tooltip) : undefined,
      disabled: Boolean(def.disabled),
    });
    return function () {
      delete composerActionHandlers[id];
      postToHost({ type: "tobi:composer:unregister_action", id: id });
    };
  }

  window.TobiDshRuntime = {
    postToHost: postToHost,
    callRawRpc: callRawRpc,
    callPluginRpc: callPluginRpc,
    refreshSessions: refreshSessions,
    registerComposerAction: registerComposerAction,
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
