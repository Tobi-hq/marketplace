"""Tests for the ``tobi-official/web-search`` Stable Tier plugin."""

from __future__ import annotations

import ast
import asyncio
import io
import json
import socket
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
PLUGIN_SRC = PLUGIN_DIR / "src"

if str(PLUGIN_SRC) not in sys.path:
    sys.path.insert(0, str(PLUGIN_SRC))

from tobi_plugin_web_search.html_md import (  # noqa: E402
    html_to_markdown,
    truncate_text,
    validate_public_http_url,
    wrap_untrusted_web_content,
)
from tobi_plugin_web_search.providers import (  # noqa: E402
    CooldownTracker,
    ProviderCallError,
    run_fetch,
    run_search,
)


def test_manifest_zero_dep_and_sdk_isolation() -> None:
    raw = tomllib.loads((PLUGIN_DIR / "tobi-plugin.toml").read_text(encoding="utf-8"))
    plug = raw["plugin"]
    assert plug["id"] == "tobi-official/web-search"
    assert plug["tier"] == "stable"
    assert plug["plugin_api"] == "1"
    deps = plug.get("dependencies", [])
    assert all(d.split(">=")[0].split("<")[0].strip().lower() == "tobi-plugin-sdk" for d in deps)
    be = raw["capabilities"]["backend"]
    assert set(be["tools"]) == {"web_search", "web_fetch"}
    assert be["commands"] == ["websearch"]
    assert "DEEPSEEK_API_KEY" in raw.get("secrets", {})

    # Validate via SDK & harness manifest loaders when available
    try:
        from tobi_harness.plugins.env_manager import is_zero_dep
        from tobi_harness.plugins.manifest import load_manifest
        from tobi_plugin_sdk.manifest import load_manifest_file

        sdk_manifest = load_manifest_file(PLUGIN_DIR)
        assert is_zero_dep(sdk_manifest.plugin.dependencies) is True
        harness_manifest = load_manifest(PLUGIN_DIR)
        assert harness_manifest.plugin_id == "tobi-official/web-search"
    except ImportError:
        pass

    # Stable Tier plugin source must never import tobi_harness or tobi_core internals.
    for py_file in PLUGIN_SRC.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(("tobi_harness", "tobi_core")), py_file
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(("tobi_harness", "tobi_core")), py_file


def test_ssrf_guard_blocks_internal_targets_and_allows_public(monkeypatch) -> None:
    for bad in (
        "",
        "file:///etc/passwd",
        "ftp://example.com/a",
        "https://user:pass@example.com/",
        "http://localhost:8080/health",
        "http://127.0.0.1:8000/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/admin",
        "http://service.internal/secret",
    ):
        with pytest.raises(ValueError):
            validate_public_http_url(bad, resolve_dns=False)

    # DNS resolution returning private IPv4 must be rejected.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))],
    )
    with pytest.raises(ValueError, match="private IP"):
        validate_public_http_url("https://rebind.example.com/docs", resolve_dns=True)

    # Public IPv4 passes cleanly.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ],
    )
    assert (
        validate_public_http_url("https://example.com/docs", resolve_dns=True)
        == "https://example.com/docs"
    )


def test_html_to_markdown_truncation_and_untrusted_wrapper() -> None:
    sample = """
    <html>
      <head><title>Tobi Docs | Getting Started</title><style>.x{color:red}</style></head>
      <body>
        <nav><a href="/home">Home</a></nav>
        <main>
          <h1>Install Guide</h1>
          <p>Run <strong>fast</strong> checks via <code>pytest</code>.</p>
          <ul>
            <li>Step one</li>
            <li>Read <a href="https://example.com/spec">the spec</a></li>
          </ul>
          <pre><code class="language-python">print("ok")</code></pre>
        </main>
        <footer>Copyright 2026</footer>
        <script>alert(1)</script>
      </body>
    </html>
    """
    title, md = html_to_markdown(sample)
    assert title == "Tobi Docs | Getting Started"
    assert "# Install Guide" in md
    assert "**fast**" in md
    assert "`pytest`" in md
    assert "[the spec](https://example.com/spec)" in md
    assert "```python" in md
    assert 'print("ok")' in md
    assert "alert(1)" not in md
    assert "Copyright 2026" not in md
    assert "Home" not in md

    clipped, truncated = truncate_text("x" * 600, 300)
    assert truncated is True
    assert "[truncated 300 chars]" in clipped

    wrapped = wrap_untrusted_web_content(md, source="https://example.com")
    assert wrapped.startswith('<untrusted_web_content source="https://example.com">')
    assert wrapped.endswith("</untrusted_web_content>")


class _FakeResponse:
    def __init__(
        self,
        body: bytes | str,
        *,
        content_type: str = "application/json",
        status: int = 200,
    ) -> None:
        self._data = body.encode("utf-8") if isinstance(body, str) else body
        self.headers = {"Content-Type": content_type}
        self.status = status

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def test_search_adapters_and_429_cooldown_failover(monkeypatch) -> None:
    calls: list[tuple[str, dict[str, Any] | None]] = []

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 20.0, **kwargs: Any) -> Any:
        del timeout, kwargs
        url = req.full_url
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        calls.append((url, body))

        if "api.deepseek.com/v1/tools/search" in url:
            if body and body.get("query", "").startswith("trigger-429"):
                raise urllib.error.HTTPError(
                    url,
                    429,
                    "Too Many Requests",
                    {"Retry-After": "30"},
                    io.BytesIO(b"rate limit"),
                )
            return _FakeResponse(
                json.dumps(
                    {
                        "results": [
                            {
                                "title": "DeepSeek Search Guide",
                                "url": "https://api-docs.deepseek.com/guides/search",
                                "snippet": "Short snippet",
                                "summary": "Long structured summary for LLM.",
                                "content": "Markdown body",
                                "rerank_score": 2.4,
                                "authority": 4,
                                "date": "2026-06-01T00:00:00+00:00",
                                "site_name": "DeepSeek Docs",
                            }
                        ]
                    }
                )
            )
        if "api.tavily.com/search" in url:
            return _FakeResponse(
                json.dumps(
                    {
                        "results": [
                            {
                                "title": "Tavily Backup Result",
                                "url": "https://docs.example.com/tavily",
                                "content": "Tavily fallback snippet",
                                "score": 0.91,
                            }
                        ]
                    }
                )
            )
        if "api.exa.ai/search" in url:
            return _FakeResponse(
                json.dumps(
                    {
                        "results": [
                            {
                                "title": "Exa Hit",
                                "url": "https://exa.example.com",
                                "highlights": ["Highlight A"],
                            }
                        ]
                    }
                )
            )
        if "api.search.brave.com" in url:
            return _FakeResponse(
                json.dumps(
                    {
                        "web": {
                            "results": [
                                {
                                    "title": "Brave Hit",
                                    "url": "https://brave.example.com",
                                    "description": "Brave desc",
                                }
                            ]
                        }
                    }
                )
            )
        if "searx.example.org/search" in url:
            return _FakeResponse(
                json.dumps(
                    {
                        "results": [
                            {
                                "title": "SearX Hit",
                                "url": "https://searx.example.org/doc",
                                "content": "SX",
                            }
                        ]
                    }
                )
            )
        if "html.duckduckgo.com" in url:
            html_doc = (
                '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fddg.example.com">DDG Title</a>'
                '<a class="result__snippet">DDG Snippet</a>'
            )
            return _FakeResponse(html_doc, content_type="text/html")
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    # 1. DeepSeek search clamps query to 128 chars and parses authority/summary
    long_query = "q" * 160
    prov, res, attempts = run_search(
        long_query,
        settings={"search_provider": "auto", "default_max_results": 5},
        secrets={"DEEPSEEK_API_KEY": "sk-ds", "TAVILY_API_KEY": "tvly-1"},
        need_content=True,
        ori_question="how does search work?",
    )
    assert prov == "deepseek"
    assert attempts == []
    assert len(calls[-1][1]["query"]) == 128
    assert res[0].summary == "Long structured summary for LLM."
    assert res[0].authority == 4

    # 2. DeepSeek 429 enters cooldown and fails over to Tavily automatically in auto mode
    cd = CooldownTracker()
    prov2, res2, attempts2 = run_search(
        "trigger-429 failover",
        settings={"search_provider": "auto"},
        secrets={"DEEPSEEK_API_KEY": "sk-ds", "TAVILY_API_KEY": "tvly-1"},
        cooldowns=cd,
    )
    assert prov2 == "tavily"
    assert res2[0].title == "Tavily Backup Result"
    assert any("deepseek:" in a for a in attempts2)
    assert cd.is_cooling_down("deepseek") is True

    # 3. Exa, Brave, SearXNG, DuckDuckGo explicit adapters work cleanly
    p_exa, r_exa, _ = run_search(
        "x", settings={"search_provider": "exa"}, secrets={"EXA_API_KEY": "exa-1"}
    )
    assert p_exa == "exa" and r_exa[0].title == "Exa Hit"

    p_brave, r_brave, _ = run_search(
        "x", settings={"search_provider": "brave"}, secrets={"BRAVE_API_KEY": "brv-1"}
    )
    assert p_brave == "brave" and r_brave[0].title == "Brave Hit"

    p_sx, r_sx, _ = run_search(
        "x",
        settings={
            "search_provider": "searxng",
            "searxng_url": "https://searx.example.org",
        },
        secrets={},
    )
    assert p_sx == "searxng" and r_sx[0].title == "SearX Hit"

    p_ddg, r_ddg, _ = run_search("x", settings={"search_provider": "duckduckgo"}, secrets={})
    assert p_ddg == "duckduckgo" and r_ddg[0].url == "https://ddg.example.com"


def test_fetch_deepseek_and_direct_fallback(monkeypatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ],
    )

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 20.0, **kwargs: Any) -> Any:
        del timeout, kwargs
        url = req.full_url
        if "api.deepseek.com/v1/tools/fetch" in url:
            body = json.loads(req.data.decode("utf-8"))
            if "fallback" in body["url"]:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"not found"))
            return _FakeResponse(json.dumps({"title": "DS Page", "content": "# Heading\n\nBody"}))
        if url == "https://example.com/fallback":
            return _FakeResponse(
                "<html><head><title>Fallback</title></head><body><h1>Hi</h1><p>Direct ok</p></body></html>",
                content_type="text/html",
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    fetched, _ = run_fetch(
        "https://example.com/article",
        settings={"fetch_provider": "auto"},
        secrets={"DEEPSEEK_API_KEY": "sk-ds"},
    )
    assert fetched.provider == "deepseek"
    assert fetched.title == "DS Page"
    assert "# Heading" in fetched.content

    # DeepSeek 404 falls back cleanly to direct HTTP HTML->Markdown
    fetched_fb, attempts = run_fetch(
        "https://example.com/fallback",
        settings={"fetch_provider": "auto", "allow_direct_fallback": True},
        secrets={"DEEPSEEK_API_KEY": "sk-ds"},
    )
    assert fetched_fb.provider == "direct"
    assert fetched_fb.title == "Fallback"
    assert "Direct ok" in fetched_fb.content
    assert any("deepseek:" in a for a in attempts)

    # Disabling direct fallback surfaces the cloud provider error instead
    with pytest.raises(ProviderCallError):
        run_fetch(
            "https://example.com/fallback",
            settings={"fetch_provider": "auto", "allow_direct_fallback": False},
            secrets={"DEEPSEEK_API_KEY": "sk-ds"},
        )


def test_plugin_host_e2e_wire_protocol() -> None:
    tobi_host = pytest.importorskip("tobi_harness.plugins.host")
    tobi_manifest = pytest.importorskip("tobi_harness.plugins.manifest")

    async def _run() -> None:
        manifest = tobi_manifest.load_manifest(PLUGIN_DIR)
        spec = tobi_host.PluginLoadSpec.from_manifest(
            manifest,
            PLUGIN_DIR,
            settings={"search_provider": "auto", "fetch_provider": "auto"},
            secrets={"DEEPSEEK_API_KEY": "sk-super-secret-value"},
        )

        sup = tobi_host.PluginHostSupervisor()
        try:
            init = await sup.start()
            assert init.get("plugin_api") == "1"
            loaded = await sup.load_plugin(spec)
            tool_names = {t["name"] for t in loaded.get("tools", ())}
            assert tool_names == {"web_search", "web_fetch"}

            # /websearch with empty args reports key availability without ever echoing the secret
            cmd_res = await sup.invoke_command("tobi-official/web-search", "websearch", args="")
            assert cmd_res["ok"] is True
            assert "DEEPSEEK_API_KEY" in cmd_res["output"]
            assert "sk-super-secret-value" not in cmd_res["output"]

            # SSRF rejection over live PluginHost JSON-RPC
            fetch_res = await sup.invoke_tool(
                "tobi-official/web-search",
                "web_fetch",
                {"url": "http://127.0.0.1:8080/internal"},
            )
            assert fetch_res["ok"] is False
            assert fetch_res["data"]["reason"] == "ssrf_blocked"
        finally:
            await sup.stop()

    asyncio.run(_run())
