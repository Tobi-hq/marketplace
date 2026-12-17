"""Unit tests for the pure-stdlib OAuth/Codex helpers (no Tobi runtime needed)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import sys
import unittest
import urllib.error
import urllib.parse
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
PLUGIN_SRC = PLUGIN_DIR / "src"
if str(PLUGIN_SRC) not in sys.path:
    sys.path.insert(0, str(PLUGIN_SRC))

from tobi_plugin_chatgpt_subscription import oauth  # noqa: E402


def _make_jwt(claims: dict) -> str:
    header = base64.urlsafe_b64encode(
        json.dumps({"alg": "none", "typ": "JWT"}).encode()
    ).rstrip(b"=")
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
    return f"{header.decode()}.{body.decode()}.sig"


class FakeResponse:
    def __init__(self, payload: object) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


class FakeOpener:
    def __init__(self, *, response: object | None = None, error: Exception | None = None):
        self.response = response
        self.error = error
        self.calls: list[tuple[object, float | None]] = []

    def open(self, request: object, timeout: float | None = None) -> FakeResponse:
        self.calls.append((request, timeout))
        if self.error is not None:
            raise self.error
        return self.response  # type: ignore[return-value]


def _http_error(status: int, body: object, url: str = "https://auth.openai.com/oauth/token") -> urllib.error.HTTPError:
    raw = json.dumps(body).encode("utf-8")
    return urllib.error.HTTPError(
        url, status, "Bad Request", {"Content-Type": "application/json"}, io.BytesIO(raw)
    )


class PkceTests(unittest.TestCase):
    def test_pkce_verifier_is_rfc7636_compatible(self) -> None:
        verifier, challenge = oauth.generate_pkce()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertLessEqual(len(verifier), 128)
        allowed = set(
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
        )
        self.assertTrue(set(verifier) <= allowed)
        expected = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode()
        )
        self.assertEqual(challenge, expected)
        self.assertNotIn("=", challenge)

    def test_pkce_and_state_are_random(self) -> None:
        v1, _ = oauth.generate_pkce()
        v2, _ = oauth.generate_pkce()
        self.assertNotEqual(v1, v2)
        self.assertNotEqual(oauth.generate_state(), oauth.generate_state())


class AuthorizeUrlTests(unittest.TestCase):
    def test_build_authorize_url_contains_expected_params(self) -> None:
        url = oauth.build_authorize_url(code_challenge="challenge-1", state="state-1")
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "auth.openai.com")
        self.assertEqual(parsed.path, "/oauth/authorize")
        self.assertEqual(qs["response_type"], ["code"])
        self.assertEqual(qs["client_id"], [oauth.OAUTH_CLIENT_ID])
        self.assertEqual(qs["client_id"], ["app_EMoamEEZ73f0CkXaXp7hrann"])
        self.assertEqual(qs["redirect_uri"], ["http://localhost:1455/auth/callback"])
        self.assertEqual(qs["code_challenge"], ["challenge-1"])
        self.assertEqual(qs["code_challenge_method"], ["S256"])
        self.assertEqual(qs["state"], ["state-1"])
        self.assertIn("offline_access", qs["scope"][0].split())
        self.assertIn("openid", qs["scope"][0].split())
        self.assertEqual(qs["id_token_add_organizations"], ["true"])
        self.assertEqual(qs["codex_cli_simplified_flow"], ["true"])

    def test_redirect_uri_matches_callback_constants(self) -> None:
        self.assertEqual(oauth.OAUTH_CALLBACK_PORT, 1455)
        self.assertEqual(oauth.OAUTH_CALLBACK_PATH, "/auth/callback")
        self.assertEqual(
            oauth.OAUTH_REDIRECT_URI, "http://localhost:1455/auth/callback"
        )


class CallbackParsingTests(unittest.TestCase):
    def test_full_callback_url(self) -> None:
        code, state = oauth.parse_callback_input(
            "http://localhost:1455/auth/callback?code=abc123&state=xyz"
        )
        self.assertEqual(code, "abc123")
        self.assertEqual(state, "xyz")

    def test_query_string_and_bare_code(self) -> None:
        self.assertEqual(
            oauth.parse_callback_input("?code=abc&state=s"), ("abc", "s")
        )
        self.assertEqual(oauth.parse_callback_input("code=abc&state=s"), ("abc", "s"))
        self.assertEqual(oauth.parse_callback_input("just-a-code"), ("just-a-code", ""))
        self.assertEqual(oauth.parse_callback_input(""), ("", ""))


class JwtClaimTests(unittest.TestCase):
    def test_extract_account_info_from_id_token_and_access_token(self) -> None:
        id_token = _make_jwt(
            {
                "email": "user@example.com",
                "https://api.openai.com/auth": {
                    "chatgpt_account_id": "acct_123",
                    "chatgpt_plan_type": "plus",
                    "chatgpt_user_id": "user-1",
                },
            }
        )
        legacy_access = _make_jwt(
            {"https://api.openai.com/auth": {"chatgpt_account_id": "acct_fallback"}}
        )
        info = oauth.extract_account_info(access_token=legacy_access, id_token=id_token)
        self.assertEqual(info["account_id"], "acct_123")
        self.assertEqual(info["email"], "user@example.com")
        self.assertEqual(info["plan_type"], "plus")
        self.assertEqual(info["user_id"], "user-1")
        self.assertEqual(oauth.extract_account_id(access_token=legacy_access), "acct_fallback")

    def test_profile_claim_email_and_malformed_tokens(self) -> None:
        token = _make_jwt(
            {"https://api.openai.com/profile": {"email": "profile@example.com"}}
        )
        self.assertEqual(oauth.extract_account_info(id_token=token)["email"], "profile@example.com")
        self.assertEqual(oauth.decode_jwt_claims("not-a-jwt"), {})
        self.assertEqual(oauth.decode_jwt_claims(""), {})
        self.assertEqual(oauth.decode_jwt_claims("a.!!!.c"), {})


class TokenPayloadTests(unittest.TestCase):
    def test_exchange_payload(self) -> None:
        payload = oauth.build_token_exchange_payload(
            code="c", code_verifier="v", redirect_uri="http://localhost:1455/auth/callback"
        )
        self.assertEqual(payload["grant_type"], "authorization_code")
        self.assertEqual(payload["code"], "c")
        self.assertEqual(payload["code_verifier"], "v")
        self.assertEqual(payload["redirect_uri"], "http://localhost:1455/auth/callback")
        self.assertEqual(payload["client_id"], oauth.OAUTH_CLIENT_ID)

    def test_refresh_payload(self) -> None:
        payload = oauth.build_refresh_payload(refresh_token="rt")
        self.assertEqual(payload["grant_type"], "refresh_token")
        self.assertEqual(payload["refresh_token"], "rt")
        self.assertEqual(payload["client_id"], oauth.OAUTH_CLIENT_ID)
        self.assertIn("offline_access", payload["scope"])

    def test_normalize_token_response(self) -> None:
        id_token = _make_jwt(
            {
                "email": "a@b.c",
                "https://api.openai.com/auth": {"chatgpt_account_id": "acct_1"},
            }
        )
        out = oauth.normalize_token_response(
            {
                "access_token": "at",
                "refresh_token": "rt",
                "id_token": id_token,
                "expires_in": 3600,
                "scope": "openid",
                "token_type": "Bearer",
            },
            now=1000.0,
        )
        self.assertEqual(out["access_token"], "at")
        self.assertEqual(out["refresh_token"], "rt")
        self.assertEqual(out["expires_at"], 4600.0)
        self.assertEqual(out["account_id"], "acct_1")
        self.assertEqual(out["account_label"], "a@b.c")
        self.assertEqual(out["extra"]["token_type"], "Bearer")

    def test_normalize_keeps_previous_refresh_token(self) -> None:
        out = oauth.normalize_token_response(
            {"access_token": "at2", "expires_in": 10}, previous_refresh_token="old-rt", now=5.0
        )
        self.assertEqual(out["refresh_token"], "old-rt")
        self.assertEqual(out["expires_at"], 65.0)  # min TTL of 60s

    def test_normalize_requires_access_token(self) -> None:
        with self.assertRaises(oauth.OAuthError):
            oauth.normalize_token_response({"refresh_token": "rt"})

    def test_verify_state(self) -> None:
        oauth.verify_state("abc", "abc")
        oauth.verify_state(None, "abc")
        oauth.verify_state("abc", None)
        with self.assertRaises(ValueError):
            oauth.verify_state("abc", "def")


class HttpTests(unittest.TestCase):
    def test_exchange_code_success_with_fake_opener(self) -> None:
        opener = FakeOpener(response=FakeResponse({"access_token": "at", "expires_in": 60}))
        data = oauth.exchange_code_for_tokens(
            code="c", code_verifier="v", opener=opener, timeout_s=12.0
        )
        self.assertEqual(data["access_token"], "at")
        request, timeout = opener.calls[0]
        self.assertEqual(request.full_url, oauth.OAUTH_TOKEN_URL)
        self.assertEqual(timeout, 12.0)
        self.assertEqual(request.get_header("Content-type"), "application/json")
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["grant_type"], "authorization_code")
        self.assertEqual(body["code_verifier"], "v")

    def test_http_error_is_mapped_to_oauth_error(self) -> None:
        opener = FakeOpener(
            error=_http_error(
                400,
                {"error": {"code": "invalid_grant", "message": "Bad code"}},
            )
        )
        with self.assertRaises(oauth.OAuthError) as ctx:
            oauth.exchange_code_for_tokens(code="c", code_verifier="v", opener=opener)
        exc = ctx.exception
        self.assertEqual(exc.status, 400)
        self.assertEqual(exc.error, "invalid_grant")
        self.assertIn("Bad code", str(exc))

    def test_flat_oauth_error_body(self) -> None:
        opener = FakeOpener(
            error=_http_error(
                401,
                {"error": "invalid_client", "error_description": "Unknown client"},
            )
        )
        with self.assertRaises(oauth.OAuthError) as ctx:
            oauth.refresh_tokens(refresh_token="rt", opener=opener)
        self.assertEqual(ctx.exception.error, "invalid_client")
        self.assertIn("Unknown client", str(ctx.exception))

    def test_network_error_is_mapped(self) -> None:
        opener = FakeOpener(error=urllib.error.URLError("dns failure"))
        with self.assertRaises(oauth.OAuthError) as ctx:
            oauth.refresh_tokens(refresh_token="rt", opener=opener)
        self.assertIn("Could not reach", str(ctx.exception))

    def test_revoke_is_best_effort(self) -> None:
        opener = FakeOpener(error=_http_error(400, {"error": "invalid_request"}))
        self.assertFalse(oauth.revoke_token(token="t", opener=opener))
        ok_opener = FakeOpener(response=FakeResponse({"ok": True}))
        self.assertTrue(oauth.revoke_token(token="t", opener=ok_opener))


class CodexHeaderTests(unittest.TestCase):
    def test_headers(self) -> None:
        headers = oauth.build_codex_headers(
            access_token="at",
            account_id="acct",
            session_id="sess-1",
            client_version="1.2.3",
        )
        self.assertEqual(headers["Authorization"], "Bearer at")
        self.assertEqual(headers["chatgpt-account-id"], "acct")
        self.assertEqual(headers["OpenAI-Beta"], "responses=experimental")
        self.assertEqual(headers["originator"], "codex_cli_rs")
        self.assertEqual(headers["User-Agent"], "codex_cli_rs/1.2.3")
        self.assertEqual(headers["Accept"], "text/event-stream")
        self.assertEqual(headers["session_id"], "sess-1")

    def test_optional_fields_omitted(self) -> None:
        headers = oauth.build_codex_headers(access_token="at")
        self.assertNotIn("chatgpt-account-id", headers)
        self.assertNotIn("session_id", headers)
        self.assertEqual(headers["User-Agent"], f"codex_cli_rs/{oauth.DEFAULT_CLIENT_VERSION}")

    def test_user_agent_fallback(self) -> None:
        self.assertEqual(oauth.user_agent("  "), f"codex_cli_rs/{oauth.DEFAULT_CLIENT_VERSION}")
        self.assertEqual(oauth.user_agent("0.55.0"), f"codex_cli_rs/{oauth.DEFAULT_CLIENT_VERSION}")

    def test_normalize_client_version(self) -> None:
        self.assertEqual(oauth.DEFAULT_CLIENT_VERSION, "1.0.0")
        self.assertEqual(oauth.normalize_client_version(""), "1.0.0")
        self.assertEqual(oauth.normalize_client_version("0.55.0"), "1.0.0")
        self.assertEqual(oauth.normalize_client_version("0.99.9"), "1.0.0")
        self.assertEqual(oauth.normalize_client_version("1.0.0"), "1.0.0")
        self.assertEqual(oauth.normalize_client_version("1.7.2"), "1.7.2")
        self.assertEqual(oauth.normalize_client_version("2.0.0-beta.1"), "2.0.0-beta.1")


class ModelDiscoveryTests(unittest.TestCase):
    def test_parse_models_payload_shapes(self) -> None:
        rows = oauth.parse_models_payload(
            {
                "models": [
                    {"slug": "gpt-5.1-codex", "display_name": "GPT-5.1 Codex"},
                    {"id": "gpt-5-codex", "context_window": 400000},
                    "gpt-5.1-codex",
                    {"id": "gpt-5-codex", "name": "dupe"},
                ]
            }
        )
        self.assertEqual([r["id"] for r in rows], ["gpt-5.1-codex", "gpt-5-codex"])
        self.assertEqual(rows[0]["name"], "GPT-5.1 Codex")
        self.assertEqual(rows[1]["context_window"], 400000)
        self.assertEqual(len(oauth.parse_models_payload([{"id": "a"}])), 1)
        self.assertEqual(len(oauth.parse_models_payload({"data": [{"id": "b"}]})), 1)
        self.assertEqual(oauth.parse_models_payload({"unexpected": 1}), [])

    def test_parse_codex_catalog_filters_hidden_and_plan(self) -> None:
        payload = {
            "models": [
                {
                    "slug": "gpt-6.3-astra",
                    "display_name": "GPT-6.3-Astra",
                    "visibility": "list",
                    "available_in_plans": ["plus", "pro"],
                    "context_window": 272000,
                    "max_context_window": 872000,
                },
                {
                    "slug": "gpt-hidden",
                    "display_name": "Hidden",
                    "visibility": "hide",
                    "available_in_plans": ["plus"],
                },
                {
                    "slug": "gpt-pro-only",
                    "display_name": "Pro Only",
                    "visibility": "list",
                    "available_in_plans": ["pro"],
                },
                {"slug": "codex-auto-review", "visibility": "hide"},
            ]
        }
        plus_rows = oauth.parse_models_payload(payload, plan_type="plus")
        self.assertEqual([r["id"] for r in plus_rows], ["gpt-6.3-astra"])
        self.assertEqual(plus_rows[0]["name"], "GPT-6.3-Astra")
        self.assertEqual(plus_rows[0]["context_window"], 272000)
        self.assertNotIn("max_context_window", plus_rows[0])
        pro_rows = oauth.parse_models_payload(payload, plan_type="pro")
        self.assertEqual([r["id"] for r in pro_rows], ["gpt-6.3-astra", "gpt-pro-only"])
        all_rows = oauth.parse_models_payload(payload)
        self.assertEqual([r["id"] for r in all_rows], ["gpt-6.3-astra", "gpt-pro-only"])

    def test_fetch_codex_models_request_shape(self) -> None:
        opener = FakeOpener(
            response=FakeResponse(
                {"models": [{"slug": "gpt-6.3-astra", "visibility": "list"}]}
            )
        )
        rows = oauth.fetch_codex_models(
            access_token="at",
            account_id="acct",
            api_base="https://chatgpt.com/backend-api/codex/",
            client_version="0.55.0",
            opener=opener,
        )
        self.assertEqual(rows[0]["id"], "gpt-6.3-astra")
        request, _ = opener.calls[0]
        self.assertEqual(
            request.full_url,
            "https://chatgpt.com/backend-api/codex/models?client_version=1.0.0",
        )
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Authorization"), "Bearer at")
        self.assertEqual(request.get_header("Chatgpt-account-id"), "acct")
        self.assertEqual(request.get_header("User-agent"), "codex_cli_rs/1.0.0")

    def test_default_models_include_codex(self) -> None:
        ids = [row["id"] for row in oauth.default_model_rows()]
        self.assertEqual(ids[0], "gpt-6.3-astra")
        self.assertIn("gpt-6-sol", ids)
        self.assertNotIn("gpt-5.1-codex", ids)
        self.assertNotIn("codex-auto-review", ids)


class QuotaTests(unittest.TestCase):
    USAGE_PAYLOAD = {
        "plan_type": "plus",
        "rate_limit": {
            "allowed": True,
            "limit_reached": False,
            "primary_window": {
                "used_percent": 1,
                "limit_window_seconds": 18000,
                "reset_after_seconds": 13752,
                "reset_at": 1797508782,
            },
            "secondary_window": {
                "used_percent": 0,
                "limit_window_seconds": 604800,
                "reset_after_seconds": 600552,
                "reset_at": 1798095582,
            },
        },
        "credits": {
            "has_credits": False,
            "unlimited": False,
            "overage_limit_reached": False,
            "balance": "0",
        },
        "spend_control": {"reached": False, "individual_limit": None},
    }

    def test_parse_quota_usage_payload(self) -> None:
        snap = oauth.parse_quota_usage_payload(self.USAGE_PAYLOAD, now=1797495031.0)
        self.assertIsNotNone(snap)
        self.assertEqual(snap["plan_label"], "plus")
        self.assertEqual([w["label"] for w in snap["windows"]], ["5h", "7d"])
        self.assertEqual(snap["windows"][0]["used_percent"], 1.0)
        self.assertEqual(snap["windows"][0]["remaining_percent"], 99.0)
        self.assertEqual(snap["windows"][0]["reset_at"], 1797508782.0)
        self.assertEqual(snap["windows"][0]["unit"], "%")
        self.assertEqual(snap["windows"][1]["remaining_percent"], 100.0)
        self.assertEqual(snap["note"], "Credits: 0")
        self.assertEqual(snap["fetched_at"], 1797495031.0)

    def test_parse_quota_usage_relative_reset_and_notes(self) -> None:
        payload = {
            "plan_type": "pro",
            "rate_limit": {
                "limit_reached": True,
                "primary_window": {
                    "used_percent": 100,
                    "limit_window_seconds": 3600,
                    "reset_after_seconds": 120,
                },
            },
            "credits": {"unlimited": True, "overage_limit_reached": True},
            "spend_control": {"reached": True},
            "rate_limit_reached_type": "primary",
        }
        snap = oauth.parse_quota_usage_payload(payload, now=1000.0)
        self.assertEqual(snap["windows"][0]["label"], "1h")
        self.assertEqual(snap["windows"][0]["reset_at"], 1120.0)
        self.assertEqual(snap["windows"][0]["remaining_percent"], 0.0)
        self.assertIn("Credits: unlimited", snap["note"])
        self.assertIn("Overage limit reached", snap["note"])
        self.assertIn("Rate limit reached: primary", snap["note"])
        self.assertIn("Spend control limit reached", snap["note"])

    def test_parse_quota_usage_empty(self) -> None:
        self.assertIsNone(oauth.parse_quota_usage_payload({}))
        self.assertIsNone(oauth.parse_quota_usage_payload(None))
        self.assertIsNone(oauth.parse_quota_usage_payload({"plan_type": "plus"}))

    def test_parse_quota_headers_codex(self) -> None:
        snap = oauth.parse_quota_headers(
            {
                "x-codex-plan-type": "pro",
                "x-codex-credits-balance": "42.5",
                "x-codex-primary-used-percent": "25",
                "x-codex-primary-window-minutes": "300",
                "x-codex-primary-reset-after-seconds": "1800",
                "x-codex-secondary-used-percent": "10",
                "x-codex-secondary-window-minutes": "10080",
            },
            now=1_700_000_000.0,
        )
        self.assertIsNotNone(snap)
        self.assertEqual(snap["plan_label"], "pro")
        self.assertEqual(snap["note"], "Credits: 42.5")
        self.assertEqual([w["label"] for w in snap["windows"]], ["5h", "7d"])
        self.assertEqual(snap["windows"][0]["remaining_percent"], 75.0)
        self.assertEqual(snap["windows"][0]["reset_at"], 1_700_001_800.0)
        self.assertEqual(snap["windows"][1]["remaining_percent"], 90.0)

    def test_parse_quota_headers_ignores_unrelated(self) -> None:
        self.assertIsNone(oauth.parse_quota_headers({}))
        self.assertIsNone(oauth.parse_quota_headers(None))
        self.assertIsNone(
            oauth.parse_quota_headers({"content-type": "text/event-stream"})
        )

    def test_fetch_codex_usage_request_shape(self) -> None:
        opener = FakeOpener(response=FakeResponse(self.USAGE_PAYLOAD))
        data = oauth.fetch_codex_usage(
            access_token="at",
            account_id="acct",
            api_base="https://chatgpt.com/backend-api/codex/",
            client_version="1.0.0",
            opener=opener,
        )
        self.assertEqual(data["plan_type"], "plus")
        request, _ = opener.calls[0]
        self.assertEqual(
            request.full_url, "https://chatgpt.com/backend-api/codex/usage"
        )
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Authorization"), "Bearer at")
        self.assertEqual(request.get_header("Chatgpt-account-id"), "acct")
        self.assertEqual(request.get_header("User-agent"), "codex_cli_rs/1.0.0")

    def test_fetch_codex_usage_errors(self) -> None:
        opener = FakeOpener(
            error=_http_error(401, {"error": {"code": "unauthorized", "message": "nope"}})
        )
        with self.assertRaises(oauth.OAuthError) as ctx:
            oauth.fetch_codex_usage(access_token="at", opener=opener)
        self.assertEqual(ctx.exception.status, 401)


if __name__ == "__main__":
    unittest.main()
