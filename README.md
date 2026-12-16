# Tobi Official Plugin Marketplace

Official federated Git plugin marketplace (`index.json` schema v1) for [Tobi](https://github.com/Tobi-hq/tobi).

## Included Official Plugins

| Plugin ID | Name | Version | Description |
|---|---|---|---|
| `tobi-official/web-search` | Web Search & Fetch | `0.1.0` | Pluggable web search (`web_search`) and Markdown page fetching (`web_fetch`) supporting DeepSeek Search/Fetch, Tavily, Exa, Brave, Firecrawl, Jina, SearXNG, DuckDuckGo, and SSRF-guarded direct HTTP fallback. |

## Install in Tobi

This repository is registered by default as the `official` marketplace source in Tobi (`https://github.com/tobi-hq/marketplace.git`):

1. **Tobi Desktop**: Open **Plugins -> Marketplace**, click **Sync**, search for `web-search`, and click **Install**.
2. **Tobi CLI**:
   ```bash
   tobi marketplace sync
   tobi plugin install tobi-official/web-search
   ```

## Repository Layout

- `index.json` — Canonical Marketplace v1 index with pinned Git commits and `sha256_manifest` digests.
- `plugins/<name>/` — Official lightweight Stable Tier (`plugin_api = "1"`) plugins.
- `scripts/build_index.py` — Generates and validates `index.json` against `plugins/*/tobi-plugin.toml`.

## License

Licensed under the [Apache License 2.0](LICENSE) — see [NOTICE](NOTICE) for attribution details.
