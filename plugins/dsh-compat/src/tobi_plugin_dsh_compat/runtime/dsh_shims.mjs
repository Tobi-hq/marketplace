/**
 * Virtual ESM module shims for pinned-ABI DeepSeek Harness (@deepseek-ai/*) packages.
 * Keeps community dsh bundles running inside Tobi's isolated worker without touching
 * host ~/.dsh paths or leaking host credentials.
 */

import module from "node:module";

const DSH_TOOLS_SHIM_SOURCE = `
export function defineTool(def) {
  if (!def || typeof def !== "object" || !def.name) {
    throw new TypeError("defineTool requires an object with 'name'");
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
        if (typeof sub === "function") out[k] = sub(src[k]);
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
  fn.description = (d) => { fn.meta.description = String(d || ""); return fn; };
  fn.required = () => { fn.meta.required = true; return fn; };
  fn.role = (r) => { fn.meta.role = r; return fn; };
  fn.min = (v) => { fn.meta.min = v; return fn; };
  fn.max = (v) => { fn.meta.max = v; return fn; };
  fn.step = (v) => { fn.meta.step = v; return fn; };
  fn.pattern = (p) => { fn.meta.pattern = String(p); return fn; };
  fn.hidden = () => { fn.meta.hidden = true; return fn; };
  fn.disabled = () => { fn.meta.disabled = true; return fn; };
  fn.deprecated = () => { fn.meta.deprecated = true; return fn; };
  fn.experimental = () => { fn.meta.experimental = true; return fn; };
  fn.computed = () => fn;
  fn.loose = () => proxy;
  fn.strict = () => proxy;
  const proxy = new Proxy(fn, {
    get(target, prop, receiver) {
      if (prop in target || typeof prop === "symbol" || prop === "then" || prop === "toJSON") {
        return Reflect.get(target, prop, receiver);
      }
      return () => proxy;
    },
  });
  return proxy;
}

const Schema = {
  any: () => makeSchema("any"),
  string: () => makeSchema("string"),
  number: () => makeSchema("number"),
  natural: () => makeSchema("natural"),
  percent: () => makeSchema("percent"),
  boolean: () => makeSchema("boolean"),
  const: (v) => makeSchema("const", { value: v }),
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
export class HarnessError extends Error {
  constructor(message, code = "HARNESS_ERROR", details = undefined) {
    super(String(message || "HarnessError"));
    this.name = "HarnessError";
    this.code = code;
    this.details = details;
  }
}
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
  HarnessError,
  BlockAssembler,
  ReasoningEffortId,
  createUserMessage,
  createAssistantMessage,
};
`;

const SANDBOX_SHIM_SOURCE = `
export function writableRoots(cfg) {
  if (cfg && Array.isArray(cfg.writableRoots)) return cfg.writableRoots;
  return [];
}
export function isPathWritable() { return false; }
export default { writableRoots, isPathWritable };
`;

const SKILL_SHIM_SOURCE = `
export const BUNDLED_SKILL_RANK = 100;
export const USER_SKILL_RANK = 200;
export default { BUNDLED_SKILL_RANK, USER_SKILL_RANK };
`;

const TOOLS_PIPELINE_SHIM_SOURCE = `
export class AgentToolRegistry {
  constructor() { this._tools = new Map(); }
  register(t) { if (t && t.name) this._tools.set(t.name, t); return () => {}; }
  list() { return Array.from(this._tools.values()); }
}
export default { AgentToolRegistry };
`;

const SESSION_SHIM_SOURCE = `
export const SessionId = (v) => String(v || "");
export function isSessionId(v) { return typeof v === "string" && v.length > 0; }
export default { SessionId, isSessionId };
`;

const VIRTUAL_SHIMS = {
  "@deepseek-ai/dsh-tools": { url: "dsh-shim://dsh-tools", source: DSH_TOOLS_SHIM_SOURCE },
  "@deepseek-ai/dsh-tools/pipeline": { url: "dsh-shim://dsh-tools-pipeline", source: TOOLS_PIPELINE_SHIM_SOURCE },
  "@deepseek-ai/cordis": { url: "dsh-shim://cordis", source: CORDIS_SHIM_SOURCE },
  "@deepseek-ai/schemastery": { url: "dsh-shim://schemastery", source: SCHEMASTERY_SHIM_SOURCE },
  "@deepseek-ai/dsh-home-paths": { url: "dsh-shim://dsh-home-paths", source: HOME_PATHS_SHIM_SOURCE },
  "@deepseek-ai/dsh-credentials": { url: "dsh-shim://dsh-credentials", source: CREDENTIALS_SHIM_SOURCE },
  "@deepseek-ai/dsh-llm": { url: "dsh-shim://dsh-llm", source: LLM_SHIM_SOURCE },
  "@deepseek-ai/dsh-sandbox": { url: "dsh-shim://dsh-sandbox", source: SANDBOX_SHIM_SOURCE },
  "@deepseek-ai/dsh-skill": { url: "dsh-shim://dsh-skill", source: SKILL_SHIM_SOURCE },
  "@deepseek-ai/dsh-session": { url: "dsh-shim://dsh-session", source: SESSION_SHIM_SOURCE },
};

const VIRTUAL_SHIMS_BY_URL = Object.fromEntries(
  Object.values(VIRTUAL_SHIMS).map((v) => [v.url, v.source])
);

export function registerVirtualShims() {
  if (typeof module.registerHooks !== "function") return;
  module.registerHooks({
    resolve(specifier, context, nextResolve) {
      const shim = VIRTUAL_SHIMS[specifier];
      if (shim) {
        return { url: shim.url, shortCircuit: true };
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
