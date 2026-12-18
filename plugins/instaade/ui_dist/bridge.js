/* Tobi UI Bridge v1 client for the Instabox WebView console (zero build step). */
(function () {
  "use strict";

  var RPC_PREFIX = "ext.tobi-official.instaade.";
  var nextId = 1;
  var pending = {};
  var context = null;
  var theme = "dark";
  var tokens = {};
  var listeners = { context: [], theme: [], activity: [] };

  function postToHost(payload) {
    if (window.parent && window.parent !== window) {
      window.parent.postMessage(payload, "*");
    }
  }

  function emit(name, detail) {
    (listeners[name] || []).forEach(function (fn) {
      try {
        fn(detail);
      } catch (err) {
        /* keep bridge alive */
      }
    });
    try {
      window.dispatchEvent(new CustomEvent("insta:" + name, { detail: detail }));
    } catch (err) {
      /* CustomEvent unavailable */
    }
  }

  function applyTheme(msg) {
    var nextTokens = msg && msg.tokens;
    if (nextTokens && typeof nextTokens === "object") {
      tokens = {};
      Object.keys(nextTokens).forEach(function (key) {
        if (key.indexOf("--") === 0) {
          var value = String(nextTokens[key]);
          document.documentElement.style.setProperty(key, value);
          tokens[key] = value;
        }
      });
    }
    if (msg && msg.theme) {
      theme = String(msg.theme);
      document.documentElement.setAttribute("data-theme", theme);
    }
    emit("theme", { theme: theme, tokens: tokens });
  }

  function applyContext(msg) {
    context = (msg && msg.context) || msg || {};
    emit("context", context);
  }

  function callRpc(method, params, options) {
    var opts = options || {};
    return new Promise(function (resolve, reject) {
      var id = "ib_" + String(nextId++) + "_" + Math.random().toString(36).slice(2, 8);
      var payload = {};
      var input = params || {};
      Object.keys(input).forEach(function (key) {
        payload[key] = input[key];
      });
      if (context && context.thread_id && payload.thread_id === undefined) {
        payload.thread_id = context.thread_id;
      }
      var timer = window.setTimeout(function () {
        if (!pending[id]) return;
        delete pending[id];
        var timeoutMsg =
          window.InstaI18n && window.InstaI18n.t
            ? window.InstaI18n.t("rpc_timeout")
            : "Request timed out. Refresh or verify the operation result.";
        reject(new Error(timeoutMsg));
      }, Number(opts.timeout) > 0 ? Number(opts.timeout) : 20000);
      pending[id] = { resolve: resolve, reject: reject, timer: timer };
      postToHost({
        type: "tobi:rpc",
        id: id,
        method: RPC_PREFIX + method,
        params: payload,
      });
    });
  }

  function notify(message, level) {
    var text = String(message || "").trim();
    if (!text) return;
    var allowed = { info: 1, success: 1, warn: 1, error: 1 };
    postToHost({
      type: "tobi:notify",
      level: allowed[level] ? level : "info",
      message: text.slice(0, 500),
    });
  }

  function openExternal(url) {
    var value = String(url || "").trim();
    if (!/^https:\/\//i.test(value)) return false;
    postToHost({ type: "tobi:open_external", url: value });
    return true;
  }

  window.addEventListener("message", function (event) {
    var data = event.data;
    if (!data || typeof data !== "object") return;
    if (data.type === "tobi:theme") {
      applyTheme(data);
      return;
    }
    if (data.type === "tobi:context") {
      applyContext(data);
      return;
    }
    if (data.type === "tobi:activity") {
      emit("activity", data.activity || data);
      return;
    }
    if (data.type === "tobi:rpc:response") {
      var req = pending[data.id];
      if (!req) return;
      delete pending[data.id];
      window.clearTimeout(req.timer);
      if (data.error) {
        var fallbackMsg =
          window.InstaI18n && window.InstaI18n.t
            ? window.InstaI18n.t("rpc_failed")
            : "Plugin RPC call failed.";
        var message = (data.error && data.error.message) || fallbackMsg;
        req.reject(new Error(String(message)));
      } else {
        req.resolve(data.result);
      }
    }
  });

  function on(name, fn) {
    if (!listeners[name]) listeners[name] = [];
    listeners[name].push(fn);
  }

  function ready() {
    postToHost({ type: "tobi:ready" });
  }

  window.InstaBridge = {
    callRpc: callRpc,
    notify: notify,
    openExternal: openExternal,
    on: on,
    ready: ready,
    getContext: function () {
      return context;
    },
    getTheme: function () {
      return theme;
    },
  };

  ready();
})();
