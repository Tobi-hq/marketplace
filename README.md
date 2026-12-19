# Tobi Official Plugin Marketplace

Official federated Git plugin marketplace (`index.json` schema v1) for [Tobi](https://github.com/Tobi-hq/tobi).

## Included Official Plugins

| Plugin ID | Name | Version | Description |
|---|---|---|---|
| `tobi-official/web-search` | Web Search & Fetch | `0.1.0` | Pluggable web search (`web_search`) and Markdown page fetching (`web_fetch`) supporting DeepSeek Search/Fetch, Tavily, Exa, Brave, Firecrawl, Jina, SearXNG, DuckDuckGo, and SSRF-guarded direct HTTP fallback. |
| `tobi-official/chatgpt-subscription` | ChatGPT Subscription (Codex) | `0.3.0` | Sign in with a ChatGPT Plus/Pro subscription via OAuth PKCE and use Codex models through Tobi's native OpenAI Responses transport with live quota reporting. |
| `tobi-official/instaade` | InstaADE · InstaBox | `0.5.0` | Manage InstaBox cloud sandboxes with a bilingual (EN/ZH) WebView console, hardware & online disk resizing, live status monitor, port forwarding, file sync telemetry, interactive topology, and cloud PTY. |

## Install in Tobi

This repository is registered by default as the `official` marketplace source in Tobi (`https://github.com/tobi-hq/marketplace.git`):

1. **Tobi Desktop**: Open **Plugins -> Marketplace**, click **Sync**, search for `web-search`, `chatgpt-subscription`, or `instaade` / `InstaBox`, and click **Install**.
2. **Tobi CLI**:
   ```bash
   tobi marketplace sync
   tobi plugin install tobi-official/web-search
   tobi plugin install tobi-official/chatgpt-subscription
   tobi plugin install tobi-official/instaade
   ```

## Repository Layout

- `index.json` — Canonical Marketplace v1 index with pinned Git commits and `sha256_manifest` digests.
- `plugins/<name>/` — Official lightweight Stable Tier (`plugin_api = "1"`) plugins.
- `scripts/build_index.py` — Generates and validates `index.json` against `plugins/*/tobi-plugin.toml`.

## License

Licensed under the [Apache License 2.0](LICENSE) — see [NOTICE](NOTICE) for attribution details.
