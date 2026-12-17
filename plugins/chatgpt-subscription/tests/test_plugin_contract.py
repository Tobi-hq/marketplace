"""ProviderPlugin contract tests (run only when ``tobi_plugin_sdk`` is importable)."""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import types
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

PLUGIN_SRC = Path(__file__).resolve().parents[1] / "src"
if str(PLUGIN_SRC) not in sys.path:
    sys.path.insert(0, str(PLUGIN_SRC))

try:  # pragma: no cover - availability depends on the Tobi runtime
    from tobi_plugin_chatgpt_subscription import oauth
    from tobi_plugin_chatgpt_subscription.plugin import ChatGPTSubscriptionProvider
    from tobi_plugin_sdk import (
        AuthCompleteRequest,
        AuthPollRequest,
        AuthRefreshRequest,
        AuthRevokeRequest,
        AuthStartRequest,
        AuthTokens,
        ModelListRequest,
        ProviderResolveRequest,
    )

    SDK_AVAILABLE = True
except Exception:  # noqa: BLE001
    SDK_AVAILABLE = False


def _make_jwt(claims: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode()).rstrip(b"=")
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
    return f"{header.decode()}.{body.decode()}.sig"


def _token_payload(access: str = "new-access", refresh: str = "new-refresh") -> dict:
    return {
        "access_token": access,
        "refresh_token": refresh,
        "expires_in": 3600,
        "token_type": "Bearer",
        "scope": "openid profile email offline_access",
        "id_token": _make_jwt(
            {
                "email": "codex@example.com",
                "https://api.openai.com/auth": {
                    "chatgpt_account_id": "acct_test",
                    "chatgpt_plan_type": "plus",
                },
            }
        ),
    }


@unittest.skipUnless(SDK_AVAILABLE, "tobi_plugin_sdk is not importable in this interpreter")
class ProviderContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.provider = ChatGPTSubscriptionProvider()

    async def test_auth_start_builds_pkce_flow(self) -> None:
        res = await self.provider.auth_start(
            AuthStartRequest(provider_id="chatgpt-subscription")
        )
        self.assertEqual(res.kind, "oauth_pkce")
        self.assertEqual(res.callback_port, 1455)
        self.assertEqual(res.callback_path, "/auth/callback")
        self.assertIn(res.callback_mode, ("loopback", "both"))
        # Newer SDKs carry callback_host; older SDKs ignore the extra kwarg.
        self.assertEqual(getattr(res, "callback_host", "localhost"), "localhost")
        self.assertEqual(res.expires_in_s, 600)
        self.assertTrue(res.state)
        self.assertIn("code_verifier", res.flow_state)
        self.assertEqual(
            res.flow_state["redirect_uri"], "http://localhost:1455/auth/callback"
        )
        parsed = urllib.parse.urlparse(res.auth_url or "")
        qs = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(parsed.netloc, "auth.openai.com")
        self.assertEqual(qs["state"], [res.state])
        verifier = res.flow_state["code_verifier"]
        expected_challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        self.assertEqual(qs["code_challenge"], [expected_challenge])
        self.assertEqual(qs["code_challenge_method"], ["S256"])

    async def test_auth_complete_exchanges_code(self) -> None:
        start = await self.provider.auth_start(
            AuthStartRequest(provider_id="chatgpt-subscription")
        )
        payload = _token_payload()
        with mock.patch.object(
            oauth, "exchange_code_for_tokens", return_value=payload
        ) as exchange:
            tokens = await self.provider.auth_complete(
                AuthCompleteRequest(
                    provider_id="chatgpt-subscription",
                    mode="oauth_pkce",
                    code="the-code",
                    state=start.state,
                    flow_state=start.flow_state,
                )
            )
        self.assertIsInstance(tokens, AuthTokens)
        exchange.assert_called_once()
        kwargs = exchange.call_args.kwargs
        self.assertEqual(kwargs["code"], "the-code")
        self.assertEqual(kwargs["code_verifier"], start.flow_state["code_verifier"])
        self.assertEqual(
            kwargs["redirect_uri"], "http://localhost:1455/auth/callback"
        )
        self.assertEqual(tokens.access_token, "new-access")
        self.assertEqual(tokens.refresh_token, "new-refresh")
        self.assertEqual(tokens.account_id, "acct_test")
        self.assertEqual(tokens.account_label, "codex@example.com")
        self.assertIsNotNone(tokens.expires_at)
        self.assertEqual(tokens.extra.get("plan_type"), "plus")

    async def test_auth_complete_parses_pasted_callback_url(self) -> None:
        start = await self.provider.auth_start(
            AuthStartRequest(provider_id="chatgpt-subscription")
        )
        pasted = (
            "http://localhost:1455/auth/callback?code=pasted-code&state="
            + str(start.state)
        )
        with mock.patch.object(
            oauth, "exchange_code_for_tokens", return_value=_token_payload()
        ) as exchange:
            await self.provider.auth_complete(
                AuthCompleteRequest(
                    provider_id="chatgpt-subscription",
                    mode="oauth_pkce",
                    redirect_url=pasted,
                    flow_state=start.flow_state,
                )
            )
        self.assertEqual(exchange.call_args.kwargs["code"], "pasted-code")

    async def test_auth_complete_rejects_state_mismatch_and_missing_code(self) -> None:
        start = await self.provider.auth_start(
            AuthStartRequest(provider_id="chatgpt-subscription")
        )
        with self.assertRaises(ValueError):
            await self.provider.auth_complete(
                AuthCompleteRequest(
                    provider_id="chatgpt-subscription",
                    mode="oauth_pkce",
                    code="c",
                    state="wrong-state",
                    flow_state=start.flow_state,
                )
            )
        with self.assertRaises(ValueError):
            await self.provider.auth_complete(
                AuthCompleteRequest(
                    provider_id="chatgpt-subscription",
                    mode="oauth_pkce",
                    flow_state=start.flow_state,
                )
            )

    async def test_auth_complete_requires_pkce_verifier(self) -> None:
        with self.assertRaises(ValueError):
            await self.provider.auth_complete(
                AuthCompleteRequest(
                    provider_id="chatgpt-subscription",
                    mode="oauth_pkce",
                    code="c",
                    flow_state={},
                )
            )

    async def test_resolve_request_returns_codex_target(self) -> None:
        token = _make_jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acct_x"}})
        tokens = AuthTokens(access_token=token, account_id="acct_x")
        resolved = await self.provider.resolve_request(
            ProviderResolveRequest(
                provider_id="chatgpt-subscription",
                model="gpt-5.1-codex",
                tokens=tokens,
                settings={},
                thread_id="thread-1",
                cache_key="cache-1",
            )
        )
        self.assertEqual(resolved.protocol, "openai_responses")
        self.assertEqual(resolved.api_base, "https://chatgpt.com/backend-api/codex")
        headers = resolved.headers
        self.assertEqual(headers["Authorization"], f"Bearer {token}")
        self.assertEqual(headers["chatgpt-account-id"], "acct_x")
        self.assertEqual(headers["OpenAI-Beta"], "responses=experimental")
        self.assertEqual(headers["originator"], "codex_cli_rs")
        self.assertTrue(headers["User-Agent"].startswith("codex_cli_rs/"))
        self.assertEqual(headers["session_id"], "cache-1")
        opts = resolved.protocol_options
        self.assertIs(opts["force_stream"], True)
        self.assertIs(opts["force_store_false"], True)
        self.assertIs(opts["instructions_from_system"], True)
        self.assertEqual(opts["endpoint_path"], "/responses")
        self.assertIn("max_output_tokens", opts["strip_body_keys"])
        self.assertEqual(resolved.cache_ttl_s, 300)

    async def test_resolve_request_uses_jwt_fallback_and_settings(self) -> None:
        token = _make_jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acct_jwt"}})
        resolved = await self.provider.resolve_request(
            ProviderResolveRequest(
                provider_id="chatgpt-subscription",
                model="gpt-5.1-codex",
                tokens=AuthTokens(access_token=token),
                settings={
                    "api_base": "https://example.test/codex/",
                    "client_version": "9.9.9",
                },
                thread_id="",
                cache_key=None,
            )
        )
        self.assertEqual(resolved.api_base, "https://example.test/codex")
        self.assertEqual(resolved.headers["chatgpt-account-id"], "acct_jwt")
        self.assertEqual(resolved.headers["User-Agent"], "codex_cli_rs/9.9.9")
        self.assertNotIn("session_id", resolved.headers)

    async def test_resolve_request_requires_access_token(self) -> None:
        with self.assertRaises(RuntimeError):
            await self.provider.resolve_request(
                ProviderResolveRequest(
                    provider_id="chatgpt-subscription", model="gpt-5.1-codex", tokens=None
                )
            )

    async def test_list_models_static_fallback(self) -> None:
        models = await self.provider.list_models(
            ModelListRequest(
                provider_id="chatgpt-subscription",
                settings={"remote_model_discovery": False},
            )
        )
        ids = [m.id for m in models]
        self.assertEqual(ids[0], "gpt-6.3-astra")
        self.assertNotIn("gpt-5.1-codex", ids)
        self.assertTrue(all(m.owned_by == "openai" for m in models))
        self.assertEqual(models[0].context_window, 272000)

    async def test_list_models_remote_discovery_and_failure_fallback(self) -> None:
        tokens = AuthTokens(
            access_token="at", account_id="acct", extra={"plan_type": "plus"}
        )
        with mock.patch.object(
            oauth,
            "fetch_codex_models",
            return_value=[
                {"id": "gpt-6.3-astra", "name": "GPT-6.3-Astra", "context_window": 272000}
            ],
        ) as fetch:
            models = await self.provider.list_models(
                ModelListRequest(
                    provider_id="chatgpt-subscription", tokens=tokens, settings={}
                )
            )
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.kwargs["plan_type"], "plus")
        self.assertEqual(
            fetch.call_args.kwargs["client_version"],
            oauth.DEFAULT_CLIENT_VERSION,
        )
        self.assertEqual([m.id for m in models], ["gpt-6.3-astra"])
        self.assertEqual(models[0].name, "GPT-6.3-Astra")
        self.assertEqual(models[0].context_window, 272000)
        with mock.patch.object(
            oauth, "fetch_codex_models", side_effect=oauth.OAuthError("boom")
        ):
            fallback = await self.provider.list_models(
                ModelListRequest(
                    provider_id="chatgpt-subscription", tokens=tokens, settings={}
                )
            )
        self.assertEqual(fallback[0].id, "gpt-6.3-astra")

    async def test_get_quota_live_usage_and_header_fallback(self) -> None:
        tokens = AuthTokens(access_token="at", account_id="acct")
        payload = {
            "plan_type": "plus",
            "rate_limit": {
                "primary_window": {
                    "used_percent": 1,
                    "limit_window_seconds": 18000,
                    "reset_at": 1797508782,
                },
                "secondary_window": {
                    "used_percent": 0,
                    "limit_window_seconds": 604800,
                    "reset_at": 1798095582,
                },
            },
            "credits": {"balance": "0", "has_credits": False, "unlimited": False},
        }
        req = types.SimpleNamespace(tokens=tokens, settings={}, response_headers={})
        with mock.patch.object(oauth, "fetch_codex_usage", return_value=payload):
            res = await self.provider.get_quota(req)
        data = res.model_dump() if hasattr(res, "model_dump") else res
        self.assertTrue(data["supported"])
        self.assertEqual(data["plan_label"], "plus")
        self.assertEqual([w["label"] for w in data["windows"]], ["5h", "7d"])
        self.assertEqual(data["windows"][0]["remaining_percent"], 99.0)
        self.assertEqual(data["note"], "Credits: 0")

        # Live lookup failure -> fall back to captured x-codex-* headers
        header_req = types.SimpleNamespace(
            tokens=tokens,
            settings={},
            response_headers={
                "x-codex-plan-type": "plus",
                "x-codex-primary-used-percent": "20",
                "x-codex-primary-window-minutes": "300",
                "x-codex-secondary-used-percent": "5",
                "x-codex-secondary-window-minutes": "10080",
            },
        )
        with mock.patch.object(
            oauth, "fetch_codex_usage", side_effect=oauth.OAuthError("offline")
        ):
            fallback = await self.provider.get_quota(header_req)
        fb = fallback.model_dump() if hasattr(fallback, "model_dump") else fallback
        self.assertTrue(fb["supported"])
        self.assertEqual([w["label"] for w in fb["windows"]], ["5h", "7d"])
        self.assertEqual(fb["windows"][0]["remaining_percent"], 80.0)

        # No tokens and no headers -> unsupported
        empty = await self.provider.get_quota(
            types.SimpleNamespace(tokens=None, settings={}, response_headers={})
        )
        emp = empty.model_dump() if hasattr(empty, "model_dump") else empty
        self.assertFalse(emp["supported"])

        # live_quota disabled -> skip remote call and use headers
        with mock.patch.object(oauth, "fetch_codex_usage") as fetch:
            await self.provider.get_quota(
                types.SimpleNamespace(
                    tokens=tokens, settings={"live_quota": False}, response_headers={}
                )
            )
        fetch.assert_not_called()

    async def test_auth_refresh_rotates_and_preserves_account(self) -> None:
        tokens = AuthTokens(
            access_token="old", refresh_token="old-refresh", account_id="acct_prev"
        )
        payload = {
            "access_token": "fresh",
            "refresh_token": "rotated",
            "expires_in": 3600,
        }
        with mock.patch.object(oauth, "refresh_tokens", return_value=payload) as refresh:
            out = await self.provider.auth_refresh(
                AuthRefreshRequest(provider_id="chatgpt-subscription", tokens=tokens)
            )
        refresh.assert_called_once()
        self.assertEqual(refresh.call_args.kwargs["refresh_token"], "old-refresh")
        self.assertEqual(out.access_token, "fresh")
        self.assertEqual(out.refresh_token, "rotated")
        self.assertEqual(out.account_id, "acct_prev")

    async def test_auth_refresh_requires_refresh_token(self) -> None:
        with self.assertRaises(RuntimeError):
            await self.provider.auth_refresh(
                AuthRefreshRequest(
                    provider_id="chatgpt-subscription",
                    tokens=AuthTokens(access_token="old"),
                )
            )

    async def test_auth_revoke_and_poll(self) -> None:
        await self.provider.auth_revoke(
            AuthRevokeRequest(
                provider_id="chatgpt-subscription", tokens=AuthTokens(access_token="t")
            )
        )
        poll = await self.provider.auth_poll(
            AuthPollRequest(provider_id="chatgpt-subscription")
        )
        self.assertEqual(poll.status, "failed")


if __name__ == "__main__":
    unittest.main()
