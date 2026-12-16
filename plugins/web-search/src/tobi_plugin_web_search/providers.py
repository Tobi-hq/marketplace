"""Pluggable Search & Fetch adapters with cooldown failover for ``tobi-official/web-search``."""

from __future__ import annotations

import gzip
import html
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .html_md import html_to_markdown, truncate_text, validate_public_http_url

DEFAULT_USER_AGENT = "tobi-web-search/0.1.0"

SEARCH_PROVIDER_PRIORITY: tuple[str, ...] = (
    "deepseek",
    "tavily",
    "exa",
    "brave",
    "searxng",
    "duckduckgo",
)

FETCH_PROVIDER_PRIORITY: tuple[str, ...] = (
    "deepseek",
    "tavily",
    "exa",
    "firecrawl",
    "jina",
    "direct",
)

_PROVIDER_SECRET_MAP: dict[str, str] = {
    "deepseek": "DEEPSEEK_API_KEY",
    "tavily": "TAVILY_API_KEY",
    "exa": "EXA_API_KEY",
    "brave": "BRAVE_API_KEY",
    "firecrawl": "FIRECRAWL_API_KEY",
    "jina": "JINA_API_KEY",
}


@dataclass
class SearchResult:
    """Normalized search hit returned across search providers."""

    title: str
    url: str
    snippet: str = ""
    summary: str = ""
    content: str = ""
    date: str | None = None
    site_name: str | None = None
    score: float | None = None
    authority: int | None = None


@dataclass
class FetchResult:
    """Normalized fetched page payload returned across fetch providers."""

    url: str
    title: str
    content: str
    provider: str
    content_type: str = "text/markdown"
    status_code: int = 200
    truncated: bool = False


class ProviderCallError(RuntimeError):
    """Classified provider error supporting cooldown and waterfall failover."""

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        reason: str = "network_error",
        status_code: int | None = None,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.reason = reason
        self.status_code = status_code
        self.retry_after_s = retry_after_s


class CooldownTracker:
    """In-memory per-provider cooldown registry for 429/quota/5xx failures."""

    def __init__(self) -> None:
        self._until: dict[str, float] = {}

    def is_cooling_down(self, provider: str) -> bool:
        deadline = self._until.get(provider)
        if deadline is None:
            return False
        if time.monotonic() >= deadline:
            self._until.pop(provider, None)
            return False
        return True

    def mark_cooldown(self, provider: str, seconds: float) -> None:
        dur = max(1.0, float(seconds))
        self._until[provider] = time.monotonic() + dur

    def status_snapshot(self) -> dict[str, float]:
        now = time.monotonic()
        active: dict[str, float] = {}
        for prov, deadline in list(self._until.items()):
            rem = deadline - now
            if rem <= 0:
                self._until.pop(prov, None)
            else:
                active[prov] = round(rem, 1)
        return active


def _build_ssl_context() -> ssl.SSLContext:
    """Build a platform-trusted SSLContext (handles frozen macOS truststore fallback)."""
    try:
        import truststore  # type: ignore[import-not-found]

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:  # noqa: BLE001
        pass

    ctx = ssl.create_default_context()
    if os.path.isfile("/etc/ssl/cert.pem"):
        try:
            ctx.load_verify_locations(cafile="/etc/ssl/cert.pem")
        except Exception:  # noqa: BLE001
            pass
    return ctx


def _parse_retry_after(headers: Any) -> float | None:
    if headers is None or not hasattr(headers, "get"):
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    try:
        val = float(str(raw).strip())
        return max(1.0, val)
    except ValueError:
        return None


def _decode_body(raw_bytes: bytes, content_encoding: str | None) -> str:
    enc = (content_encoding or "").strip().lower()
    data = raw_bytes
    if "gzip" in enc:
        try:
            data = gzip.decompress(raw_bytes)
        except OSError:
            data = raw_bytes
    elif "deflate" in enc:
        try:
            data = zlib.decompress(raw_bytes)
        except zlib.error:
            data = raw_bytes
    return data.decode("utf-8", errors="replace")


def _classify_http_error(provider: str, exc: urllib.error.HTTPError) -> ProviderCallError:
    try:
        body_bytes = exc.read()
        body = body_bytes.decode("utf-8", errors="replace")[:400].strip()
    except Exception:  # noqa: BLE001
        body = ""

    code = int(exc.code)
    retry_after = _parse_retry_after(exc.headers)
    low = body.lower()

    if code == 401:
        reason = "auth_error"
    elif code == 402 or "balance" in low or "insufficient" in low or "quota" in low:
        reason = "quota_exceeded"
    elif code == 429:
        reason = "rate_limited"
    elif code == 403 and any(
        tok in low
        for tok in (
            "cloudflare",
            "captcha",
            "cf-mitigated",
            "attention required",
            "<!doctype",
        )
    ):
        reason = "blocked_by_waf"
    elif code == 403:
        reason = "blocked_by_waf" if provider == "direct" else "auth_error"
    elif code == 404:
        reason = "not_found"
    else:
        reason = "network_error"

    detail = body or exc.reason or f"HTTP {code}"
    return ProviderCallError(
        f"{provider} HTTP {code}: {detail}",
        provider=provider,
        reason=reason,
        status_code=code,
        retry_after_s=retry_after,
    )


def _http_json(
    provider: str,
    url: str,
    *,
    method: str = "POST",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    timeout_s: float = 20.0,
) -> Any:
    req_headers = {
        "Accept": "application/json",
        "User-Agent": DEFAULT_USER_AGENT,
        **(headers or {}),
    }
    data_bytes: bytes | None = None
    if payload is not None:
        req_headers.setdefault("Content-Type", "application/json")
        data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method)
    ctx = _build_ssl_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout_s, context=ctx) as resp:  # noqa: S310
            raw = resp.read()
            encoding = resp.headers.get("Content-Encoding") if hasattr(resp, "headers") else None
            text = _decode_body(raw, encoding)
            return json.loads(text) if text.strip() else {}
    except TypeError:
        # Support tests that monkeypatch urllib.request.urlopen(req, timeout=...) without context kwarg.
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
                raw = resp.read()
                encoding = (
                    resp.headers.get("Content-Encoding") if hasattr(resp, "headers") else None
                )
                text = _decode_body(raw, encoding)
                return json.loads(text) if text.strip() else {}
        except urllib.error.HTTPError as exc:
            raise _classify_http_error(provider, exc) from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise ProviderCallError(f"{provider}: {exc}", provider=provider) from exc
    except urllib.error.HTTPError as exc:
        raise _classify_http_error(provider, exc) from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise ProviderCallError(f"{provider}: {exc}", provider=provider) from exc


def _http_text(
    provider: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout_s: float = 20.0,
) -> tuple[int, str, str]:
    req_headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "text/markdown, text/plain;q=0.9, text/html;q=0.8",
        "Accept-Encoding": "gzip, deflate",
        **(headers or {}),
    }
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    ctx = _build_ssl_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout_s, context=ctx) as resp:  # noqa: S310
            status = int(getattr(resp, "status", 200) or 200)
            ctype = str(resp.headers.get("Content-Type") or "text/html")
            enc = resp.headers.get("Content-Encoding")
            body = _decode_body(resp.read(), enc)
            return status, ctype, body
    except TypeError:
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
                status = int(getattr(resp, "status", 200) or 200)
                ctype = str(resp.headers.get("Content-Type") or "text/html")
                enc = resp.headers.get("Content-Encoding")
                body = _decode_body(resp.read(), enc)
                return status, ctype, body
        except urllib.error.HTTPError as exc:
            raise _classify_http_error(provider, exc) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ProviderCallError(f"{provider}: {exc}", provider=provider) from exc
    except urllib.error.HTTPError as exc:
        raise _classify_http_error(provider, exc) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProviderCallError(f"{provider}: {exc}", provider=provider) from exc


# ---------------------------------------------------------------------------
# Search Providers
# ---------------------------------------------------------------------------


def search_deepseek(
    query: str,
    *,
    api_key: str,
    count: int = 5,
    need_content: bool = False,
    ori_question: str | None = None,
    timeout_s: float = 20.0,
) -> list[SearchResult]:
    """Query ``POST https://api.deepseek.com/v1/tools/search``."""
    payload: dict[str, Any] = {
        "query": (query or "").strip()[:128],
        "count": max(1, min(50, int(count))),
        "need_content": bool(need_content),
    }
    if ori_question and ori_question.strip():
        payload["ori_question"] = ori_question.strip()[:128]

    data = _http_json(
        "deepseek",
        "https://api.deepseek.com/v1/tools/search",
        headers={"Authorization": f"Bearer {api_key}"},
        payload=payload,
        timeout_s=timeout_s,
    )
    out: list[SearchResult] = []
    for item in data.get("results") or ():
        if not isinstance(item, dict):
            continue
        out.append(
            SearchResult(
                title=str(item.get("title") or "").strip(),
                url=str(item.get("url") or "").strip(),
                snippet=str(item.get("snippet") or "").strip(),
                summary=str(item.get("summary") or "").strip(),
                content=str(item.get("content") or "").strip(),
                date=str(item["date"]) if item.get("date") else None,
                site_name=str(item["site_name"]) if item.get("site_name") else None,
                score=float(item["rerank_score"]) if item.get("rerank_score") is not None else None,
                authority=int(item["authority"]) if item.get("authority") is not None else None,
            )
        )
    return out


def search_tavily(
    query: str,
    *,
    api_key: str,
    count: int = 5,
    need_content: bool = False,
    timeout_s: float = 20.0,
) -> list[SearchResult]:
    """Query ``POST https://api.tavily.com/search``."""
    data = _http_json(
        "tavily",
        "https://api.tavily.com/search",
        payload={
            "api_key": api_key,
            "query": query,
            "max_results": max(1, min(20, int(count))),
            "include_raw_content": bool(need_content),
        },
        timeout_s=timeout_s,
    )
    out: list[SearchResult] = []
    for item in data.get("results") or ():
        if not isinstance(item, dict):
            continue
        out.append(
            SearchResult(
                title=str(item.get("title") or "").strip(),
                url=str(item.get("url") or "").strip(),
                snippet=str(item.get("content") or "").strip(),
                content=str(item.get("raw_content") or "").strip(),
                score=float(item["score"]) if item.get("score") is not None else None,
            )
        )
    return out


def search_exa(
    query: str,
    *,
    api_key: str,
    count: int = 5,
    need_content: bool = False,
    timeout_s: float = 20.0,
) -> list[SearchResult]:
    """Query ``POST https://api.exa.ai/search``."""
    payload: dict[str, Any] = {
        "query": query,
        "numResults": max(1, min(20, int(count))),
        "type": "auto",
    }
    if need_content:
        payload["contents"] = {"text": True}

    data = _http_json(
        "exa",
        "https://api.exa.ai/search",
        headers={"x-api-key": api_key},
        payload=payload,
        timeout_s=timeout_s,
    )
    out: list[SearchResult] = []
    for item in data.get("results") or ():
        if not isinstance(item, dict):
            continue
        highlights = item.get("highlights")
        snippet = (
            " ".join(str(h) for h in highlights)
            if isinstance(highlights, list)
            else str(item.get("summary") or "")
        )
        out.append(
            SearchResult(
                title=str(item.get("title") or "").strip(),
                url=str(item.get("url") or "").strip(),
                snippet=snippet.strip(),
                content=str(item.get("text") or "").strip(),
                date=str(item["publishedDate"]) if item.get("publishedDate") else None,
                score=float(item["score"]) if item.get("score") is not None else None,
            )
        )
    return out


def search_brave(
    query: str,
    *,
    api_key: str,
    count: int = 5,
    timeout_s: float = 20.0,
) -> list[SearchResult]:
    """Query ``GET https://api.search.brave.com/res/v1/web/search``."""
    qs = urllib.parse.urlencode({"q": query, "count": max(1, min(20, int(count)))})
    data = _http_json(
        "brave",
        f"https://api.search.brave.com/res/v1/web/search?{qs}",
        method="GET",
        headers={"X-Subscription-Token": api_key},
        timeout_s=timeout_s,
    )
    web = data.get("web") if isinstance(data.get("web"), dict) else {}
    out: list[SearchResult] = []
    for item in web.get("results") or ():
        if not isinstance(item, dict):
            continue
        out.append(
            SearchResult(
                title=str(item.get("title") or "").strip(),
                url=str(item.get("url") or "").strip(),
                snippet=str(item.get("description") or "").strip(),
                date=str(item["page_age"]) if item.get("page_age") else None,
            )
        )
    return out


def search_searxng(
    query: str,
    *,
    base_url: str,
    count: int = 5,
    timeout_s: float = 20.0,
) -> list[SearchResult]:
    """Query a self-hosted SearXNG JSON search endpoint."""
    clean_base = validate_public_http_url(base_url, resolve_dns=False).rstrip("/")
    qs = urllib.parse.urlencode({"q": query, "format": "json"})
    data = _http_json(
        "searxng",
        f"{clean_base}/search?{qs}",
        method="GET",
        timeout_s=timeout_s,
    )
    out: list[SearchResult] = []
    for item in (data.get("results") or ())[: max(1, int(count))]:
        if not isinstance(item, dict):
            continue
        out.append(
            SearchResult(
                title=str(item.get("title") or "").strip(),
                url=str(item.get("url") or "").strip(),
                snippet=str(item.get("content") or "").strip(),
                date=str(item["publishedDate"]) if item.get("publishedDate") else None,
                score=float(item["score"]) if item.get("score") is not None else None,
            )
        )
    return out


_DDG_LINK_RE = re.compile(
    r'<a[^>]+class="[^"]*result__a[^"]*"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
    re.I | re.S,
)
_DDG_SNIP_RE = re.compile(
    r'<a[^>]+class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</a>'
    r'|<div[^>]+class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</div>',
    re.I | re.S,
)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def _unwrap_ddg_href(raw_href: str) -> str:
    href = html.unescape(raw_href.strip())
    if href.startswith("//"):
        href = f"https:{href}"
    parsed = urllib.parse.urlparse(href)
    if "duckduckgo.com" in (parsed.netloc or "") and parsed.path.startswith("/l/"):
        uddg = urllib.parse.parse_qs(parsed.query).get("uddg")
        if uddg:
            return uddg[0]
    return href


def search_duckduckgo(
    query: str,
    *,
    count: int = 5,
    timeout_s: float = 20.0,
) -> list[SearchResult]:
    """Query DuckDuckGo HTML endpoint as zero-key fallback."""
    qs = urllib.parse.urlencode({"q": query})
    _, _, body = _http_text(
        "duckduckgo",
        f"https://html.duckduckgo.com/html/?{qs}",
        headers={"Accept": "text/html"},
        timeout_s=timeout_s,
    )
    links = list(_DDG_LINK_RE.finditer(body))
    snippets = [
        html.unescape(_TAG_STRIP_RE.sub("", (m.group(1) or m.group(2) or ""))).strip()
        for m in _DDG_SNIP_RE.finditer(body)
    ]
    out: list[SearchResult] = []
    limit = max(1, min(20, int(count)))
    for idx, match in enumerate(links[:limit]):
        url = _unwrap_ddg_href(match.group(1))
        title = html.unescape(_TAG_STRIP_RE.sub("", match.group(2))).strip()
        snippet = snippets[idx] if idx < len(snippets) else ""
        if url and title:
            out.append(SearchResult(title=title, url=url, snippet=snippet))
    return out


# ---------------------------------------------------------------------------
# Fetch Providers
# ---------------------------------------------------------------------------


def fetch_deepseek(url: str, *, api_key: str, timeout_s: float = 20.0) -> FetchResult:
    """Fetch a clean Markdown page via ``POST https://api.deepseek.com/v1/tools/fetch``."""
    data = _http_json(
        "deepseek",
        "https://api.deepseek.com/v1/tools/fetch",
        headers={"Authorization": f"Bearer {api_key}"},
        payload={"url": url},
        timeout_s=timeout_s,
    )
    content = str(data.get("content") or "").strip()
    if not content:
        raise ProviderCallError(
            "deepseek fetch returned empty content",
            provider="deepseek",
            reason="not_found",
            status_code=404,
        )
    return FetchResult(
        url=url,
        title=str(data.get("title") or "").strip(),
        content=content,
        provider="deepseek",
    )


def fetch_tavily(url: str, *, api_key: str, timeout_s: float = 20.0) -> FetchResult:
    """Fetch page content via ``POST https://api.tavily.com/extract``."""
    data = _http_json(
        "tavily",
        "https://api.tavily.com/extract",
        payload={"api_key": api_key, "urls": [url]},
        timeout_s=timeout_s,
    )
    results = data.get("results") or []
    if not results or not isinstance(results[0], dict):
        raise ProviderCallError(
            "tavily extract returned no content", provider="tavily", reason="not_found"
        )
    raw = str(results[0].get("raw_content") or "").strip()
    if not raw:
        raise ProviderCallError(
            "tavily extract returned empty content",
            provider="tavily",
            reason="not_found",
        )
    return FetchResult(
        url=str(results[0].get("url") or url),
        title="",
        content=raw,
        provider="tavily",
    )


def fetch_exa(url: str, *, api_key: str, timeout_s: float = 20.0) -> FetchResult:
    """Fetch page content via ``POST https://api.exa.ai/contents``."""
    data = _http_json(
        "exa",
        "https://api.exa.ai/contents",
        headers={"x-api-key": api_key},
        payload={"ids": [url], "text": True},
        timeout_s=timeout_s,
    )
    results = data.get("results") or []
    if not results or not isinstance(results[0], dict):
        raise ProviderCallError(
            "exa contents returned no results", provider="exa", reason="not_found"
        )
    text = str(results[0].get("text") or "").strip()
    if not text:
        raise ProviderCallError(
            "exa contents returned empty text", provider="exa", reason="not_found"
        )
    return FetchResult(
        url=str(results[0].get("url") or url),
        title=str(results[0].get("title") or "").strip(),
        content=text,
        provider="exa",
    )


def fetch_firecrawl(url: str, *, api_key: str, timeout_s: float = 20.0) -> FetchResult:
    """Fetch Markdown via ``POST https://api.firecrawl.dev/v1/scrape``."""
    data = _http_json(
        "firecrawl",
        "https://api.firecrawl.dev/v1/scrape",
        headers={"Authorization": f"Bearer {api_key}"},
        payload={"url": url, "formats": ["markdown"]},
        timeout_s=timeout_s,
    )
    inner = data.get("data") if isinstance(data.get("data"), dict) else {}
    md = str(inner.get("markdown") or "").strip()
    if not md:
        raise ProviderCallError(
            "firecrawl scrape returned empty markdown",
            provider="firecrawl",
            reason="not_found",
        )
    meta = inner.get("metadata") if isinstance(inner.get("metadata"), dict) else {}
    return FetchResult(
        url=url,
        title=str(meta.get("title") or "").strip(),
        content=md,
        provider="firecrawl",
    )


def fetch_jina(url: str, *, api_key: str = "", timeout_s: float = 20.0) -> FetchResult:
    """Fetch Markdown via Jina Reader (``https://r.jina.ai/<url>``)."""
    headers: dict[str, str] = {"Accept": "text/markdown"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    status, ctype, body = _http_text(
        "jina",
        f"https://r.jina.ai/{url}",
        headers=headers,
        timeout_s=timeout_s,
    )
    text = body.strip()
    if not text:
        raise ProviderCallError(
            "jina reader returned empty body", provider="jina", reason="not_found"
        )
    return FetchResult(
        url=url,
        title="",
        content=text,
        provider="jina",
        content_type=ctype,
        status_code=status,
    )


def fetch_direct(url: str, *, timeout_s: float = 20.0) -> FetchResult:
    """Directly fetch a public HTTP(S) URL and convert HTML to clean Markdown."""
    safe_url = validate_public_http_url(url)
    status, ctype, body = _http_text("direct", safe_url, timeout_s=timeout_s)
    low_type = ctype.lower()

    if any(
        tok in low_type for tok in ("text/markdown", "text/plain", "application/json", "text/csv")
    ):
        return FetchResult(
            url=safe_url,
            title="",
            content=body.strip(),
            provider="direct",
            content_type=ctype,
            status_code=status,
        )

    title, md = html_to_markdown(body)
    if not md and ("__next_data__" in body.lower() or "enable javascript" in body.lower()):
        raise ProviderCallError(
            "Target page returned an empty client-rendered JS shell; configure a cloud fetch provider (e.g. DeepSeek/Tavily/Exa/Firecrawl).",
            provider="direct",
            reason="requires_js",
            status_code=status,
        )
    if not md:
        raise ProviderCallError(
            "Target page had no extractable readable content.",
            provider="direct",
            reason="not_found",
            status_code=status,
        )
    return FetchResult(
        url=safe_url,
        title=title,
        content=md,
        provider="direct",
        content_type=ctype,
        status_code=status,
    )


# ---------------------------------------------------------------------------
# Priority Waterfalls & Failover
# ---------------------------------------------------------------------------


def _record_cooldown(cooldowns: CooldownTracker | None, err: ProviderCallError) -> None:
    if cooldowns is None:
        return
    if err.reason == "rate_limited":
        cooldowns.mark_cooldown(err.provider, err.retry_after_s or 60.0)
    elif err.reason in ("quota_exceeded", "auth_error") or (
        err.status_code is not None and err.status_code >= 500
    ):
        cooldowns.mark_cooldown(err.provider, 300.0)


def _select_search_candidates(
    settings: Mapping[str, Any],
    secrets: Mapping[str, str],
    override: str | None,
) -> tuple[list[str], bool]:
    explicit = (override or "").strip().lower()
    if explicit and explicit != "auto":
        return [explicit], True

    configured = str(settings.get("search_provider") or "auto").strip().lower()
    if configured and configured != "auto":
        return [configured], True

    searx_url = str(settings.get("searxng_url") or "").strip()
    candidates: list[str] = []
    for prov in SEARCH_PROVIDER_PRIORITY:
        if prov in ("deepseek", "tavily", "exa", "brave"):
            sec_key = _PROVIDER_SECRET_MAP[prov]
            if secrets.get(sec_key, "").strip():
                candidates.append(prov)
        elif prov == "searxng" and searx_url:
            candidates.append(prov)
        elif prov == "duckduckgo":
            candidates.append(prov)
    return candidates, False


def run_search(
    query: str,
    *,
    settings: Mapping[str, Any],
    secrets: Mapping[str, str],
    count: int | None = None,
    need_content: bool = False,
    ori_question: str | None = None,
    provider_override: str | None = None,
    cooldowns: CooldownTracker | None = None,
) -> tuple[str, list[SearchResult], list[str]]:
    """Run search across configured provider(s) with automatic cooldown failover in ``auto`` mode."""
    clean_query = (query or "").strip()
    if not clean_query:
        raise ProviderCallError(
            "query must be non-empty", provider="web_search", reason="invalid_input"
        )

    eff_count = int(count if count is not None else settings.get("default_max_results", 5))
    timeout_s = float(settings.get("timeout_s", 20))
    candidates, pinned = _select_search_candidates(settings, secrets, provider_override)
    attempts: list[str] = []
    last_err: ProviderCallError | None = None

    for prov in candidates:
        if not pinned and cooldowns is not None and cooldowns.is_cooling_down(prov):
            attempts.append(f"{prov}: skipped (cooling down)")
            continue
        try:
            if prov == "deepseek":
                key = secrets.get("DEEPSEEK_API_KEY", "").strip()
                if not key:
                    raise ProviderCallError(
                        "DEEPSEEK_API_KEY is not configured",
                        provider=prov,
                        reason="auth_error",
                    )
                return (
                    prov,
                    search_deepseek(
                        clean_query,
                        api_key=key,
                        count=eff_count,
                        need_content=need_content,
                        ori_question=ori_question,
                        timeout_s=timeout_s,
                    ),
                    attempts,
                )
            if prov == "tavily":
                key = secrets.get("TAVILY_API_KEY", "").strip()
                if not key:
                    raise ProviderCallError(
                        "TAVILY_API_KEY is not configured",
                        provider=prov,
                        reason="auth_error",
                    )
                return (
                    prov,
                    search_tavily(
                        clean_query,
                        api_key=key,
                        count=eff_count,
                        need_content=need_content,
                        timeout_s=timeout_s,
                    ),
                    attempts,
                )
            if prov == "exa":
                key = secrets.get("EXA_API_KEY", "").strip()
                if not key:
                    raise ProviderCallError(
                        "EXA_API_KEY is not configured",
                        provider=prov,
                        reason="auth_error",
                    )
                return (
                    prov,
                    search_exa(
                        clean_query,
                        api_key=key,
                        count=eff_count,
                        need_content=need_content,
                        timeout_s=timeout_s,
                    ),
                    attempts,
                )
            if prov == "brave":
                key = secrets.get("BRAVE_API_KEY", "").strip()
                if not key:
                    raise ProviderCallError(
                        "BRAVE_API_KEY is not configured",
                        provider=prov,
                        reason="auth_error",
                    )
                return (
                    prov,
                    search_brave(clean_query, api_key=key, count=eff_count, timeout_s=timeout_s),
                    attempts,
                )
            if prov == "searxng":
                base_url = str(settings.get("searxng_url") or "").strip()
                if not base_url:
                    raise ProviderCallError(
                        "searxng_url setting is empty",
                        provider=prov,
                        reason="auth_error",
                    )
                return (
                    prov,
                    search_searxng(
                        clean_query,
                        base_url=base_url,
                        count=eff_count,
                        timeout_s=timeout_s,
                    ),
                    attempts,
                )
            if prov == "duckduckgo":
                return (
                    prov,
                    search_duckduckgo(clean_query, count=eff_count, timeout_s=timeout_s),
                    attempts,
                )
            raise ProviderCallError(
                f"Unknown search provider: {prov}",
                provider=prov,
                reason="invalid_input",
            )
        except ProviderCallError as exc:
            last_err = exc
            attempts.append(f"{prov}: {exc}")
            _record_cooldown(cooldowns, exc)
            if pinned:
                raise

    if last_err is not None:
        raise last_err
    raise ProviderCallError(
        "No search providers available.", provider="web_search", reason="network_error"
    )


def _select_fetch_candidates(
    settings: Mapping[str, Any],
    secrets: Mapping[str, str],
    override: str | None,
) -> tuple[list[str], bool]:
    explicit = (override or "").strip().lower()
    if explicit and explicit != "auto":
        return [explicit], True

    configured = str(settings.get("fetch_provider") or "auto").strip().lower()
    if configured and configured != "auto":
        return [configured], True

    candidates: list[str] = []
    for prov in ("deepseek", "tavily", "exa", "firecrawl"):
        sec_key = _PROVIDER_SECRET_MAP[prov]
        if secrets.get(sec_key, "").strip():
            candidates.append(prov)
    if secrets.get("JINA_API_KEY", "").strip():
        candidates.append("jina")
    if bool(settings.get("allow_direct_fallback", True)):
        candidates.append("direct")
    return candidates, False


def run_fetch(
    url: str,
    *,
    settings: Mapping[str, Any],
    secrets: Mapping[str, str],
    provider_override: str | None = None,
    max_chars: int | None = None,
    cooldowns: CooldownTracker | None = None,
) -> tuple[FetchResult, list[str]]:
    """Fetch a public HTTP(S) page across configured extractor(s) and optional direct fallback."""
    safe_url = validate_public_http_url(url)
    timeout_s = float(settings.get("timeout_s", 20))
    eff_max_chars = int(
        max_chars if max_chars is not None else settings.get("max_content_chars", 16000)
    )
    candidates, pinned = _select_fetch_candidates(settings, secrets, provider_override)
    if not candidates:
        raise ProviderCallError(
            "No fetch provider enabled (configure a cloud key such as DEEPSEEK_API_KEY or enable allow_direct_fallback).",
            provider="web_fetch",
            reason="auth_error",
        )

    attempts: list[str] = []
    last_err: ProviderCallError | None = None

    for prov in candidates:
        if not pinned and cooldowns is not None and cooldowns.is_cooling_down(prov):
            attempts.append(f"{prov}: skipped (cooling down)")
            continue
        try:
            if prov == "deepseek":
                key = secrets.get("DEEPSEEK_API_KEY", "").strip()
                if not key:
                    raise ProviderCallError(
                        "DEEPSEEK_API_KEY is not configured",
                        provider=prov,
                        reason="auth_error",
                    )
                res = fetch_deepseek(safe_url, api_key=key, timeout_s=timeout_s)
            elif prov == "tavily":
                key = secrets.get("TAVILY_API_KEY", "").strip()
                if not key:
                    raise ProviderCallError(
                        "TAVILY_API_KEY is not configured",
                        provider=prov,
                        reason="auth_error",
                    )
                res = fetch_tavily(safe_url, api_key=key, timeout_s=timeout_s)
            elif prov == "exa":
                key = secrets.get("EXA_API_KEY", "").strip()
                if not key:
                    raise ProviderCallError(
                        "EXA_API_KEY is not configured",
                        provider=prov,
                        reason="auth_error",
                    )
                res = fetch_exa(safe_url, api_key=key, timeout_s=timeout_s)
            elif prov == "firecrawl":
                key = secrets.get("FIRECRAWL_API_KEY", "").strip()
                if not key:
                    raise ProviderCallError(
                        "FIRECRAWL_API_KEY is not configured",
                        provider=prov,
                        reason="auth_error",
                    )
                res = fetch_firecrawl(safe_url, api_key=key, timeout_s=timeout_s)
            elif prov == "jina":
                res = fetch_jina(
                    safe_url,
                    api_key=secrets.get("JINA_API_KEY", "").strip(),
                    timeout_s=timeout_s,
                )
            elif prov == "direct":
                res = fetch_direct(safe_url, timeout_s=timeout_s)
            else:
                raise ProviderCallError(
                    f"Unknown fetch provider: {prov}",
                    provider=prov,
                    reason="invalid_input",
                )

            clipped, truncated = truncate_text(res.content, eff_max_chars)
            res.content = clipped
            res.truncated = truncated
            return res, attempts
        except ProviderCallError as exc:
            last_err = exc
            attempts.append(f"{prov}: {exc}")
            _record_cooldown(cooldowns, exc)
            if pinned:
                raise

    if last_err is not None:
        raise last_err
    raise ProviderCallError(
        "All fetch providers failed.", provider="web_fetch", reason="network_error"
    )


def configured_secrets_summary(secrets: Mapping[str, str]) -> dict[str, bool]:
    """Return boolean-only secret availability map (never exposes secret values)."""
    return {
        sec_name: bool(secrets.get(sec_name, "").strip())
        for sec_name in _PROVIDER_SECRET_MAP.values()
    }


__all__ = [
    "CooldownTracker",
    "FETCH_PROVIDER_PRIORITY",
    "FetchResult",
    "ProviderCallError",
    "SEARCH_PROVIDER_PRIORITY",
    "SearchResult",
    "configured_secrets_summary",
    "fetch_deepseek",
    "fetch_direct",
    "fetch_exa",
    "fetch_firecrawl",
    "fetch_jina",
    "fetch_tavily",
    "run_fetch",
    "run_search",
    "search_brave",
    "search_deepseek",
    "search_duckduckgo",
    "search_exa",
    "search_searxng",
    "search_tavily",
]
