# ChatGPT Subscription (Codex) — Tobi provider plugin

A Stable Tier Tobi provider plugin (`plugin_api = "1"`) that lets you sign in with
a **ChatGPT Plus / Pro subscription** and use Codex models inside Tobi through
Tobi's own native `openai_responses` transport.

No OpenAI API key is required — the plugin performs the same OAuth PKCE sign-in
flow as the Codex desktop/CLI client and points Tobi at the ChatGPT Codex
backend (`https://chatgpt.com/backend-api/codex`).

> Not affiliated with OpenAI. Uses the public Codex OAuth client and may need
> updating if OpenAI changes its endpoints or request format.

## Install

### Official Marketplace (recommended)

In **Tobi Desktop**, open **Plugins -> Marketplace -> Sync**, search for `chatgpt-subscription`, and click **Install** (or run via CLI):

```bash
tobi marketplace sync
tobi plugin install tobi-official/chatgpt-subscription -y
tobi plugin reload
```

### Local source install

```bash
tobi plugin install --local ./plugins/chatgpt-subscription -y
tobi plugin reload
```

Or, if you are already inside Tobi, run `/reload` in chat after installing. Start
a new thread (or `/reload --apply`) so the provider catalog picks up the plugin.

The plugin requests only:

- `permissions.provider_register = true` (to register a model provider)
- `permissions.network_hosts = ["auth.openai.com", "chatgpt.com", "api.openai.com"]`
  (plugin-side OAuth, model-discovery and quota calls; inference itself is
  performed by Tobi core)

## Sign in

1. Open Tobi's provider / model settings and select **ChatGPT Subscription
   (Codex)** (`provider_id = "chatgpt-subscription"`).
2. Choose **Sign in** (OAuth PKCE). Tobi opens the OpenAI authorize page in your
   browser.
3. Sign in with your ChatGPT account and approve access.
4. The browser is redirected to `http://localhost:1455/auth/callback`, which
   Tobi listens on, and the plugin exchanges the code for tokens.

If Tobi could not bind the local callback port (e.g. port 1455 is already in
use), the flow falls back to manual paste: finish signing in, copy the full
`http://localhost:1455/auth/callback?code=...&state=...` URL from the browser
address bar (even if the page fails to load), and paste it into Tobi.

`auth_start` sets `callback_host = "localhost"`: newer Tobi cores bind
`127.0.0.1:1455` **and** best-effort `::1:1455` (dual-stack) and report
`http://localhost:1455/auth/callback` as the callback URL. Older Tobi builds
ignore the field and bind `127.0.0.1` only — the plugin works with both.

Tokens are stored encrypted by Tobi core in its OAuth credential store under
`__oauth__:chatgpt-subscription`. Access tokens are refreshed automatically
(single-flight, with a 60 s skew) and a 401 triggers a single refresh + retry.

## Models

The manifest defaults to `gpt-6.3-astra`. When signed in, the plugin queries
the Codex backend model catalog
(`GET /backend-api/codex/models?client_version=…`, which requires a
`client_version >= 1.0.0`; older versions receive `{"models": []}`). The
catalog is filtered the same way Codex CLI does it:

- `visibility` other than `list` is hidden (`gpt-reserve`,
  `codex-auto-review`, retiring legacy models);
- models whose `available_in_plans` does not include your ChatGPT plan
  (`plus`, `pro`, …) are skipped.

Current catalog (also used as the built-in fallback when discovery is
unavailable):

- `gpt-6.3-astra`, `gpt-6.2-astra`, `gpt-6.2-sol`
- `gpt-6.1-terra`, `gpt-6.1-sol`
- `gpt-6-astra`, `gpt-6-sol`, `gpt-6-luna`, `gpt-5.6-luna`

You can disable remote discovery with the `remote_model_discovery` setting.

## Quota / usage reporting

The plugin implements `ProviderPlugin.get_quota()` (Tobi `provider.quota` RPC,
shown in newer Tobi builds' telemetry/quota UI):

1. Calls `GET <api_base>/usage` with your OAuth token for a fresh snapshot
   (`plan_type`, `rate_limit.primary_window` = 5h, `secondary_window` = 7d,
   credits/spend notes).
2. Falls back to the passively captured `x-codex-*` response headers that Core
   forwards in `req.response_headers` when the live call is disabled or fails.
3. Returns `supported = false` when neither source has data.

Set `live_quota = false` to skip the network call and only use captured headers.
On Tobi builds without `provider.quota` the method is dormant (and the plugin
still loads because the quota DTOs are imported defensively).

## Settings

| Setting | Type | Default | Purpose |
|---|---|---|---|
| `remote_model_discovery` | boolean | `true` | Try Codex model listing before falling back to the built-in catalog |
| `api_base` | string | `https://chatgpt.com/backend-api/codex` | Codex backend base URL |
| `proxy_url` | string | `""` | Optional HTTP(S) proxy for plugin-side OAuth/model-discovery calls; empty = system/env proxy |
| `timeout_s` | integer | `30` | Timeout for plugin-side HTTP calls |
| `client_version` | string | `1.0.0` | Version reported in `User-Agent: codex_cli_rs/<version>` and the model-discovery query. Values below `1.0.0` are clamped to `1.0.0` because the Codex `/models` endpoint returns an empty catalog for older versions. |
| `live_quota` | boolean | `true` | Call `GET /backend-api/codex/usage` for fresh quota when Tobi asks; fall back to captured `x-codex-*` headers otherwise |

> **Network note:** Tobi core performs the actual model requests from the app
> process, so make sure Tobi itself can reach `chatgpt.com` (system proxy,
> TUN mode, or `HTTPS_PROXY`/`ALL_PROXY` in the environment that launches Tobi).
> `proxy_url` in this plugin only covers the plugin worker's own OAuth and
> model-discovery calls.

## How it works

- **OAuth** (`oauth.py`, pure stdlib)
  - PKCE S256 verifier/challenge and random `state`.
  - Authorize URL: `https://auth.openai.com/oauth/authorize` with the Codex
    client id, `scope=openid profile email offline_access`,
    `id_token_add_organizations=true`, `codex_cli_simplified_flow=true`,
    `originator=codex_cli_rs`, redirect `http://localhost:1455/auth/callback`.
  - `AuthStartResult` asks Tobi's loopback server for port `1455` and path
    `/auth/callback` with `callback_mode = "both"` (automatic loopback + manual
    paste fallback).
  - Token exchange / refresh against `https://auth.openai.com/oauth/token`
    (JSON grant bodies, `client_id = app_EMoamEEZ73f0CkXaXp7hrann`).
  - Account id (`chatgpt_account_id`) and e-mail are extracted from the
    `id_token` / `access_token` JWT claims.
  - Refresh tokens rotate: the new refresh token is returned so Tobi persists it;
    if the response omits one, the previous token is kept.
- **Model catalog** (`list_models`)
  - Remote discovery via `<api_base>/models?client_version=1.0.0`, mapped from
    `slug` / `display_name` / `context_window`, with `visibility` and
    `available_in_plans` filtering.
  - Falls back to the built-in catalog above if the request fails or returns
    an empty list.
- **Quota** (`get_quota`, `oauth.parse_quota_usage_payload` / `parse_quota_headers`)
  - Live `GET <api_base>/usage` snapshot + `x-codex-*` header fallback.
  - Normalizes to `ProviderQuotaResult(supported, plan_label, windows=[
    QuotaWindow(label, used_percent, remaining_percent, unit="%", reset_at)],
    note, fetched_at, cache_ttl_s=60)`. Window labels (`5h`, `7d`, …) are derived
    from `limit_window_seconds` / `window-minutes`.
- **Tier A `native_adapter`** (`plugin.py`)
  - `resolve_request` returns `protocol = "openai_responses"`,
    `api_base = <codex base>`, and headers:
    `Authorization`, `chatgpt-account-id`, `OpenAI-Beta: responses=experimental`,
    `originator: codex_cli_rs`, a Codex `User-Agent`, and a sticky `session_id`
    derived from Tobi's `cache_key` / `thread_id`.
  - `protocol_options` shape Tobi's native payload for the Codex backend:
    `force_stream`, `force_store_false`, `instructions_from_system`,
    `strip_body_keys` (drops `max_output_tokens`, `temperature`, `top_p`,
    `presence_penalty`, `frequency_penalty`), and `endpoint_path = "/responses"`.
    Reasoning effort, encrypted reasoning include, `prompt_cache_key`, and tool
    definitions are left to Tobi's native Responses transport.
- **Isolation**: only `tobi_plugin_sdk` is imported; `oauth.py` has zero
  third-party or SDK imports and is unit-testable with stock Python.

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `OpenAI request ... failed (403): unsupported_country_region_territory` | Your network region cannot reach OpenAI. Enable your proxy/VPN (and configure Tobi's process proxy as above). |
| Browser callback page cannot be reached | Port 1455 is blocked or `localhost` does not resolve. Paste the callback URL into Tobi instead. |
| `Failed to bind local OAuth callback port` | Something else is using 1455. Free the port; the manual-paste fallback also remains available. |
| `invalid_grant` on refresh | Session was revoked/expired. Sign out and sign in again. |
| Model list looks stale (e.g. old `gpt-5.1-*` entries) | Tobi caches the last `provider.models` result in `~/.tobi/config.toml` under `[provider_models] chatgpt-subscription`. Reinstall the plugin, run `tobi plugin reload`, then reopen/refresh the model picker (or delete that line from `config.toml`) to re-run discovery. |
| Model list falls back to built-ins | Ensure `chatgpt.com` is reachable, `remote_model_discovery = true`, and `client_version >= 1.0.0`. |

## Changelog

- **0.3.0** — Aligned with the updated provider API docs: `callback_host =
  "localhost"` (dual-stack loopback), `get_quota()` quota reporting via
  `/backend-api/codex/usage` + captured `x-codex-*` header fallback, new
  `live_quota` setting. Backward compatible with older Tobi builds.
- **0.2.0** — Default model → `gpt-6.3-astra`; model discovery fixed (client
  version bumped to `1.0.0`, `visibility`/`available_in_plans` filtering,
  `display_name` mapping); built-in fallback catalog refreshed to the GPT-6.x
  generation.
- **0.1.0** — Initial OAuth PKCE + Codex backend provider.

## Development / tests

```bash
cd tobi-plugin-chatgpt
# Stock Python (no Tobi SDK):
python3 -m unittest discover -s tests -v

# With the bundled SDK (newer Tobi builds expose `tobi plugin sdk-path`):
PYTHONPATH="$(tobi plugin sdk-path)" pytest
```

`tests/test_oauth.py` and `tests/test_manifest.py` run with a stock Python 3.11+.
`tests/test_plugin_contract.py` runs automatically when `tobi_plugin_sdk` is
importable and is skipped otherwise.

## Compatibility

- Works on Tobi builds with the original `provider plugin v1` SDK
  (e.g. `0.1.0.20261217+g8146cf6`): `callback_host` is ignored by old cores and
  `get_quota` falls back to a `model_dump()`-compatible shim.
- On newer builds (provider API doc update: dual-stack `localhost` loopback,
  `provider.quota` / `get_quota`): full quota reporting and exact
  `http://localhost:1455/auth/callback` binding.
