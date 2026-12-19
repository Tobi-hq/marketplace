/**
 * Virtual in-memory HTTP proxy for bridged dsh plugins' ctx.webServer routes.
 * Zero host TCP ports are opened; requests arrive only over Tobi's authenticated RPC bridge.
 */

export async function dispatchVirtualHttpRequest(webServerRoutes, params) {
  const method = String(params.method || "GET").toUpperCase();
  const rawPath = String(params.path || "/");
  const reqHeaders = {};
  if (params.headers && typeof params.headers === "object") {
    for (const [k, v] of Object.entries(params.headers)) {
      reqHeaders[String(k).toLowerCase()] = String(v);
    }
  }
  reqHeaders.host = reqHeaders.host || "127.0.0.1";
  const bodyStr = params.body == null ? "" : String(params.body);
  const bodyBuf = Buffer.from(bodyStr, "utf-8");

  const pathname = rawPath.split("?")[0];
  let matched = null;
  let bestLen = -1;
  for (const r of webServerRoutes) {
    if (r.kind === "exact" && pathname === r.path && r.path.length > bestLen) {
      matched = r;
      bestLen = r.path.length;
    } else if (
      r.kind !== "exact" &&
      (pathname === r.path || pathname.startsWith(r.path.endsWith("/") ? r.path : `${r.path}/`)) &&
      r.path.length > bestLen
    ) {
      matched = r;
      bestLen = r.path.length;
    }
  }
  if (!matched) {
    return {
      status: 404,
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ ok: false, error: `No virtual webServer route for ${pathname}` }),
      is_base64: false,
    };
  }

  const reqListeners = new Map();
  const req = {
    method,
    url: rawPath,
    headers: reqHeaders,
    socket: { remoteAddress: "127.0.0.1" },
    on(ev, fn) {
      if (!reqListeners.has(ev)) reqListeners.set(ev, []);
      reqListeners.get(ev).push(fn);
      return req;
    },
    once(ev, fn) {
      return req.on(ev, fn);
    },
    off(ev, fn) {
      const arr = reqListeners.get(ev);
      if (arr) {
        const idx = arr.indexOf(fn);
        if (idx >= 0) arr.splice(idx, 1);
      }
      return req;
    },
    removeListener(ev, fn) {
      return req.off(ev, fn);
    },
    addListener(ev, fn) {
      return req.on(ev, fn);
    },
    destroy() {},
    async *[Symbol.asyncIterator]() {
      if (bodyBuf.length > 0) yield bodyBuf;
    },
  };

  let statusCode = 200;
  const respHeaders = {};
  const chunks = [];
  let finished = false;
  let resolveDone;
  const donePromise = new Promise((resolve) => {
    resolveDone = resolve;
  });

  const finish = () => {
    if (finished) return;
    finished = true;
    resolveDone();
  };

  const res = {
    get statusCode() {
      return statusCode;
    },
    set statusCode(v) {
      statusCode = Number(v) || 200;
    },
    headersSent: false,
    writableEnded: false,
    setHeader(k, v) {
      respHeaders[String(k).toLowerCase()] = String(v);
    },
    getHeader(k) {
      return respHeaders[String(k).toLowerCase()];
    },
    writeHead(code, hdrs) {
      statusCode = Number(code) || 200;
      if (hdrs && typeof hdrs === "object") {
        for (const [k, v] of Object.entries(hdrs)) {
          respHeaders[String(k).toLowerCase()] = String(v);
        }
      }
      res.headersSent = true;
      return res;
    },
    write(chunk) {
      if (chunk != null) {
        chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(String(chunk), "utf-8"));
      }
      return true;
    },
    end(chunk) {
      if (chunk != null) {
        chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(String(chunk), "utf-8"));
      }
      res.writableEnded = true;
      finish();
    },
    on() {
      return res;
    },
    once() {
      return res;
    },
    off() {
      return res;
    },
    addListener() {
      return res;
    },
    removeListener() {
      return res;
    },
    emit() {
      return false;
    },
  };

  queueMicrotask(() => {
    if (bodyBuf.length > 0) {
      for (const fn of reqListeners.get("data") || []) fn(bodyBuf);
    }
    for (const fn of reqListeners.get("end") || []) fn();
  });

  const handlerPromise = Promise.resolve(matched.handler(req, res));
  const timeoutPromise = new Promise((resolve) => setTimeout(resolve, 10000));
  await Promise.race([
    Promise.all([handlerPromise, donePromise]),
    timeoutPromise,
  ]);

  const rawBuf = Buffer.concat(chunks);
  const ct = String(respHeaders["content-type"] || "");
  const isText =
    !ct ||
    ct.includes("json") ||
    ct.includes("text/") ||
    ct.includes("javascript") ||
    ct.includes("xml") ||
    ct.includes("svg");

  return {
    status: statusCode,
    headers: respHeaders,
    body: isText ? rawBuf.toString("utf-8") : rawBuf.toString("base64"),
    is_base64: !isText,
  };
}
