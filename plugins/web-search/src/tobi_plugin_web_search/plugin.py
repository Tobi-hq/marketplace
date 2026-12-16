"""``tobi-official/web-search`` — Pluggable Search & Markdown Fetch Plugin."""

from __future__ import annotations

import asyncio
from typing import Any

from tobi_plugin_sdk import (
    CommandContext,
    CommandResult,
    PluginApp,
    ToolContext,
    ToolResult,
)

from .html_md import truncate_text, validate_public_http_url, wrap_untrusted_web_content
from .providers import (
    CooldownTracker,
    ProviderCallError,
    SearchResult,
    configured_secrets_summary,
    run_fetch,
    run_search,
)

app = PluginApp(
    plugin_id="tobi-official/web-search",
    name="Web Search & Fetch",
    version="0.1.0",
)

_COOLDOWNS = CooldownTracker()


def _format_search_results(
    *,
    query: str,
    provider: str,
    results: list[SearchResult],
    max_content_chars: int,
) -> str:
    if not results:
        return f"No results returned by {provider} for query: {query!r}"

    per_item_limit = max(512, max_content_chars // max(1, min(len(results), 4)))
    lines: list[str] = [f"Search provider: {provider} | Results: {len(results)} | Query: {query}"]
    for idx, item in enumerate(results, 1):
        lines.append("")
        lines.append(f"## {idx}. {item.title or item.url}")
        meta_parts = [f"URL: {item.url}"]
        if item.site_name:
            meta_parts.append(f"Site: {item.site_name}")
        if item.date:
            meta_parts.append(f"Date: {item.date}")
        if item.authority is not None and item.authority >= 0:
            meta_parts.append(f"Authority: {item.authority}/4")
        if item.score is not None:
            meta_parts.append(f"Score: {item.score:.2f}")
        lines.append(" | ".join(meta_parts))

        excerpt = item.summary or item.snippet
        if excerpt:
            lines.append(excerpt)
        if item.content:
            clipped, _ = truncate_text(item.content, per_item_limit)
            lines.append(f"\nContent:\n{clipped}")
    return "\n".join(lines)


@app.tool(
    name="web_search",
    description=(
        "Search the live web using pluggable search backends (DeepSeek Search, Tavily, Exa, "
        "Brave, SearXNG, or DuckDuckGo fallback). Returns structured links, dates, and "
        "concise summaries inside untrusted-data boundaries."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Search query (supports operators such as site:, -site:, lang:, after:, before: on supported backends).",
            },
            "count": {
                "type": "integer",
                "minimum": 1,
                "maximum": 20,
                "description": "Maximum number of results to return.",
            },
            "need_content": {
                "type": "boolean",
                "default": False,
                "description": "Whether to include page body excerpts when supported (for example DeepSeek/Tavily/Exa).",
            },
            "ori_question": {
                "type": "string",
                "description": "Optional original user question for intent-aware search backends (such as DeepSeek).",
            },
            "provider": {
                "type": "string",
                "enum": [
                    "auto",
                    "deepseek",
                    "tavily",
                    "exa",
                    "brave",
                    "searxng",
                    "duckduckgo",
                ],
                "description": "Optional override for the search backend.",
            },
        },
        "required": ["query"],
    },
)
async def web_search(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    query = str(args.get("query") or "").strip()
    if not query:
        return ToolResult(ok=False, error="query is required", exit_code=1)

    count = args.get("count")
    need_content = bool(args.get("need_content", False))
    ori_question = str(args.get("ori_question") or "").strip() or None
    provider_override = str(args.get("provider") or "").strip() or None
    max_content_chars = int(ctx.get_setting("max_content_chars", 16000) or 16000)

    try:
        provider_used, results, attempts = await asyncio.to_thread(
            run_search,
            query,
            settings=ctx.settings,
            secrets=ctx.secrets,
            count=int(count) if count is not None else None,
            need_content=need_content,
            ori_question=ori_question,
            provider_override=provider_override,
            cooldowns=_COOLDOWNS,
        )
    except ProviderCallError as exc:
        return ToolResult(
            ok=False,
            error=str(exc),
            exit_code=1,
            data={
                "provider": exc.provider,
                "reason": exc.reason,
                "status_code": exc.status_code,
            },
        )

    formatted = _format_search_results(
        query=query,
        provider=provider_used,
        results=results,
        max_content_chars=max_content_chars,
    )
    wrapped = wrap_untrusted_web_content(formatted, source=f"web_search:{provider_used}")
    return ToolResult(
        ok=True,
        output=wrapped,
        data={
            "provider": provider_used,
            "query": query,
            "count": len(results),
            "attempts": attempts,
            "urls": [r.url for r in results if r.url],
        },
    )


@app.tool(
    name="web_fetch",
    description=(
        "Fetch a public http(s) webpage as clean Markdown. Uses configured cloud fetchers "
        "(DeepSeek Fetch, Tavily Extract, Exa Contents, Firecrawl, Jina) with optional "
        "direct HTTP HTML-to-Markdown fallback, while blocking localhost/private SSRF targets."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "Public http:// or https:// URL to fetch.",
            },
            "max_chars": {
                "type": "integer",
                "minimum": 500,
                "maximum": 100000,
                "description": "Maximum character length of returned Markdown.",
            },
            "provider": {
                "type": "string",
                "enum": [
                    "auto",
                    "deepseek",
                    "tavily",
                    "exa",
                    "firecrawl",
                    "jina",
                    "direct",
                ],
                "description": "Optional override for the fetch backend.",
            },
        },
        "required": ["url"],
    },
)
async def web_fetch(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    raw_url = str(args.get("url") or "").strip()
    try:
        validate_public_http_url(raw_url, resolve_dns=False)
    except ValueError as exc:
        return ToolResult(
            ok=False,
            error=str(exc),
            exit_code=1,
            data={"reason": "ssrf_blocked"},
        )

    max_chars = args.get("max_chars")
    provider_override = str(args.get("provider") or "").strip() or None

    try:
        fetched, attempts = await asyncio.to_thread(
            run_fetch,
            raw_url,
            settings=ctx.settings,
            secrets=ctx.secrets,
            provider_override=provider_override,
            max_chars=int(max_chars) if max_chars is not None else None,
            cooldowns=_COOLDOWNS,
        )
    except ValueError as exc:
        return ToolResult(ok=False, error=str(exc), exit_code=1, data={"reason": "ssrf_blocked"})
    except ProviderCallError as exc:
        return ToolResult(
            ok=False,
            error=str(exc),
            exit_code=1,
            data={
                "provider": exc.provider,
                "reason": exc.reason,
                "status_code": exc.status_code,
            },
        )

    header = f"# {fetched.title}\n" if fetched.title else ""
    body = f"Source URL: {fetched.url}\nProvider: {fetched.provider}\n\n{header}{fetched.content}"
    wrapped = wrap_untrusted_web_content(body, source=fetched.url)
    return ToolResult(
        ok=True,
        output=wrapped,
        data={
            "url": fetched.url,
            "title": fetched.title,
            "provider": fetched.provider,
            "truncated": fetched.truncated,
            "attempts": attempts,
        },
    )


@app.command(
    name="websearch",
    description="Show configured web search/fetch status or run a quick query.",
    aliases=("ws",),
)
async def websearch_command(ctx: CommandContext, args: str | dict[str, Any]) -> CommandResult:
    raw_args = args.strip() if isinstance(args, str) else str(args.get("query") or "").strip()
    if not raw_args:
        secrets_state = configured_secrets_summary(ctx.secrets)
        configured = [k for k, ok in secrets_state.items() if ok]
        cooldowns = _COOLDOWNS.status_snapshot()
        lines = [
            f"search_provider: {ctx.get_setting('search_provider', 'auto')}",
            f"fetch_provider: {ctx.get_setting('fetch_provider', 'auto')}",
            f"allow_direct_fallback: {bool(ctx.get_setting('allow_direct_fallback', True))}",
            f"configured_keys: {', '.join(configured) if configured else 'none (using DuckDuckGo/direct fallback)'}",
            f"cooldowns: {cooldowns or 'none'}",
        ]
        return CommandResult(
            ok=True,
            output="\n".join(lines),
            data={
                "search_provider": ctx.get_setting("search_provider", "auto"),
                "fetch_provider": ctx.get_setting("fetch_provider", "auto"),
                "secrets": secrets_state,
                "cooldowns": cooldowns,
            },
        )

    try:
        provider_used, results, attempts = await asyncio.to_thread(
            run_search,
            raw_args,
            settings=ctx.settings,
            secrets=ctx.secrets,
            cooldowns=_COOLDOWNS,
        )
    except ProviderCallError as exc:
        return CommandResult(ok=False, error=str(exc), data={"reason": exc.reason})

    max_content_chars = int(ctx.get_setting("max_content_chars", 16000) or 16000)
    formatted = _format_search_results(
        query=raw_args,
        provider=provider_used,
        results=results,
        max_content_chars=max_content_chars,
    )
    return CommandResult(
        ok=True,
        output=formatted,
        data={"provider": provider_used, "count": len(results), "attempts": attempts},
    )


__all__ = ["app", "web_fetch", "web_search", "websearch_command"]
