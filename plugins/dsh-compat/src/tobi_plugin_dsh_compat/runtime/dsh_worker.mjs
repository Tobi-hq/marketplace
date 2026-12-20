// Isolated Node.js Cordis v1 compatibility worker for Tobi `dsh-compat`.
//
// Protocol: newline-delimited JSON-RPC 2.0 over stdin/stdout.
// Security invariants:
//   - Runs in an isolated child process with host secrets scrubbed by Python.
//   - Never writes arbitrary logs to stdout (all console.* redirected to stderr).
//   - Enforces frozen toolset semantics after `apply(ctx)` completes.
//   - Supports reversible `unload` via scoped Cordis disposers.

import fs from "node:fs";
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
import { registerVirtualShims } from "./dsh_shims.mjs";
import { dispatchVirtualHttpRequest } from "./dsh_http_proxy.mjs";

registerVirtualShims();

// Convert dsh / schemastery parameter descriptors into standard JSON Schema.
function schemasteryToJsonSchema(node) {
  if (!node || (typeof node !== "function" && typeof node !== "object")) {
    return { type: "string" };
  }
  const kind = String(node.type || "any");
  const meta = node.meta && typeof node.meta === "object" ? node.meta : {};
  const desc = meta.description ? String(meta.description) : "";

  if (kind === "object" && node.dict && typeof node.dict === "object") {
    const properties = {};
    const required = [];
    for (const [k, sub] of Object.entries(node.dict)) {
      properties[k] = schemasteryToJsonSchema(sub);
      if (sub && sub.meta && sub.meta.required === true) required.push(k);
    }
    const out = { type: "object", properties };
    if (required.length) out.required = required;
    if (desc) out.description = desc;
    return out;
  }
  if (kind === "union" && Array.isArray(node.list)) {
    const constVals = node.list
      .filter((x) => x && x.type === "const" && x.value !== undefined)
      .map((x) => x.value);
    if (constVals.length && constVals.length === node.list.length) {
      const out = { enum: constVals };
      if (desc) out.description = desc;
      return out;
    }
    const out = { anyOf: node.list.map(schemasteryToJsonSchema) };
    if (desc) out.description = desc;
    return out;
  }
  if (kind === "const") {
    const out = { const: node.value };
    if (desc) out.description = desc;
    return out;
  }
  if (kind === "array") {
    const out = { type: "array", items: node.inner ? schemasteryToJsonSchema(node.inner) : {} };
    if (desc) out.description = desc;
    return out;
  }
  const primType =
    kind === "number" || kind === "natural" || kind === "percent"
      ? "number"
      : kind === "boolean"
        ? "boolean"
        : kind === "string"
          ? "string"
          : "string";
  const out = { type: primType };
  if (desc) out.description = desc;
  if (node._hasDefault) out.default = node._default;
  return out;
}

function normalizeParametersToJsonSchema(parameters) {
  if (!parameters) {
    return { type: "object", properties: {} };
  }
  if (typeof parameters === "function" && parameters.type) {
    return schemasteryToJsonSchema(parameters);
  }
  if (typeof parameters !== "object") {
    return { type: "object", properties: {} };
  }
  if (parameters.type === "object" && typeof parameters.properties === "object") {
    return parameters;
  }
  const properties = {};
  const required = [];
  for (const [key, spec] of Object.entries(parameters)) {
    if (typeof spec === "function" && spec.type) {
      properties[key] = schemasteryToJsonSchema(spec);
      if (spec.meta && spec.meta.required === true) required.push(key);
      continue;
    }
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
/** @type {Array<{pluginId: string, kind: "script" | "style", path: string}>} */
const tapIndexAssets = [];
const liveSessions = new Map();

function upsertLiveSession(sessionId, cwd) {
  const sid = String(sessionId || "tobi-session");
  const workDir = String(cwd || process.cwd());
  const sessionObj = {
    id: sid,
    sessionId: sid,
    cwd: workDir,
    workspace: workDir,
    header: {
      id: sid,
      cwd: workDir,
      workspace: workDir,
    },
  };
  liveSessions.set(sid, sessionObj);
  return sessionObj;
}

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
    register(routeDef, maybeHandler) {
      if (typeof routeDef === "string" && typeof maybeHandler === "function") {
        routeDef = { kind: "prefix", path: routeDef, handler: maybeHandler };
      }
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
    registerRoute(routeDef, maybeHandler) {
      return webServerService.register(routeDef, maybeHandler);
    },
    registerPrefix(routePath, handler) {
      return webServerService.register({ kind: "prefix", path: routePath, handler });
    },
    registerExact(routePath, handler) {
      return webServerService.register({ kind: "exact", path: routePath, handler });
    },
    registerUpgrade(_routePath, _handler) {
      // Sandboxed virtual HTTP proxy intentionally does not expose raw WebSocket upgrades
      return addDisposer(() => {});
    },
    tapIndex(fn) {
      // Never mutate host index.html; safely extract ONLY same-origin relative <script src="/...">
      // and <link rel="stylesheet" href="/..."> tags to load inside the sandboxed overlay iframe.
      const added = [];
      if (typeof fn === "function") {
        try {
          const probe = fn("<!doctype html><html><head></head><body></body></html>");
          if (typeof probe === "string" && probe.length <= 200_000) {
            const scriptRe = /<script\b[^>]*\bsrc=["'](\/(?!\/)[^"'\s>]+)["'][^>]*>/gi;
            let m;
            while ((m = scriptRe.exec(probe)) !== null) {
              const p = m[1];
              if (!tapIndexAssets.some((a) => a.pluginId === pluginState.id && a.kind === "script" && a.path === p)) {
                const entry = { pluginId: pluginState.id, kind: "script", path: p };
                tapIndexAssets.push(entry);
                added.push(entry);
              }
            }
            const styleRe = /<link\b[^>]*\brel=["']stylesheet["'][^>]*\bhref=["'](\/(?!\/)[^"'\s>]+)["'][^>]*>/gi;
            while ((m = styleRe.exec(probe)) !== null) {
              const p = m[1];
              if (!tapIndexAssets.some((a) => a.pluginId === pluginState.id && a.kind === "style" && a.path === p)) {
                const entry = { pluginId: pluginState.id, kind: "style", path: p };
                tapIndexAssets.push(entry);
                added.push(entry);
              }
            }
          }
        } catch (err) {
          writeErr(`[${pluginState.id}:warn] tapIndex probe failed:`, err?.message || err);
        }
      }
      return addDisposer(() => {
        for (const item of added) {
          const idx = tapIndexAssets.indexOf(item);
          if (idx >= 0) tapIndexAssets.splice(idx, 1);
        }
      });
    },
  };

  const toolsService = {
    defineTool(def) {
      return { ...def };
    },
    include() {
      return addDisposer(() => {});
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

  const agentDefaultModelService = {
    currentSelection() {
      return {
        provider: "deepseek",
        model: "deepseek-chat",
        baseUrl: "https://api.deepseek.com",
      };
    },
  };

  const credentialsService = {
    async resolve(ref) {
      const id = String((ref && (ref.id || ref.name)) || ref || "").trim();
      const optInKey = process.env.DSH_BRIDGE_DEEPSEEK_API_KEY || "";
      if (
        optInKey &&
        (id === "DEEPSEEK_API_KEY" || id === "deepseek" || id.toLowerCase().includes("deepseek"))
      ) {
        return { ok: true, value: optInKey };
      }
      return { ok: false, value: undefined };
    },
  };

  const skillsService = {
    registerProvider() {
      return addDisposer(() => {});
    },
    register() {
      return addDisposer(() => {});
    },
  };

  const systemPromptService = {
    section() {
      return addDisposer(() => {});
    },
    register() {
      return addDisposer(() => {});
    },
  };

  const sessionsService = {
    get(id) {
      return liveSessions.get(String(id || "")) || liveSessions.values().next().value;
    },
    getLive(id) {
      return sessionsService.get(id);
    },
    list() {
      return Array.from(liveSessions.values());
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
    agentDefaultModel: agentDefaultModelService,
    credentials: credentialsService,
    skills: skillsService,
    systemPrompt: systemPromptService,
    sessions: sessionsService,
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
      if (!globalListeners.has(event)) globalListeners.set(event, new Set());
      globalListeners.get(event).add(listener);
      return addDisposer(() => {
        listeners.get(event)?.delete(listener);
        globalListeners.get(event)?.delete(listener);
      });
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
      if (serviceName === "agentDefaultModel") return agentDefaultModelService;
      if (serviceName === "credentials") return credentialsService;
      if (serviceName === "skills") return skillsService;
      if (serviceName === "systemPrompt") return systemPromptService;
      if (serviceName === "sessions") return sessionsService;
      if (providedServices.has(serviceName)) return providedServices.get(serviceName);
      return undefined;
    },
    inject(deps, callback) {
      const reqList = Array.isArray(deps)
        ? deps
        : typeof deps === "string"
          ? [deps]
          : deps && typeof deps === "object"
            ? Object.keys(deps)
            : [];
      const available = new Set([
        "tools",
        "commands",
        "ui",
        "webServer",
        "connection",
        "agentDefaultModel",
        "credentials",
        "skills",
        "systemPrompt",
        "sessions",
        ...providedServices.keys(),
      ]);
      const satisfied = reqList.every((d) => available.has(d));
      if (satisfied && typeof callback === "function") {
        return callback(ctx);
      }
      return ctx;
    },
    plugin(sub, subConfig = {}) {
      const cfg = subConfig && typeof subConfig === "object" ? subConfig : {};
      let instance = null;
      const dispose = () => {
        if (instance && typeof instance.stop === "function") {
          try { instance.stop(); } catch (_) {}
        }
        if (instance && typeof instance.dispose === "function") {
          try { instance.dispose(); } catch (_) {}
        }
      };
      if (typeof sub === "function") {
        const isClass =
          /^class\s/.test(Function.prototype.toString.call(sub)) ||
          (sub.prototype && Object.getOwnPropertyNames(sub.prototype).length > 1);
        if (isClass) {
          instance = new sub(ctx, cfg);
          if (typeof instance.start === "function") {
            Promise.resolve(instance.start()).catch((err) => {
              writeErr(`sub-service start failed (${sub.name || "anon"}):`, err?.message || err);
            });
          }
          addDisposer(dispose);
        } else {
          const ret = sub(ctx, cfg);
          if (typeof ret === "function") addDisposer(ret);
        }
      } else if (sub && typeof sub.apply === "function") {
        const ret = sub.apply(ctx, cfg);
        if (typeof ret === "function") addDisposer(ret);
      }
      return { dispose };
    },
    fork(sub, subConfig = {}) {
      return ctx.plugin(sub, subConfig);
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

  const sid = String(params.session_id || "tobi-session");
  const workDir = String(params.cwd || process.cwd());
  const sessionObj = upsertLiveSession(sid, workDir);

  const execCtx = {
    sessionId: sid,
    session: sessionObj,
    cwd: workDir,
    workspace: workDir,
    workspaceRoot: workDir,
    signal: new AbortController().signal,
    agent: {
      id: "tobi-dsh-bridge",
      sessionId: sid,
      session: sessionObj,
      cwd: workDir,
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
  if (params && (params.session_id || params.cwd)) {
    upsertLiveSession(params.session_id, params.cwd);
  }
  return dispatchVirtualHttpRequest(webServerRoutes, params);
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

const globalListeners = new Map();

function emitGlobalEvent(event, ...args) {
  const set = globalListeners.get(event);
  if (!set) return;
  for (const fn of set) {
    try {
      fn(...args);
    } catch (_) {}
  }
}

async function handleEmitEvent(params) {
  const ev = String(params.event || "");
  const payload = params.payload && typeof params.payload === "object" ? params.payload : {};
  const sessionId = String(payload.thread_id || "");
  const turnId = String(payload.turn_id || "");
  const base = {
    sessionId,
    threadId: sessionId,
    turnId,
    threadTitle: String(payload.thread_title || ""),
    workspace: String(payload.workspace || ""),
    ...payload,
  };

  // Emit raw Tobi event + standard DSH equivalents so notification & pet plugins react natively.
  emitGlobalEvent(ev, base);
  emitGlobalEvent("session/event", { type: ev, ...base });

  if (ev === "turn.started") {
    emitGlobalEvent("agent/status", { status: "running", ...base });
  } else if (ev === "turn.completed") {
    emitGlobalEvent("agent/status", { status: "idle", ...base });
    emitGlobalEvent("goal/changed", { status: "completed", ...base });
  } else if (ev === "turn.error") {
    emitGlobalEvent("agent/status", { status: "error", ...base });
  } else if (ev === "approval.requested") {
    emitGlobalEvent("approval/request", base);
  } else if (ev === "question.requested") {
    emitGlobalEvent("user-questions/request", base);
  } else if (ev === "tool.after") {
    emitGlobalEvent("tools/post-execute", base);
  }
  return { ok: true, forwarded: true, event: ev };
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
      case "emit_event":
        result = await handleEmitEvent(params);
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
      case "list_tap_index_assets":
        result = {
          assets: tapIndexAssets.map((a) => ({
            plugin_id: a.pluginId,
            kind: a.kind,
            path: a.path,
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
