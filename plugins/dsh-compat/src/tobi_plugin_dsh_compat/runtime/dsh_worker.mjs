// Isolated Node.js Cordis v1 compatibility worker for Tobi `dsh-compat`.
//
// Protocol: newline-delimited JSON-RPC 2.0 over stdin/stdout.
// Security invariants:
//   - Runs in an isolated child process with host secrets scrubbed by Python.
//   - Never writes arbitrary logs to stdout (all console.* redirected to stderr).
//   - Enforces frozen toolset semantics after `apply(ctx)` completes.
//   - Supports reversible `unload` via scoped Cordis disposers.

import fs from "node:fs";
import module from "node:module";
import path from "node:path";
import readline from "node:readline";
import { pathToFileURL } from "node:url";

// Redirect stdout-writing console methods to stderr so JSON-RPC framing stays clean.
const writeErr = (...args) => {
  try {
    process.stderr.write(`[dsh-worker] ${args.map(String).join(" ")}\n`);
  } catch {
    // ignore stderr write failures
  }
};
console.log = writeErr;
console.info = writeErr;
console.warn = writeErr;
console.debug = writeErr;

// Virtual module shim for `@deepseek-ai/dsh-tools` and `@deepseek-ai/cordis`
// so community `dsh` plugins run without requiring an external npm install of core packages.
const DSH_TOOLS_SHIM_SOURCE = `
export function defineTool(def) {
  if (!def || typeof def !== "object") {
    throw new TypeError("defineTool expects an object definition");
  }
  if (!def.name || typeof def.name !== "string") {
    throw new TypeError("defineTool requires a non-empty string 'name'");
  }
  return Object.freeze({ ...def });
}

export function defineCommand(def) {
  if (!def || typeof def !== "object" || !def.name) {
    throw new TypeError("defineCommand requires an object with 'name'");
  }
  return Object.freeze({ ...def });
}

export function defineView(def) {
  if (!def || typeof def !== "object" || !def.id) {
    throw new TypeError("defineView requires an object with 'id'");
  }
  return Object.freeze({ ...def });
}

export default { defineTool, defineCommand, defineView };
`;

const CORDIS_SHIM_SOURCE = `
export class Service {
  constructor(ctx, name) {
    this.ctx = ctx;
    this.name = name;
  }
}

export class Context {}

export default { Context, Service };
`;

const SCHEMASTERY_SHIM_SOURCE = `
function makeSchema(kind, extra = {}) {
  const fn = (input) => {
    if (input === undefined && fn._hasDefault) {
      return typeof fn._default === "function" ? fn._default() : fn._default;
    }
    if (kind === "object" && extra.dict) {
      const src = input && typeof input === "object" ? input : {};
      const out = { ...src };
      for (const [k, sub] of Object.entries(extra.dict)) {
        if (typeof sub === "function") {
          out[k] = sub(src[k]);
        }
      }
      return out;
    }
    if (kind === "intersect" && Array.isArray(extra.list)) {
      let acc = input && typeof input === "object" ? { ...input } : input;
      for (const sub of extra.list) {
        if (typeof sub === "function") {
          const res = sub(acc);
          if (res && typeof res === "object" && acc && typeof acc === "object") {
            acc = { ...acc, ...res };
          } else {
            acc = res;
          }
        }
      }
      return acc;
    }
    return input;
  };
  fn.type = kind;
  fn.dict = extra.dict || {};
  fn.list = extra.list || [];
  fn.meta = {};
  fn._hasDefault = false;
  fn._default = undefined;
  fn.default = (v) => { fn._hasDefault = true; fn._default = v; fn.meta.default = v; return fn; };
  fn.description = (d) => { fn.meta.description = d; return fn; };
  fn.role = (r) => { fn.meta.role = r; return fn; };
  fn.hidden = () => { fn.meta.hidden = true; return fn; };
  fn.volatile = () => { fn.meta.volatile = true; return fn; };
  fn.required = () => { fn.meta.required = true; return fn; };
  fn.min = (v) => { fn.meta.min = v; return fn; };
  fn.max = (v) => { fn.meta.max = v; return fn; };
  fn.step = (v) => { fn.meta.step = v; return fn; };
  fn.pattern = (v) => { fn.meta.pattern = v; return fn; };
  fn.computed = () => fn;
  fn.experimental = () => fn;
  fn.deprecated = () => fn;
  fn.collapse = () => fn;
  return fn;
}

const Schema = {
  string: () => makeSchema("string"),
  number: () => makeSchema("number"),
  natural: () => makeSchema("natural"),
  boolean: () => makeSchema("boolean"),
  any: () => makeSchema("any"),
  const: (v) => makeSchema("const", { value: v }).default(v),
  array: (inner) => makeSchema("array", { inner }),
  dict: (inner) => makeSchema("dict", { inner }),
  tuple: (list) => makeSchema("tuple", { list }),
  union: (list) => makeSchema("union", { list }),
  intersect: (list) => makeSchema("intersect", { list }),
  object: (dict) => makeSchema("object", { dict }),
};

export default Schema;
export { Schema };
`;

const HOME_PATHS_SHIM_SOURCE = `
import os from "node:os";
import path from "node:path";

export function resolveDshHome() {
  return path.join(os.homedir(), ".tobi", "dsh-bundles", ".dsh-home");
}
export const dshHome = resolveDshHome;
export function dshDataDir(...parts) {
  return path.join(resolveDshHome(), "data", ...parts);
}
export function dshCacheDir(...parts) {
  return path.join(resolveDshHome(), "cache", ...parts);
}
export function dshConfigDir(...parts) {
  return path.join(resolveDshHome(), "config", ...parts);
}
export function dshPluginDataDir(name, ...parts) {
  return path.join(resolveDshHome(), "plugins", String(name || "default"), ...parts);
}
export default {
  resolveDshHome,
  dshHome,
  dshDataDir,
  dshCacheDir,
  dshConfigDir,
  dshPluginDataDir,
};
`;

const CREDENTIALS_SHIM_SOURCE = `
export function credentialRef(id, meta = {}) {
  return { __type: "dsh_credential_ref", id: String(id || ""), ...meta };
}
export async function resolveCredential() {
  return undefined;
}
export default { credentialRef, resolveCredential };
`;

const LLM_SHIM_SOURCE = `
export const ReasoningEffortId = Object.freeze({
  NONE: "none",
  LOW: "low",
  MEDIUM: "medium",
  HIGH: "high",
});
export class BlockAssembler {
  constructor() { this.blocks = []; }
  push(chunk) { if (chunk != null) this.blocks.push(chunk); }
  flush() { return this.blocks.slice(); }
}
export function createUserMessage(content, extra = {}) {
  return { role: "user", content: content ?? "", ...extra };
}
export function createAssistantMessage(content, extra = {}) {
  return { role: "assistant", content: content ?? "", ...extra };
}
export default {
  BlockAssembler,
  ReasoningEffortId,
  createUserMessage,
  createAssistantMessage,
};
`;

const VIRTUAL_SHIMS = {
  "@deepseek-ai/dsh-tools": { url: "dsh-shim://dsh-tools", source: DSH_TOOLS_SHIM_SOURCE },
  "@deepseek-ai/cordis": { url: "dsh-shim://cordis", source: CORDIS_SHIM_SOURCE },
  "@deepseek-ai/schemastery": { url: "dsh-shim://schemastery", source: SCHEMASTERY_SHIM_SOURCE },
  "@deepseek-ai/dsh-home-paths": { url: "dsh-shim://dsh-home-paths", source: HOME_PATHS_SHIM_SOURCE },
  "@deepseek-ai/dsh-credentials": { url: "dsh-shim://dsh-credentials", source: CREDENTIALS_SHIM_SOURCE },
  "@deepseek-ai/dsh-llm": { url: "dsh-shim://dsh-llm", source: LLM_SHIM_SOURCE },
};

const VIRTUAL_SHIMS_BY_URL = Object.fromEntries(
  Object.values(VIRTUAL_SHIMS).map((v) => [v.url, v.source])
);

if (typeof module.registerHooks === "function") {
  module.registerHooks({
    resolve(specifier, context, nextResolve) {
      const shim = VIRTUAL_SHIMS[specifier];
      if (shim) {
        return {
          url: shim.url,
          shortCircuit: true,
        };
      }
      return nextResolve(specifier, context);
    },
    load(url, context, nextLoad) {
      if (Object.prototype.hasOwnProperty.call(VIRTUAL_SHIMS_BY_URL, url)) {
        return {
          format: "module",
          source: VIRTUAL_SHIMS_BY_URL[url],
          shortCircuit: true,
        };
      }
      return nextLoad(url, context);
    },
  });
}

// Convert dsh parameter descriptors into standard JSON Schema.
function normalizeParametersToJsonSchema(parameters) {
  if (!parameters || typeof parameters !== "object") {
    return { type: "object", properties: {} };
  }
  if (parameters.type === "object" && typeof parameters.properties === "object") {
    return parameters;
  }
  const properties = {};
  const required = [];
  for (const [key, spec] of Object.entries(parameters)) {
    if (!spec || typeof spec !== "object") {
      properties[key] = { type: "string" };
      continue;
    }
    const { required: isReq, ...rest } = spec;
    properties[key] = { type: "string", ...rest };
    if (isReq === true) {
      required.push(key);
    }
  }
  const schema = { type: "object", properties };
  if (required.length > 0) {
    schema.required = required;
  }
  return schema;
}

// Active plugin registry keyed by pluginId.
/** @type {Map<string, any>} */
const loadedPlugins = new Map();

// Virtual in-memory webServer route table (zero host TCP ports opened).
/** @type {Array<{pluginId: string, kind: string, path: string, handler: Function}>} */
const webServerRoutes = [];

function createCordisContext(pluginState) {
  const disposers = pluginState.disposers;
  const listeners = pluginState.listeners;

  const addDisposer = (fn) => {
    if (typeof fn === "function") {
      disposers.push(fn);
    }
    return () => {
      const idx = disposers.indexOf(fn);
      if (idx >= 0) disposers.splice(idx, 1);
      if (typeof fn === "function") fn();
    };
  };

  const webServerService = {
    register(routeDef) {
      if (!routeDef || typeof routeDef.handler !== "function" || typeof routeDef.path !== "string") {
        return () => {};
      }
      const entry = {
        pluginId: pluginState.id,
        kind: String(routeDef.kind || "prefix"),
        path: String(routeDef.path),
        handler: routeDef.handler,
      };
      webServerRoutes.push(entry);
      return addDisposer(() => {
        const idx = webServerRoutes.indexOf(entry);
        if (idx >= 0) webServerRoutes.splice(idx, 1);
      });
    },
  };

  const toolsService = {
    defineTool(def) {
      return { ...def };
    },
    register(toolDef) {
      if (!toolDef || typeof toolDef.name !== "string" || !toolDef.name.trim()) {
        throw new Error("ctx.tools.register requires a tool with a valid 'name'");
      }
      if (pluginState.frozen) {
        pluginState.reloadRequired = true;
        throw new Error(
          `Dynamic mid-session tool registration blocked for '${toolDef.name}' to preserve Tobi KV-cache stability; run /reload --apply.`
        );
      }
      const name = toolDef.name.trim();
      const entry = {
        name,
        description: String(toolDef.description || ""),
        input_schema: normalizeParametersToJsonSchema(toolDef.parameters || toolDef.inputSchema),
        execute: toolDef.execute || toolDef.handler || toolDef.run,
        output: toolDef.output || null,
      };
      if (typeof entry.execute !== "function") {
        throw new Error(`Tool '${name}' must provide an execute/handler function`);
      }
      pluginState.tools.set(name, entry);
      return addDisposer(() => {
        pluginState.tools.delete(name);
      });
    },
  };

  const commandsService = {
    register(cmdDef) {
      if (!cmdDef || typeof cmdDef.name !== "string" || !cmdDef.name.trim()) {
        throw new Error("ctx.commands.register requires a command with a valid 'name'");
      }
      const name = cmdDef.name.trim();
      const handler = cmdDef.execute || cmdDef.action || cmdDef.handler;
      if (typeof handler !== "function") {
        throw new Error(`Command '${name}' must provide an execute/action/handler function`);
      }
      pluginState.commands.set(name, {
        name,
        description: String(cmdDef.description || ""),
        handler,
      });
      return addDisposer(() => {
        pluginState.commands.delete(name);
      });
    },
  };

  const uiService = {
    register(viewDef) {
      if (!viewDef || typeof viewDef.id !== "string" || !viewDef.id.trim()) {
        throw new Error("ctx.ui.register requires a view with a valid 'id'");
      }
      const id = viewDef.id.trim();
      pluginState.views.set(id, {
        id,
        title: String(viewDef.title || id),
        slot: String(viewDef.slot || "inspector_tab"),
        render: typeof viewDef.render === "function" ? viewDef.render : () => viewDef,
      });
      return addDisposer(() => {
        pluginState.views.delete(id);
      });
    },
  };

  const connectionService = {
    // Requests enter only via Tobi's authenticated JSON-RPC bridge (no open TCP port).
    requestRejection() {
      return undefined;
    },
  };

  const providedServices = new Map();

  const ctx = {
    config: pluginState.config,
    tools: toolsService,
    commands: commandsService,
    ui: uiService,
    webServer: webServerService,
    connection: connectionService,
    logger: {
      info: (...a) => writeErr(`[${pluginState.id}]`, ...a),
      warn: (...a) => writeErr(`[${pluginState.id}:warn]`, ...a),
      error: (...a) => writeErr(`[${pluginState.id}:error]`, ...a),
      debug: (...a) => writeErr(`[${pluginState.id}:debug]`, ...a),
    },
    provide(name, value) {
      if (typeof name === "string" && name) {
        providedServices.set(name, value);
        ctx[name] = value;
        return addDisposer(() => {
          providedServices.delete(name);
          if (ctx[name] === value) delete ctx[name];
        });
      }
      return () => {};
    },
    command(name, description = "") {
      const cmdRecord = {
        name: String(name).trim(),
        description: String(description || ""),
        handler: async () => "",
      };
      pluginState.commands.set(cmdRecord.name, cmdRecord);
      addDisposer(() => pluginState.commands.delete(cmdRecord.name));
      const builder = {
        action(fn) {
          cmdRecord.handler = fn;
          return builder;
        },
        alias() {
          return builder;
        },
        option() {
          return builder;
        },
      };
      return builder;
    },
    on(event, listener) {
      if (!listeners.has(event)) listeners.set(event, new Set());
      listeners.get(event).add(listener);
      return addDisposer(() => listeners.get(event)?.delete(listener));
    },
    once(event, listener) {
      const wrapped = (...args) => {
        listeners.get(event)?.delete(wrapped);
        return listener(...args);
      };
      return ctx.on(event, wrapped);
    },
    emit(event, ...args) {
      const set = listeners.get(event);
      if (!set) return;
      for (const fn of set) {
        fn(...args);
      }
    },
    async parallel(event, ...args) {
      const set = listeners.get(event);
      if (!set) return;
      await Promise.all([...set].map((fn) => fn(...args)));
    },
    async serial(event, ...args) {
      const set = listeners.get(event);
      if (!set) return;
      for (const fn of set) {
        await fn(...args);
      }
    },
    bail(event, ...args) {
      const set = listeners.get(event);
      if (!set) return undefined;
      for (const fn of set) {
        const res = fn(...args);
        if (res !== undefined) return res;
      }
      return undefined;
    },
    async waterfall(event, value, ...args) {
      let acc = value;
      const set = listeners.get(event);
      if (!set) return acc;
      for (const fn of set) {
        const res = await fn(acc, ...args);
        if (res !== undefined) acc = res;
      }
      return acc;
    },
    effect(fn) {
      if (typeof fn === "function") {
        const cleanup = fn();
        if (typeof cleanup === "function") {
          return addDisposer(cleanup);
        }
        return addDisposer(fn);
      }
      return () => {};
    },
    setTimeout(fn, delay) {
      const id = setTimeout(fn, delay);
      return addDisposer(() => clearTimeout(id));
    },
    setInterval(fn, delay) {
      const id = setInterval(fn, delay);
      return addDisposer(() => clearInterval(id));
    },
    get(serviceName) {
      if (serviceName === "tools") return toolsService;
      if (serviceName === "commands") return commandsService;
      if (serviceName === "ui") return uiService;
      if (serviceName === "webServer") return webServerService;
      if (serviceName === "connection") return connectionService;
      if (providedServices.has(serviceName)) return providedServices.get(serviceName);
      return undefined;
    },
    inject(deps, callback) {
      const reqList = Array.isArray(deps)
        ? deps
        : deps && typeof deps === "object"
          ? Object.keys(deps)
          : [];
      const available = new Set(["tools", "commands", "ui", "webServer", "connection"]);
      const satisfied = reqList.every((d) => available.has(d));
      if (satisfied && typeof callback === "function") {
        return callback(ctx);
      }
      return ctx;
    },
  };

  return ctx;
}

async function renderToolOutput(toolEntry, args, rawValue) {
  if (toolEntry.output && typeof toolEntry.output.render === "function") {
    try {
      const rendered = await toolEntry.output.render(args, rawValue);
      if (Array.isArray(rendered)) {
        const textParts = rendered
          .filter((item) => item && typeof item === "object" && item.type === "text")
          .map((item) => String(item.text ?? ""));
        if (textParts.length > 0) {
          return { text: textParts.join("\n"), raw: rawValue };
        }
      }
    } catch (err) {
      writeErr(`output.render failed for ${toolEntry.name}:`, err?.message || err);
    }
  }
  if (typeof rawValue === "string") {
    return { text: rawValue, raw: rawValue };
  }
  return { text: JSON.stringify(rawValue ?? null), raw: rawValue };
}

async function handleLoad(params) {
  const pluginId = String(params.plugin_id || "").trim();
  const entryPath = String(params.entry_path || "").trim();
  const config = params.config && typeof params.config === "object" ? params.config : {};
  const sha256 = String(params.sha256 || "");

  if (!pluginId || !entryPath) {
    throw new Error("load requires 'plugin_id' and 'entry_path'");
  }
  const absEntry = path.resolve(entryPath);
  if (!fs.existsSync(absEntry)) {
    throw new Error(`Entry file not found: ${absEntry}`);
  }

  // Unload any previous instance cleanly first (reversible Cordis lifecycle).
  if (loadedPlugins.has(pluginId)) {
    await handleUnload({ plugin_id: pluginId });
  }

  const pluginState = {
    id: pluginId,
    entryPath: absEntry,
    sha256,
    config,
    frozen: false,
    reloadRequired: false,
    tools: new Map(),
    commands: new Map(),
    views: new Map(),
    listeners: new Map(),
    disposers: [],
    inject: [],
    exportedName: pluginId,
  };

  const ctx = createCordisContext(pluginState);
  // Bust ESM module cache with query param on reload so updated files load cleanly.
  const fileUrl = `${pathToFileURL(absEntry).href}?t=${Date.now()}`;
  const mod = await import(fileUrl);
  const resolved = mod.default && typeof mod.default.apply === "function" ? mod.default : mod;

  if (typeof resolved.apply !== "function") {
    throw new Error(`dsh plugin '${absEntry}' does not export an apply(ctx) function`);
  }

  pluginState.exportedName = String(resolved.name || pluginId);
  pluginState.inject = Array.isArray(resolved.inject) ? resolved.inject.map(String) : [];

  const configSchema = {};
  if (resolved.Config && typeof resolved.Config === "function" && resolved.Config.dict) {
    for (const [k, sub] of Object.entries(resolved.Config.dict)) {
      if (sub && typeof sub === "function") {
        configSchema[k] = {
          type: String(sub.type || "string"),
          default: sub._hasDefault ? sub._default : undefined,
          description: String((sub.meta && sub.meta.description) || ""),
          volatile: Boolean(sub.meta && sub.meta.volatile),
        };
      }
    }
  }
  pluginState.configSchema = configSchema;

  const effectiveConfig =
    typeof resolved.Config === "function" ? resolved.Config(config) : config;
  pluginState.config = effectiveConfig;
  ctx.config = effectiveConfig;

  await resolved.apply(ctx, effectiveConfig);
  // Freeze toolset after apply() completes to honor Tobi's KV-cache invariant.
  pluginState.frozen = true;
  loadedPlugins.set(pluginId, pluginState);

  return summarizePlugin(pluginState);
}

function summarizePlugin(p) {
  return {
    plugin_id: p.id,
    name: p.exportedName,
    entry_path: p.entryPath,
    sha256: p.sha256,
    inject: p.inject,
    reload_required: p.reloadRequired,
    config: p.config && typeof p.config === "object" ? p.config : {},
    config_schema: p.configSchema || {},
    tools: Array.from(p.tools.values()).map((t) => ({
      name: t.name,
      description: t.description,
      input_schema: t.input_schema,
    })),
    commands: Array.from(p.commands.values()).map((c) => ({
      name: c.name,
      description: c.description,
    })),
    views: Array.from(p.views.values()).map((v) => ({
      id: v.id,
      title: v.title,
      slot: v.slot,
    })),
  };
}

async function handleUnload(params) {
  const pluginId = String(params.plugin_id || "").trim();
  const state = loadedPlugins.get(pluginId);
  if (!state) {
    return { unloaded: false, plugin_id: pluginId };
  }
  const disposeListeners = state.listeners.get("dispose");
  if (disposeListeners) {
    for (const fn of disposeListeners) {
      try {
        await fn();
      } catch (err) {
        writeErr(`dispose listener error for ${pluginId}:`, err?.message || err);
      }
    }
  }
  for (let i = state.disposers.length - 1; i >= 0; i -= 1) {
    try {
      await state.disposers[i]();
    } catch (err) {
      writeErr(`disposer error for ${pluginId}:`, err?.message || err);
    }
  }
  loadedPlugins.delete(pluginId);
  return { unloaded: true, plugin_id: pluginId };
}

async function handleList() {
  return {
    plugins: Array.from(loadedPlugins.values()).map(summarizePlugin),
  };
}

async function handleInvokeTool(params) {
  const toolName = String(params.tool_name || "").trim();
  const pluginId = params.plugin_id ? String(params.plugin_id).trim() : null;
  const args = params.args && typeof params.args === "object" ? params.args : {};

  let matchedPlugin = null;
  let matchedTool = null;

  if (pluginId) {
    const p = loadedPlugins.get(pluginId);
    if (p && p.tools.has(toolName)) {
      matchedPlugin = p;
      matchedTool = p.tools.get(toolName);
    }
  } else {
    for (const p of loadedPlugins.values()) {
      if (p.tools.has(toolName)) {
        matchedPlugin = p;
        matchedTool = p.tools.get(toolName);
        break;
      }
    }
  }

  if (!matchedTool || !matchedPlugin) {
    throw new Error(`Bridged dsh tool not found: '${toolName}'`);
  }

  const execCtx = {
    sessionId: String(params.session_id || "tobi-session"),
    cwd: String(params.cwd || process.cwd()),
    signal: new AbortController().signal,
    agent: {
      id: "tobi-dsh-bridge",
      sessionId: String(params.session_id || "tobi-session"),
    },
    toolName,
    pluginId: matchedPlugin.id,
  };
  const rawValue = await matchedTool.execute(args, execCtx);
  const rendered = await renderToolOutput(matchedTool, args, rawValue);
  return {
    ok: true,
    plugin_id: matchedPlugin.id,
    tool_name: toolName,
    output: rendered.text,
    raw: rendered.raw,
  };
}

async function handleInvokeCommand(params) {
  const commandName = String(params.command_name || "").trim();
  const args = params.args ?? "";

  for (const p of loadedPlugins.values()) {
    if (p.commands.has(commandName)) {
      const cmd = p.commands.get(commandName);
      const out = await cmd.handler(args);
      return {
        ok: true,
        plugin_id: p.id,
        command_name: commandName,
        output: typeof out === "string" ? out : JSON.stringify(out ?? ""),
      };
    }
  }
  throw new Error(`Bridged dsh command not found: '${commandName}'`);
}

async function handleHttpProxy(params) {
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

  setImmediate(() => {
    if (bodyBuf.length > 0) {
      for (const fn of reqListeners.get("data") || []) fn(bodyBuf);
    }
    for (const fn of reqListeners.get("end") || []) fn();
  });

  await Promise.race([
    Promise.resolve(matched.handler(req, res)).then(() => donePromise),
    new Promise((resolve) => setTimeout(resolve, 6000)),
  ]);

  const fullBuf = Buffer.concat(chunks);
  const ct = String(respHeaders["content-type"] || "application/json").toLowerCase();
  const isText =
    ct.includes("json") || ct.includes("text") || ct.includes("javascript") || ct.includes("svg");
  return {
    status: statusCode,
    headers: respHeaders,
    body: isText ? fullBuf.toString("utf-8") : fullBuf.toString("base64"),
    is_base64: !isText,
  };
}

async function handleRenderViews() {
  const views = [];
  for (const p of loadedPlugins.values()) {
    for (const v of p.views.values()) {
      try {
        const rendered = await v.render();
        views.push({
          plugin_id: p.id,
          id: v.id,
          title: String(rendered?.title || v.title),
          slot: v.slot,
          payload: rendered && typeof rendered === "object" ? rendered : { text: String(rendered ?? "") },
        });
      } catch (err) {
        views.push({
          plugin_id: p.id,
          id: v.id,
          title: v.title,
          slot: v.slot,
          error: String(err?.message || err),
        });
      }
    }
  }
  return { views };
}

function sendResponse(id, result, error = null) {
  const msg = error
    ? { jsonrpc: "2.0", id, error: { code: -32000, message: String(error) } }
    : { jsonrpc: "2.0", id, result };
  process.stdout.write(`${JSON.stringify(msg)}\n`);
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });

rl.on("line", async (line) => {
  const trimmed = line.trim();
  if (!trimmed) return;
  let req;
  try {
    req = JSON.parse(trimmed);
  } catch (err) {
    sendResponse(null, null, `Invalid JSON: ${err?.message || err}`);
    return;
  }

  const { id, method, params = {} } = req;
  try {
    let result;
    switch (method) {
      case "ping":
        result = { ok: true, node_version: process.version, dsh_abi: "1" };
        break;
      case "load":
        result = await handleLoad(params);
        break;
      case "unload":
        result = await handleUnload(params);
        break;
      case "list":
        result = await handleList();
        break;
      case "invoke_tool":
        result = await handleInvokeTool(params);
        break;
      case "invoke_command":
        result = await handleInvokeCommand(params);
        break;
      case "render_views":
        result = await handleRenderViews();
        break;
      case "http_proxy":
        result = await handleHttpProxy(params);
        break;
      case "list_routes":
        result = {
          routes: webServerRoutes.map((r) => ({
            plugin_id: r.pluginId,
            kind: r.kind,
            path: r.path,
          })),
        };
        break;
      case "shutdown":
        for (const pid of Array.from(loadedPlugins.keys())) {
          await handleUnload({ plugin_id: pid });
        }
        sendResponse(id, { ok: true });
        process.exit(0);
        return;
      default:
        throw new Error(`Unknown method: ${method}`);
    }
    sendResponse(id, result);
  } catch (err) {
    sendResponse(id, null, err?.message || String(err));
  }
});

rl.on("close", () => {
  process.exit(0);
});
