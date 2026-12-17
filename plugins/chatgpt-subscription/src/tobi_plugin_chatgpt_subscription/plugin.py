"""ChatGPT Subscription (Codex) provider plugin for Tobi.

Implements a Tier A ``native_adapter`` provider:

* OAuth PKCE sign-in against ``auth.openai.com`` (ChatGPT Plus/Pro subscription).
* ``resolve_request`` points Tobi's native ``openai_responses`` transport at the
  ChatGPT Codex backend (``https://chatgpt.com/backend-api/codex``) with the
  Codex account headers and request-shaping protocol options.
* ``list_models`` performs best-effort remote discovery with a static fallback.
"""

from __future__ import annotations

from typing import Any

from tobi_plugin_sdk import (
    AuthCompleteRequest,
    AuthPollRequest,
    AuthPollResult,
    AuthRefreshRequest,
    AuthRevokeRequest,
    AuthStartRequest,
    AuthStartResult,
    AuthStatusRequest,
    AuthStatusResult,
    AuthTokens,
    ModelListRequest,
    ProviderModelInfo,
    ProviderPlugin,
    ProviderResolveRequest,
    ResolvedProviderRequest,
)

# Quota DTOs exist only on newer Tobi builds (``provider.quota`` RPC). Import
# them defensively so the same plugin file still loads on older app servers.
try:  # pragma: no cover - depends on the installed tobi_plugin_sdk version
    from tobi_plugin_sdk import (
        ProviderQuotaRequest,
        ProviderQuotaResult,
        QuotaWindow,
    )

    _QUOTA_SDK = True
except ImportError:  # older Tobi builds
    ProviderQuotaRequest = Any  # type: ignore[assignment,misc]
    ProviderQuotaResult = None  # type: ignore[assignment]
    QuotaWindow = None  # type: ignore[assignment]
    _QUOTA_SDK = False

from . import oauth

# Payload keys Tobi's native Responses transport may add that the ChatGPT Codex
# backend does not accept (they are rejected rather than ignored).
_CODEX_STRIP_BODY_KEYS = (
    "max_output_tokens",
    "temperature",
    "top_p",
    "presence_penalty",
    "frequency_penalty",
)


class _QuotaResultShim:
    """Minimal ``model_dump()`` carrier used when the SDK lacks quota DTOs."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = dict(data)

    def model_dump(self) -> dict[str, Any]:
        return dict(self._data)


def _quota_result(
    *,
    supported: bool,
    plan_label: str | None = None,
    windows: list[dict[str, Any]] | None = None,
    note: str | None = None,
    fetched_at: float | None = None,
    cache_ttl_s: int = 60,
) -> Any:
    windows = list(windows or [])
    payload = {
        "supported": bool(supported),
        "plan_label": plan_label,
        "windows": windows,
        "note": note,
        "fetched_at": fetched_at,
        "cache_ttl_s": int(cache_ttl_s),
    }
    if not _QUOTA_SDK:
        return _QuotaResultShim(payload)
    return ProviderQuotaResult(
        supported=bool(supported),
        plan_label=plan_label,
        windows=[QuotaWindow(**w) for w in windows],
        note=note,
        fetched_at=fetched_at,
        cache_ttl_s=int(cache_ttl_s),
    )


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_float(value: Any, default: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out > 0 else default


def _opt_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class ChatGPTSubscriptionProvider(ProviderPlugin):
    """ProviderPlugin exposing a ChatGPT subscription as a Tobi model provider."""

    # Set by ``_instantiate_provider_plugin`` from the manifest contribution.
    provider_id: str = "chatgpt-subscription"
    protocol_id: str = ""

    # ---- helpers ---------------------------------------------------------

    async def _log(self, message: str, *, level: str = "info", **fields: Any) -> None:
        if self.host is None:
            return
        try:
            await self.host.log(message, level=level, **fields)
        except Exception:  # noqa: BLE001 - logging must never break a request
            pass

    @staticmethod
    def _settings(req_settings: dict[str, Any] | None) -> dict[str, Any]:
        return dict(req_settings or {})

    @staticmethod
    def _api_base(settings: dict[str, Any]) -> str:
        base = str(settings.get("api_base") or "").strip() or oauth.CODEX_BACKEND_BASE
        return base.rstrip("/")

    @staticmethod
    def _proxy_url(settings: dict[str, Any]) -> str:
        return str(settings.get("proxy_url") or "").strip()

    @staticmethod
    def _client_version(settings: dict[str, Any]) -> str:
        raw = (
            str(settings.get("client_version") or "").strip()
            or oauth.DEFAULT_CLIENT_VERSION
        )
        # Older values (e.g. a persisted 0.55.0) make the Codex /models endpoint
        # return an empty catalog, so clamp to the minimum supported version.
        return oauth.normalize_client_version(raw)

    @staticmethod
    def _tokens_from_normalized(data: dict[str, Any]) -> AuthTokens:
        return AuthTokens(
            access_token=str(data.get("access_token") or ""),
            refresh_token=data.get("refresh_token"),
            expires_at=data.get("expires_at"),
            account_id=data.get("account_id"),
            account_label=data.get("account_label"),
            extra=dict(data.get("extra") or {}),
        )

    # ---- OAuth -----------------------------------------------------------

    async def auth_start(self, req: AuthStartRequest) -> AuthStartResult:
        if (req.mode or "oauth_pkce") != "oauth_pkce":
            raise ValueError(
                f"ChatGPT subscription sign-in only supports oauth_pkce (got {req.mode!r})."
            )
        verifier, challenge = oauth.generate_pkce()
        state = oauth.generate_state()
        redirect_uri = oauth.OAUTH_REDIRECT_URI
        auth_url = oauth.build_authorize_url(
            code_challenge=challenge,
            state=state,
            redirect_uri=redirect_uri,
        )
        await self._log("Starting ChatGPT subscription OAuth PKCE flow", level="info")
        return AuthStartResult(
            kind="oauth_pkce",
            auth_url=auth_url,
            state=state,
            callback_mode="both",
            # Newer Tobi cores bind 127.0.0.1 + ::1 (dual-stack) and use
            # http://localhost:<port>/auth/callback as the callback URL, which
            # matches the OpenAI/Codex client redirect URI exactly. Older cores
            # ignore this field and keep binding 127.0.0.1 only.
            callback_host="localhost",
            callback_port=oauth.OAUTH_CALLBACK_PORT,
            callback_path=oauth.OAUTH_CALLBACK_PATH,
            interval_s=5,
            expires_in_s=600,
            flow_state={
                "code_verifier": verifier,
                "redirect_uri": redirect_uri,
                "state": state,
            },
            cli_hint=(
                "Open the URL in a browser and sign in with your ChatGPT account. "
                "If the browser cannot reach the local callback, paste the full "
                "callback URL from the address bar back into Tobi."
            ),
        )

    async def auth_complete(self, req: AuthCompleteRequest) -> AuthTokens:
        settings = self._settings(req.settings)
        flow = dict(req.flow_state or {})
        code = str(req.code or "").strip()
        state = str(req.state or "").strip()
        if not code and req.redirect_url:
            parsed_code, parsed_state = oauth.parse_callback_input(req.redirect_url)
            code = code or parsed_code
            state = state or parsed_state
        if not code:
            raise ValueError(
                "Missing authorization code. Paste the full callback URL "
                "(or the code value) and try again."
            )
        expected_state = str(flow.get("state") or "").strip() or None
        oauth.verify_state(expected_state, state or None)
        code_verifier = str(flow.get("code_verifier") or "").strip()
        if not code_verifier:
            raise ValueError(
                "OAuth flow state was lost (missing PKCE verifier). Please restart sign-in."
            )
        redirect_uri = (
            str(flow.get("redirect_uri") or "").strip() or oauth.OAUTH_REDIRECT_URI
        )
        raw = oauth.exchange_code_for_tokens(
            code=code,
            code_verifier=code_verifier,
            redirect_uri=redirect_uri,
            timeout_s=_as_float(settings.get("timeout_s"), 30.0),
            proxy_url=self._proxy_url(settings),
            client_version=self._client_version(settings),
        )
        normalized = oauth.normalize_token_response(raw)
        await self._log(
            "ChatGPT subscription sign-in completed",
            level="info",
            account_id=normalized.get("account_id") or "",
            account_label=normalized.get("account_label") or "",
        )
        return self._tokens_from_normalized(normalized)

    async def auth_poll(self, req: AuthPollRequest) -> AuthPollResult:
        return AuthPollResult(
            status="failed",
            error="ChatGPT subscription sign-in uses the loopback OAuth flow, not device-code polling.",
        )

    async def auth_refresh(self, req: AuthRefreshRequest) -> AuthTokens:
        settings = self._settings(req.settings)
        tokens = req.tokens
        refresh_token = (
            str(tokens.refresh_token or "").strip() if tokens is not None else ""
        )
        if not refresh_token:
            raise RuntimeError(
                "ChatGPT subscription session expired and no refresh token is available. "
                "Please sign in again."
            )
        raw = oauth.refresh_tokens(
            refresh_token=refresh_token,
            timeout_s=_as_float(settings.get("timeout_s"), 30.0),
            proxy_url=self._proxy_url(settings),
            client_version=self._client_version(settings),
        )
        normalized = oauth.normalize_token_response(
            raw, previous_refresh_token=refresh_token
        )
        if not normalized.get("account_id") and tokens is not None and tokens.account_id:
            normalized["account_id"] = tokens.account_id
        if (
            not normalized.get("account_label")
            and tokens is not None
            and tokens.account_label
        ):
            normalized["account_label"] = tokens.account_label
        await self._log("Refreshed ChatGPT subscription credentials", level="info")
        return self._tokens_from_normalized(normalized)

    async def auth_revoke(self, req: AuthRevokeRequest) -> None:
        settings = self._settings(req.settings)
        tokens = req.tokens
        access_token = (
            str(tokens.access_token or "").strip() if tokens is not None else ""
        )
        if not access_token:
            return
        ok = oauth.revoke_token(
            token=access_token,
            timeout_s=min(_as_float(settings.get("timeout_s"), 30.0), 15.0),
            proxy_url=self._proxy_url(settings),
            client_version=self._client_version(settings),
        )
        await self._log(
            "ChatGPT subscription token revocation attempted",
            level="info",
            revoked=ok,
        )

    async def auth_status(self, req: AuthStatusRequest) -> AuthStatusResult:
        # OAuth PKCE credential status is tracked by Tobi core; this hook is only
        # consulted for external_cli providers.
        return AuthStatusResult(
            authenticated=False,
            mode="oauth_pkce",
            detail="ChatGPT subscription status is managed by Tobi's encrypted OAuth store.",
        )

    # ---- Tier A request resolution --------------------------------------

    async def resolve_request(
        self, req: ProviderResolveRequest
    ) -> ResolvedProviderRequest:
        settings = self._settings(req.settings)
        tokens = req.tokens
        access_token = (
            str(tokens.access_token or "").strip() if tokens is not None else ""
        )
        if not access_token:
            raise RuntimeError(
                "Not signed in to a ChatGPT subscription. Sign in to the "
                "'chatgpt-subscription' provider in Tobi first."
            )
        account_id = (
            str(tokens.account_id or "").strip() if tokens is not None else ""
        ) or oauth.extract_account_id(access_token=access_token)
        session_id = str(req.cache_key or req.thread_id or "").strip()
        headers = oauth.build_codex_headers(
            access_token=access_token,
            account_id=account_id,
            session_id=session_id,
            client_version=self._client_version(settings),
        )
        return ResolvedProviderRequest(
            protocol="openai_responses",
            api_base=self._api_base(settings),
            headers=headers,
            extra_body={},
            protocol_options={
                "force_stream": True,
                "force_store_false": True,
                "instructions_from_system": True,
                "strip_body_keys": list(_CODEX_STRIP_BODY_KEYS),
                "endpoint_path": oauth.CODEX_RESPONSES_PATH,
            },
            cache_ttl_s=300,
        )

    # ---- Model discovery -------------------------------------------------

    async def list_models(self, req: ModelListRequest) -> list[ProviderModelInfo]:
        settings = self._settings(req.settings)
        tokens = req.tokens
        access_token = (
            str(tokens.access_token or "").strip() if tokens is not None else ""
        )
        account_id = (
            str(tokens.account_id or "").strip() if tokens is not None else ""
        ) or oauth.extract_account_id(access_token=access_token)
        plan_type = ""
        if tokens is not None and isinstance(tokens.extra, dict):
            plan_type = str(tokens.extra.get("plan_type") or "").strip()
        rows: list[dict[str, Any]] = []
        if access_token and _as_bool(settings.get("remote_model_discovery"), True):
            try:
                rows = oauth.fetch_codex_models(
                    access_token=access_token,
                    account_id=account_id,
                    api_base=self._api_base(settings) or req.api_base,
                    timeout_s=min(_as_float(settings.get("timeout_s"), 30.0), 20.0),
                    proxy_url=self._proxy_url(settings),
                    client_version=self._client_version(settings),
                    plan_type=plan_type,
                )
            except Exception as exc:  # noqa: BLE001 - always fall back to static list
                await self._log(
                    "ChatGPT Codex model discovery failed; using built-in model list",
                    level="warning",
                    error=str(exc),
                )
                rows = []
        if not rows:
            rows = oauth.default_model_rows()
        out: list[ProviderModelInfo] = []
        for row in rows:
            mid = str(row.get("id") or "").strip()
            if not mid:
                continue
            out.append(
                ProviderModelInfo(
                    id=mid,
                    name=str(row.get("name") or mid),
                    owned_by=str(row.get("owned_by") or "openai"),
                    context_window=_opt_int(row.get("context_window")),
                    max_input_tokens=_opt_int(row.get("max_input_tokens")),
                    max_output_tokens=_opt_int(row.get("max_output_tokens")),
                    capabilities=row.get("capabilities")
                    if isinstance(row.get("capabilities"), dict)
                    else None,
                )
            )
        return out

    # ---- Quota / usage reporting ----------------------------------------

    async def get_quota(self, req: ProviderQuotaRequest) -> ProviderQuotaResult:
        """Report ChatGPT subscription usage windows (5h + weekly rate limits).

        Prefers the live ``GET <api_base>/usage`` snapshot; falls back to the
        passively captured ``x-codex-*`` response headers that Core forwards in
        ``req.response_headers`` when the request fails or is disabled.
        """

        settings = self._settings(getattr(req, "settings", None))
        tokens = getattr(req, "tokens", None)
        access_token = (
            str(tokens.access_token or "").strip() if tokens is not None else ""
        )
        account_id = (
            str(tokens.account_id or "").strip() if tokens is not None else ""
        ) or oauth.extract_account_id(access_token=access_token)
        snapshot: dict[str, Any] | None = None
        if access_token and _as_bool(settings.get("live_quota"), True):
            try:
                payload = oauth.fetch_codex_usage(
                    access_token=access_token,
                    account_id=account_id,
                    api_base=self._api_base(settings),
                    timeout_s=min(_as_float(settings.get("timeout_s"), 30.0), 15.0),
                    proxy_url=self._proxy_url(settings),
                    client_version=self._client_version(settings),
                )
                snapshot = oauth.parse_quota_usage_payload(payload)
            except Exception as exc:  # noqa: BLE001 - fall back to captured headers
                await self._log(
                    "ChatGPT Codex quota lookup failed; using captured rate-limit headers",
                    level="warning",
                    error=str(exc),
                )
        if not snapshot or not (snapshot.get("windows") or snapshot.get("note")):
            headers = getattr(req, "response_headers", None)
            snapshot = oauth.parse_quota_headers(headers)
        if not snapshot or not (snapshot.get("windows") or snapshot.get("note")):
            return _quota_result(supported=False)
        return _quota_result(
            supported=True,
            plan_label=snapshot.get("plan_label"),
            windows=snapshot.get("windows") or [],
            note=snapshot.get("note"),
            fetched_at=snapshot.get("fetched_at"),
            cache_ttl_s=60,
        )
