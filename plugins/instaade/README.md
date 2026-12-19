# InstaADE · InstaBox for Tobi (`0.5.0`)

> **Language:** English · [简体中文](README.zh-CN.md)

Standalone Tobi Stable Tier v1 plugin (`tobi-official/instaade`) for managing [InstaBox](https://instabox.sh) cloud sandboxes. Built on the InstaBox v1 API and machine lifecycle from [InsForge/instaADE](https://github.com/InsForge/instaADE/tree/45e8064ac565a428a2c610973d5ccc9cc3ed8328), rewritten in Python with `tobi-plugin-sdk`. Licensed under MIT (see [LICENSE](LICENSE)).

## Highlights

- **Bilingual WebView Console (EN / 简体中文)**: Automatically follows Tobi Desktop's UI locale (`tobi:context`) with a one-click `EN / 中文` switcher in the topbar. Locale strings live in separate human-editable YAML files under `locales/en.yaml` and `locales/zh-CN.yaml`.
- **Direct Target Picker (`Tobi 0.1.9+`)**: Implements `SandboxBackend.list_targets` so you can pick an InstaBox machine (name, state, specs) directly in the New Thread sandbox selector or Automations `sandbox_config`.
- **Interactive Cloud Terminal / PTY (`Tobi 0.1.7+`, macOS/Linux)**: Issues short-lived 1-hour SSH tokens via `POST /v1/machines/{id}/ssh-tokens`, pins the gateway host key against `hostKeyFingerprint` via `ssh-keyscan`, and revokes the token automatically on close/unload.
- **Fast Session Startup & Native Git Checkpoints**: Single-round-trip remote health check with 60s cache, native `checkpoint_create` / `checkpoint_restore` in one remote command, and graceful handling of non-Git directories.
- **Full Observability in the Left Rail**:
  - **Instance Cards & Hardware/Disk Resize**: Start, suspend, resume, select, rename, stop, delete, create machines by template & CPU/memory size, grow `/data` disk online without restart, and resize CPU/memory on stopped machines within workspace `allowedSpecs` and `maxDiskGiB` limits.
  - **Live Status Monitor**: Read-only `/proc` sampling every 5s (CPU, memory, disk, load average, uptime, top 8 RSS processes) with 90-sample trend chart.
  - **Port Forwarding**: Private `127.0.0.1` SSH tunnels via official `instabox port-forward` CLI (no public URLs exposed).
  - **File Sync Progress**: Real-time visibility into Tobi Core `core_fallback` proxied file reads, writes, and deletes, with sensitive path protection (`.git`, `.env`, `.ssh`, `.aws`, `.gnupg`, `.venv`, `.npmrc`).
  - **Interactive Topology & Live Logs**: Pan/zoom SVG topology of Local → Plugin → InstaBox API → Machines → Sessions/Tunnels, unified live log stream, and remote log file tailing (last 32 KB under `remote_root`).

## Quick Start

1. **Install**:
   - **Tobi Desktop**: Open **Plugins → Marketplace**, click **Sync**, search for `InstaBox` / `instaade`, and click **Install**.
   - **Tobi CLI**:
     ```bash
     tobi marketplace sync
     tobi plugin install tobi-official/instaade
     ```
2. **Configure API Key**: Save your [InstaBox](https://instabox.sh) `INSTABOX_API_KEY` in **Settings → Plugins → InstaADE · InstaBox** (never paste keys in chat), then run `/reload` or restart Tobi.
3. **Open the Console**: Click **InstaBox** in the left rail to view, create, or select a running Linux machine (`bash` and `python3` required; `git` optional for diffs/checkpoints).
4. **Start a Cloud Thread**: Create a new thread, pick the `instabox` sandbox backend and your target machine with **Full Access**. Default `remote_root` is `/data/workspace`.

## Slash Commands

```text
/instabox list
/instabox templates
/instabox create demo [TEMPLATE_ID]
/instabox use MACHINE_ID
/instabox rename MACHINE_ID NEW_NAME
/instabox resize MACHINE_ID [--size VCPUS:MEM_MIB] [--disk GIB]
/instabox suspend MACHINE_ID
/instabox resume MACHINE_ID
/instabox stop MACHINE_ID --confirm
/instabox start MACHINE_ID
/instabox delete MACHINE_ID --confirm
```

## Security & Scope

- Requests are sent strictly over HTTPS to `api.instabox.sh` with redirects disabled; `INSTABOX_API_KEY` is injected by the SDK and scrubbed from error messages and logs.
- The WebView runs in a sandboxed iframe (`connect-src 'none'`, no `allow-same-origin`) and communicates only via Tobi UI Bridge v1 (`ext.tobi-official.instaade.*`).
- Port forwarding listens exclusively on `127.0.0.1` and requires the official `instabox` CLI (`npm install -g instabox`) on the host machine.

## Localization (`locales/`)

UI strings are stored as flat YAML files:
- `locales/en.yaml` — English
- `locales/zh-CN.yaml` — 简体中文

Edit either file directly to refine copy without any build step.

## Verification

```bash
PYTHONPATH="plugins/instaade/src:$(tobi plugin sdk-path)" pytest plugins/instaade/tests -v
ruff check plugins/instaade/
```
