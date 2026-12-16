# Tobi Web Search & Fetch Plugin (`tobi-official/web-search`)

Pluggable Stable Tier plugin (`plugin_api = "1"`, zero third-party Python dependencies) adding `web_search`, `web_fetch`, and `/websearch`.

## Supported Providers

### Search (`web_search`)
- **DeepSeek Search** (`POST https://api.deepseek.com/v1/tools/search`, `DEEPSEEK_API_KEY`)
- **Tavily** (`TAVILY_API_KEY`)
- **Exa** (`EXA_API_KEY`)
- **Brave Search** (`BRAVE_API_KEY`)
- **SearXNG** (self-hosted `searxng_url`)
- **DuckDuckGo** (zero-key fallback)

### Fetch (`web_fetch`)
- **DeepSeek Fetch** (`POST https://api.deepseek.com/v1/tools/fetch`, `DEEPSEEK_API_KEY`)
- **Tavily Extract** (`TAVILY_API_KEY`)
- **Exa Contents** (`EXA_API_KEY`)
- **Firecrawl Scrape** (`FIRECRAWL_API_KEY`)
- **Jina Reader** (optional `JINA_API_KEY`)
- **Direct HTTP** (`allow_direct_fallback = true`, SSRF-guarded HTML-to-Markdown fallback)

## Installation

### Tobi Desktop
1. Open **Plugins** -> `+` -> **Install local plugin** (or **本地安装**).
2. Select the `plugins/web-search` directory and approve permissions.
3. Open **Settings** on `Web Search & Fetch` and enter `DEEPSEEK_API_KEY` (or Tavily/Exa/Brave/Firecrawl) or set `searxng_url`.
4. Start a **New Thread** (or run `/reload --apply`) so the frozen toolset picks up `web_search` and `web_fetch`.

### Tobi CLI
```bash
tobi plugin install --local /path/to/tobi/plugins/web-search
```
