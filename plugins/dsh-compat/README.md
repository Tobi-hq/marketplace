# `tobi-official/dsh-compat` — Sandboxed DeepSeek Harness (`dsh`) Bridge

A lightweight, **Stable Tier (`plugin_api = "1"`)** Tobi Marketplace plugin that lets you run pinned-ABI DeepSeek Harness (`dsh`) plugins inside an isolated Node.js child process—without bundling a heavy Node binary or exposing host credentials.

## Why This Architecture?

- **Zero Bundled Node Binary:** Ships only the thin Python bridge (`tobi_plugin_sdk`) and a zero-dependency Cordis v1 worker (`runtime/dsh_worker.mjs`). Install the plugin from the Tobi Marketplace, then point `node_executable` in the **Plugin Settings** page to your local Node.js (>= 20) binary (or leave empty to auto-discover from `PATH`).
- **Host Environment Scrubbing:** The isolated worker never receives `OPENAI_*`, `ANTHROPIC_*`, `GEMINI_*`, `DEEPSEEK_*`, `GITHUB_TOKEN`, `AWS_*`, or `TOBI_PAIRING_TOKEN`. Secrets are forwarded only when explicitly configured via `[secrets.DSH_PLUGIN_SECRET]`.
- **SHA-256 Trust Pinning:** External `dsh.bundle` directories, `cordis.patch.yml` overlays, and `.mjs` modules are statically audited and pinned by SHA-256 (`/dsh trust <path>`) before execution. Any file modification invalidates the pin.
- **KV-Cache & UI Safety:** Mid-session dynamic tool mutations are blocked after `apply(ctx)` finishes (requiring `/reload --apply`), and `ctx.ui.register(...)` views are translated into Tobi's safe **Declarative UI (`PluginUiTree` v1)** inside the `inspector_tab` slot.

## Quick Usage (GUI & Slash Commands)

In **Tobi Desktop**, open the **dsh Bridge** inspector tab (`dsh-bridge-panel`) to enter an npm package name or local path and click **Install (`npm --ignore-scripts`)**, **Audit**, **Trust & Load**, **Import Theme (Zero JS)**, or **Unload** directly from the UI.

You can also drive the exact same flow from `/dsh` slash commands:

```text
/dsh status                          # Check Node.js/npm detection, pinned ABI, and worker state
/dsh install dsh-email-reader        # Install npm package into ~/.tobi/dsh-bundles with --omit=dev --ignore-scripts
/dsh audit ./path/to/dsh-plugin      # Inspect SHA-256, ABI version, and sensitive APIs
/dsh trust ./path/to/dsh-plugin      # Pin SHA-256 digest
/dsh load  ./path/to/dsh-plugin      # Load into the isolated Cordis v1 worker
/dsh list                            # List loaded plugins and bridged tools
/dsh run   get_text_stats {"text":"hello tobi"}
/dsh import-theme ./path/to/dsh-theme [dark|light]  # Zero-JS static theme token conversion
/dsh unload my-custom-tool           # Trigger Cordis dispose hooks and unload cleanly
```

## Compatibility Boundaries (Honest Scope)

Tobi intentionally enforces strict isolation rather than running arbitrary scripts inside the host DOM, main process, or npm `postinstall` hooks:

| `dsh` Plugin Category | Status in `dsh-compat` | How It Works |
|---|---|---|
| **Tool & Command Plugins** (`ctx.tools.register`, `defineTool`, `@deepseek-ai/schemastery`, `cordis.patch.yml` + `exports`) | **Supported** | Runs in isolated Node.js child worker with scrubbed host env, SHA-256 trust pinning, and frozen toolset KV-cache guard |
| **Packages with Third-Party npm Dependencies** (e.g. `dsh-email-reader` + `imapflow`) | **Supported via `/dsh install` or GUI Install** | Installed into isolated `~/.tobi/dsh-bundles/<pkg>/` with `--omit=dev --ignore-scripts` (no `postinstall` execution, zero pollution of Tobi's Python env) |
| **Declarative Status Views** (`ctx.ui.register`) | **Supported** | Translated into Tobi `PluginUiTree` v1 cards inside `inspector_tab` |
| **Theme Bundles** (`tokens.json` / `theme.css`) | **Static Import (`/dsh import-theme`)** | Zero-JS extraction of `--dsw-alias-*` / CSS hex tokens into pure-data Tobi theme JSON (never executes `client.js` DOM injection) |
| **Host-DOM Overlays & External Electron Desktop Pets** (`dsh.client` DOM mutation, `@deepseek-ai/dsh-llm` bus, `child_process` spawning separate Electron windows) | **Intentionally Not Supported** | Blocked by Tobi's security boundary; use native Tobi `<iframe sandbox="allow-scripts">` WebView plugins instead |

## Supported `dsh` Formats (Pinned ABI v1)

1. **`dsh.bundle` directory** (`package.json` with `dsh.manifestVersion: 1` and `dsh.bundle.patch` -> `cordis.patch.yml`, or `main`)
2. **Standalone `cordis.patch.yml`** (`- insert: [{ id, name, config }]`)
3. **Direct ESM / CJS plugin module** (`.mjs` / `.js` / `.cjs`) exporting `apply(ctx, config)` (built-in virtual shims for `@deepseek-ai/dsh-tools` and `@deepseek-ai/cordis` included)
