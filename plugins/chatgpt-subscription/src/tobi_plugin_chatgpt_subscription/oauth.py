"""Pure-stdlib OpenAI OAuth + ChatGPT Codex backend helpers.

This module deliberately has **zero** third-party and zero ``tobi_plugin_sdk``
imports so it can be unit-tested with a stock Python interpreter. The provider
class in :mod:`.plugin` layers the SDK DTOs on top of these helpers.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any

# --- OAuth client constants (public ChatGPT/Codex desktop client) -------------
OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
OAUTH_AUTHORIZE_URL = "https://auth.openai.com/oauth/authorize"
OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
OAUTH_REVOKE_URL = "https://auth.openai.com/oauth/revoke"
OAUTH_SCOPES = "openid profile email offline_access"

# The registered loopback redirect URI for the Codex client uses "localhost".
# Tobi's core loopback server binds 127.0.0.1 on this port/path, which is what
# localhost resolves to in practice (the same combination the Codex CLI uses).
OAUTH_CALLBACK_HOST = "localhost"
OAUTH_CALLBACK_PORT = 1455
OAUTH_CALLBACK_PATH = "/auth/callback"
OAUTH_REDIRECT_URI = (
    f"http://{OAUTH_CALLBACK_HOST}:{OAUTH_CALLBACK_PORT}{OAUTH_CALLBACK_PATH}"
)

# --- ChatGPT Codex backend constants ------------------------------------------
CODEX_BACKEND_BASE = "https://chatgpt.com/backend-api/codex"
CODEX_RESPONSES_PATH = "/responses"
CODEX_MODELS_PATH = "/models"
CODEX_USAGE_PATH = "/usage"
CODEX_ORIGINATOR = "codex_cli_rs"
CODEX_BETA_HEADER = "responses=experimental"
# The Codex ``/models`` endpoint only returns the subscription catalog for
# client versions >= 1.0.0 (older versions get ``{"models": []}``).
DEFAULT_CLIENT_VERSION = "1.0.0"
_MIN_CATALOG_CLIENT_VERSION = (1, 0, 0)

_AUTH_CLAIM = "https://api.openai.com/auth"
_PROFILE_CLAIM = "https://api.openai.com/profile"

# Built-in fallback catalog shown when remote discovery is unavailable.
# Mirrors the visible (``visibility == "list"``) Codex subscription models;
# keep in sync with ``GET /backend-api/codex/models`` when OpenAI ships new
# generations. Hidden/internal entries (``gpt-reserve``, ``codex-auto-review``,
# retiring legacy models) are intentionally excluded.
DEFAULT_CODEX_MODELS: tuple[dict[str, Any], ...] = (
    {"id": "gpt-6.3-astra", "name": "GPT-6.3-Astra", "owned_by": "openai", "context_window": 272000},
    {"id": "gpt-6.2-astra", "name": "GPT-6.2-Astra", "owned_by": "openai", "context_window": 272000},
    {"id": "gpt-6.2-sol", "name": "GPT-6.2-Sol", "owned_by": "openai", "context_window": 500000},
    {"id": "gpt-6.1-terra", "name": "GPT-6.1 Terra", "owned_by": "openai", "context_window": 500000},
    {"id": "gpt-6.1-sol", "name": "GPT-6.1-Sol", "owned_by": "openai", "context_window": 500000},
    {"id": "gpt-6-astra", "name": "GPT-6-Astra", "owned_by": "openai", "context_window": 272000},
    {"id": "gpt-6-sol", "name": "GPT-6-Sol", "owned_by": "openai", "context_window": 272000},
    {"id": "gpt-6-luna", "name": "GPT-6-Luna", "owned_by": "openai", "context_window": 272000},
    {"id": "gpt-5.6-luna", "name": "GPT-5.6-Luna", "owned_by": "openai", "context_window": 272000},
)


class OAuthError(RuntimeError):
    """Structured OAuth / backend HTTP error surfaced to the Tobi UI."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        error: str | None = None,
        error_description: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.error = error
        self.error_description = error_description


# --- PKCE / state helpers ------------------------------------------------------


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def generate_pkce() -> tuple[str, str]:
    """Return an RFC 7636 ``(code_verifier, code_challenge)`` pair (S256)."""

    verifier = _b64url(secrets.token_bytes(64))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def generate_state() -> str:
    return _b64url(secrets.token_bytes(24))


def build_authorize_url(
    *,
    code_challenge: str,
    state: str,
    redirect_uri: str = OAUTH_REDIRECT_URI,
    client_id: str = OAUTH_CLIENT_ID,
    scopes: str = OAUTH_SCOPES,
) -> str:
    """Build the ChatGPT OAuth authorize URL for the PKCE authorization-code flow."""

    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scopes,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
        "id_token_add_organizations": "true",
        "codex_cli_simplified_flow": "true",
        "originator": CODEX_ORIGINATOR,
    }
    return f"{OAUTH_AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"


def parse_callback_input(raw: str) -> tuple[str, str]:
    """Parse user-supplied manual-paste input into ``(code, state)``.

    Accepts a full callback URL (``http://localhost:1455/auth/callback?code=...``),
    a bare query string (``?code=...&state=...`` / ``code=...&state=...``), or a
    bare authorization code.
    """

    text = (raw or "").strip()
    if not text:
        return "", ""
    looks_like_url = (
        "://" in text or text.startswith("?") or "code=" in text or "error=" in text
    )
    if looks_like_url:
        candidate = text
        if candidate.startswith("?"):
            candidate = f"http://127.0.0.1/{candidate}"
        elif "://" not in candidate:
            candidate = f"http://127.0.0.1/?{candidate}"
        parsed = urllib.parse.urlparse(candidate)
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        code = (qs.get("code") or [""])[0]
        state = (qs.get("state") or [""])[0]
        if code:
            return code, state
    return text, ""


# --- JWT claim extraction ------------------------------------------------------


def decode_jwt_claims(token: str | None) -> dict[str, Any]:
    """Decode (without verifying) the payload segment of a JWT."""

    if not token or token.count(".") < 2:
        return {}
    segment = token.split(".")[1]
    padding = "=" * (-len(segment) % 4)
    try:
        raw = base64.urlsafe_b64decode(segment + padding)
        claims = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001 - malformed tokens are simply ignored
        return {}
    return claims if isinstance(claims, dict) else {}


def extract_account_info(
    *, access_token: str = "", id_token: str = ""
) -> dict[str, str]:
    """Extract ``account_id`` / ``email`` / ``plan_type`` / ``user_id`` from JWT claims."""

    info = {"account_id": "", "email": "", "plan_type": "", "user_id": ""}
    for token in (id_token, access_token):
        claims = decode_jwt_claims(token)
        if not claims:
            continue
        auth = claims.get(_AUTH_CLAIM)
        if isinstance(auth, dict):
            info["account_id"] = info["account_id"] or str(
                auth.get("chatgpt_account_id") or auth.get("account_id") or ""
            )
            info["plan_type"] = info["plan_type"] or str(
                auth.get("chatgpt_plan_type") or ""
            )
            info["user_id"] = info["user_id"] or str(
                auth.get("chatgpt_user_id") or auth.get("user_id") or ""
            )
        profile = claims.get(_PROFILE_CLAIM)
        if isinstance(profile, dict):
            info["email"] = info["email"] or str(profile.get("email") or "")
        info["email"] = info["email"] or str(claims.get("email") or "")
        info["account_id"] = info["account_id"] or str(
            claims.get("chatgpt_account_id") or claims.get("account_id") or ""
        )
    return info


def extract_account_id(access_token: str = "", id_token: str = "") -> str:
    return extract_account_info(access_token=access_token, id_token=id_token)["account_id"]


# --- HTTP plumbing -------------------------------------------------------------


def normalize_client_version(client_version: str | None) -> str:
    """Return a Codex client version that is new enough for model discovery."""

    raw = (client_version or "").strip()
    parts: list[int] = []
    for token in raw.split(".")[:3]:
        digits = ""
        for ch in token:
            if ch.isdigit():
                digits += ch
            else:
                break
        if not digits:
            break
        parts.append(int(digits))
    if tuple(parts) < _MIN_CATALOG_CLIENT_VERSION:
        return DEFAULT_CLIENT_VERSION
    return raw


def user_agent(client_version: str = DEFAULT_CLIENT_VERSION) -> str:
    version = normalize_client_version(client_version)
    return f"{CODEX_ORIGINATOR}/{version}"


def _build_opener(proxy_url: str = "") -> urllib.request.OpenerDirector:
    proxy = (proxy_url or "").strip()
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
    # Default opener honors HTTPS_PROXY / ALL_PROXY env vars and OS proxy settings.
    return urllib.request.build_opener()


def _parse_error_body(raw: bytes) -> tuple[str, str]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        text = raw.decode("utf-8", errors="replace").strip()
        return "", text[:400]
    if not isinstance(data, dict):
        return "", str(data)[:400]
    err = data.get("error")
    if isinstance(err, dict):
        code = str(err.get("code") or err.get("type") or "")
        desc = str(err.get("message") or err.get("error_description") or "")
        return code, desc
    code = str(err or "")
    desc = str(data.get("error_description") or data.get("message") or data.get("detail") or "")
    return code, desc


def _format_http_error(url: str, status: int, code: str, desc: str) -> str:
    label = code or "HTTP error"
    detail = f"{label}: {desc}" if desc and desc != code else label
    return f"OpenAI request to {url} failed ({status}): {detail}"


def _post_json(
    url: str,
    payload: dict[str, Any],
    *,
    timeout_s: float = 30.0,
    proxy_url: str = "",
    client_version: str = DEFAULT_CLIENT_VERSION,
    opener: Any | None = None,
) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": user_agent(client_version),
    }
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    active_opener = opener if opener is not None else _build_opener(proxy_url)
    try:
        with active_opener.open(request, timeout=timeout_s) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        err_body = b""
        try:
            err_body = exc.read() or b""
        except Exception:  # noqa: BLE001
            pass
        code, desc = _parse_error_body(err_body)
        raise OAuthError(
            _format_http_error(url, exc.code, code, desc),
            status=exc.code,
            error=code or None,
            error_description=desc or None,
        ) from exc
    except urllib.error.URLError as exc:
        raise OAuthError(
            f"Could not reach {url}: {getattr(exc, 'reason', exc)}"
        ) from exc
    except TimeoutError as exc:
        raise OAuthError(f"Request to {url} timed out after {timeout_s:g}s") from exc
    except OSError as exc:
        raise OAuthError(f"Network error talking to {url}: {exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise OAuthError(
            f"Unexpected non-JSON response from {url}: {raw[:200]!r}"
        ) from exc
    if not isinstance(data, dict):
        raise OAuthError(f"Unexpected response shape from {url}")
    return data


# --- Token exchange / refresh / revoke -----------------------------------------


def build_token_exchange_payload(
    *,
    code: str,
    code_verifier: str,
    redirect_uri: str = OAUTH_REDIRECT_URI,
    client_id: str = OAUTH_CLIENT_ID,
) -> dict[str, str]:
    return {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": code_verifier,
    }


def build_refresh_payload(
    *,
    refresh_token: str,
    client_id: str = OAUTH_CLIENT_ID,
    scopes: str = OAUTH_SCOPES,
) -> dict[str, str]:
    return {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "scope": scopes,
    }


def exchange_code_for_tokens(
    *,
    code: str,
    code_verifier: str,
    redirect_uri: str = OAUTH_REDIRECT_URI,
    client_id: str = OAUTH_CLIENT_ID,
    timeout_s: float = 30.0,
    proxy_url: str = "",
    client_version: str = DEFAULT_CLIENT_VERSION,
    opener: Any | None = None,
) -> dict[str, Any]:
    return _post_json(
        OAUTH_TOKEN_URL,
        build_token_exchange_payload(
            code=code,
            code_verifier=code_verifier,
            redirect_uri=redirect_uri,
            client_id=client_id,
        ),
        timeout_s=timeout_s,
        proxy_url=proxy_url,
        client_version=client_version,
        opener=opener,
    )


def refresh_tokens(
    *,
    refresh_token: str,
    client_id: str = OAUTH_CLIENT_ID,
    scopes: str = OAUTH_SCOPES,
    timeout_s: float = 30.0,
    proxy_url: str = "",
    client_version: str = DEFAULT_CLIENT_VERSION,
    opener: Any | None = None,
) -> dict[str, Any]:
    return _post_json(
        OAUTH_TOKEN_URL,
        build_refresh_payload(
            refresh_token=refresh_token, client_id=client_id, scopes=scopes
        ),
        timeout_s=timeout_s,
        proxy_url=proxy_url,
        client_version=client_version,
        opener=opener,
    )


def revoke_token(
    *,
    token: str,
    client_id: str = OAUTH_CLIENT_ID,
    timeout_s: float = 15.0,
    proxy_url: str = "",
    client_version: str = DEFAULT_CLIENT_VERSION,
    opener: Any | None = None,
) -> bool:
    """Best-effort token revocation; returns ``True`` on success."""

    if not token:
        return False
    try:
        _post_json(
            OAUTH_REVOKE_URL,
            {"client_id": client_id, "token": token},
            timeout_s=timeout_s,
            proxy_url=proxy_url,
            client_version=client_version,
            opener=opener,
        )
        return True
    except OAuthError:
        return False


def normalize_token_response(
    data: dict[str, Any],
    *,
    previous_refresh_token: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Normalize a token endpoint response into Tobi-friendly credential fields."""

    access_token = str(data.get("access_token") or "").strip()
    if not access_token:
        raise OAuthError("Token endpoint did not return an access_token")
    refresh_token = (
        str(data.get("refresh_token") or previous_refresh_token or "").strip() or None
    )
    id_token = str(data.get("id_token") or "").strip()
    expires_in = data.get("expires_in")
    try:
        expires_in_f = float(expires_in) if expires_in is not None else 3600.0
    except (TypeError, ValueError):
        expires_in_f = 3600.0
    created = time.time() if now is None else now
    account = extract_account_info(access_token=access_token, id_token=id_token)
    extra: dict[str, Any] = {}
    for key in ("scope", "token_type"):
        val = data.get(key)
        if val:
            extra[key] = str(val)
    if account["plan_type"]:
        extra["plan_type"] = account["plan_type"]
    if account["user_id"]:
        extra["user_id"] = account["user_id"]
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": created + max(60.0, expires_in_f),
        "account_id": account["account_id"] or None,
        "account_label": account["email"] or account["user_id"] or None,
        "extra": extra,
    }


def verify_state(expected: str | None, received: str | None) -> None:
    """Raise ``ValueError`` when both sides are present and differ."""

    if expected and received and not hmac.compare_digest(str(received), str(expected)):
        raise ValueError("OAuth state parameter mismatch; please restart sign-in.")


# --- Codex backend request headers + model discovery ---------------------------


def build_codex_headers(
    *,
    access_token: str,
    account_id: str = "",
    session_id: str = "",
    client_version: str = DEFAULT_CLIENT_VERSION,
) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "OpenAI-Beta": CODEX_BETA_HEADER,
        "originator": CODEX_ORIGINATOR,
        "User-Agent": user_agent(client_version),
        "Accept": "text/event-stream",
    }
    if account_id:
        headers["chatgpt-account-id"] = account_id
    if session_id:
        headers["session_id"] = session_id
    return headers


def parse_models_payload(
    data: Any, *, plan_type: str = ""
) -> list[dict[str, Any]]:
    """Extract model rows from the Codex ``/models`` (or OpenAI-style) payload.

    Codex entries carry ``slug``, ``display_name``, ``visibility``,
    ``available_in_plans`` and context limits. Hidden/internal models
    (``visibility == "hide"``) and models not offered on the signed-in plan are
    filtered out so the Tobi model picker only shows usable models.
    """

    plan = (plan_type or "").strip().lower()
    rows: Any = None
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        for key in ("models", "data", "items"):
            val = data.get(key)
            if isinstance(val, list):
                rows = val
                break
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows or []:
        if isinstance(row, dict):
            visibility = str(row.get("visibility") or "").strip().lower()
            if visibility and visibility not in ("list", "show", "visible"):
                continue
            plans = row.get("available_in_plans")
            if plan and isinstance(plans, list) and plans:
                if plan not in {str(p).strip().lower() for p in plans}:
                    continue
        if isinstance(row, str):
            mid, name, extra = row.strip(), row.strip(), {}
        elif isinstance(row, dict):
            mid = str(
                row.get("id")
                or row.get("slug")
                or row.get("model")
                or row.get("name")
                or ""
            ).strip()
            name = str(
                row.get("display_name")
                or row.get("displayName")
                or row.get("title")
                or row.get("name")
                or mid
            ).strip()
            extra = {}
            if row.get("owned_by") is not None:
                extra["owned_by"] = row.get("owned_by")
            for src, dst in (
                ("context_window", "context_window"),
                ("contextWindow", "context_window"),
                ("max_input_tokens", "max_input_tokens"),
                ("max_output_tokens", "max_output_tokens"),
            ):
                if row.get(src) is not None and dst not in extra:
                    extra[dst] = row.get(src)
        else:
            continue
        if not mid or mid in seen:
            continue
        seen.add(mid)
        item: dict[str, Any] = {"id": mid, "name": name or mid}
        item.update(extra)
        out.append(item)
    return out



def _get_json(
    url: str,
    *,
    headers: dict[str, str],
    timeout_s: float,
    proxy_url: str,
    opener: Any | None,
    label: str,
) -> Any:
    request = urllib.request.Request(url, headers=headers, method="GET")
    active_opener = opener if opener is not None else _build_opener(proxy_url)
    try:
        with active_opener.open(request, timeout=timeout_s) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        err_body = b""
        try:
            err_body = exc.read() or b""
        except Exception:  # noqa: BLE001
            pass
        code, desc = _parse_error_body(err_body)
        raise OAuthError(
            _format_http_error(url, exc.code, code, desc),
            status=exc.code,
            error=code or None,
            error_description=desc or None,
        ) from exc
    except urllib.error.URLError as exc:
        raise OAuthError(f"Could not reach {url}: {getattr(exc, 'reason', exc)}") from exc
    except TimeoutError as exc:
        raise OAuthError(f"{label} timed out after {timeout_s:g}s") from exc
    except OSError as exc:
        raise OAuthError(f"Network error talking to {url}: {exc}") from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise OAuthError(f"Unexpected non-JSON {label.lower()} from {url}") from exc


def _codex_get_headers(
    access_token: str, account_id: str, client_version: str
) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "User-Agent": user_agent(client_version),
        "OpenAI-Beta": CODEX_BETA_HEADER,
        "originator": CODEX_ORIGINATOR,
    }
    if account_id:
        headers["chatgpt-account-id"] = account_id
    return headers


def fetch_codex_models(
    *,
    access_token: str,
    account_id: str = "",
    api_base: str = CODEX_BACKEND_BASE,
    timeout_s: float = 20.0,
    proxy_url: str = "",
    client_version: str = DEFAULT_CLIENT_VERSION,
    plan_type: str = "",
    opener: Any | None = None,
) -> list[dict[str, Any]]:
    base = (api_base or CODEX_BACKEND_BASE).rstrip("/")
    version = normalize_client_version(client_version)
    query = urllib.parse.urlencode({"client_version": version})
    url = f"{base}{CODEX_MODELS_PATH}?{query}"
    data = _get_json(
        url,
        headers=_codex_get_headers(access_token, account_id, version),
        timeout_s=timeout_s,
        proxy_url=proxy_url,
        opener=opener,
        label="Model discovery",
    )
    return parse_models_payload(data, plan_type=plan_type)


def fetch_codex_usage(
    *,
    access_token: str,
    account_id: str = "",
    api_base: str = CODEX_BACKEND_BASE,
    timeout_s: float = 15.0,
    proxy_url: str = "",
    client_version: str = DEFAULT_CLIENT_VERSION,
    opener: Any | None = None,
) -> dict[str, Any]:
    """Fetch the ChatGPT Codex usage/quota snapshot (``GET <api_base>/usage``)."""

    base = (api_base or CODEX_BACKEND_BASE).rstrip("/")
    version = normalize_client_version(client_version)
    url = f"{base}{CODEX_USAGE_PATH}"
    data = _get_json(
        url,
        headers=_codex_get_headers(access_token, account_id, version),
        timeout_s=timeout_s,
        proxy_url=proxy_url,
        opener=opener,
        label="Quota lookup",
    )
    if not isinstance(data, dict):
        raise OAuthError(f"Unexpected quota response shape from {url}")
    return data


def default_model_rows() -> list[dict[str, Any]]:
    return [dict(row) for row in DEFAULT_CODEX_MODELS]


# --- Quota / usage-limit normalization ------------------------------------------

_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(d|h|m|s|ms)", re.IGNORECASE)


def _opt_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _parse_reset_ts(value: Any, *, now: float) -> float | None:
    """Parse epoch / relative-second / ISO-8601 / duration reset values."""

    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    num = _opt_float(raw)
    if num is not None:
        return num if num >= 1e8 else (now + max(0.0, num))
    if "T" in raw or ("-" in raw and ":" in raw):
        try:
            iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            return datetime.fromisoformat(iso).timestamp()
        except ValueError:
            pass
    matches = _DURATION_PART_RE.findall(raw)
    if matches:
        mult = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
        delta = sum(float(n) * mult[u.lower()] for n, u in matches)
        return now + max(0.0, delta)
    return None


def _format_window_label(window_seconds: float | None) -> str:
    if window_seconds is None or window_seconds <= 0:
        return "Window"
    secs = int(round(window_seconds))
    if secs == 18000:
        return "5h"
    if secs == 604800:
        return "7d"
    if secs >= 86400 and secs % 86400 == 0:
        return f"{secs // 86400}d"
    if secs >= 3600 and secs % 3600 == 0:
        return f"{secs // 3600}h"
    if secs >= 60 and secs % 60 == 0:
        return f"{secs // 60}m"
    return f"{secs}s"


def _format_window_label_from_minutes(window_minutes: float | None) -> str:
    if window_minutes is not None and window_minutes > 0:
        return _format_window_label(window_minutes * 60.0)
    return "Window"


def _quota_window(
    *,
    label: str,
    used_percent: float,
    reset_at: float | None,
) -> dict[str, Any]:
    clamped = round(max(0.0, min(100.0, used_percent)), 1)
    return {
        "label": label,
        "used_percent": clamped,
        "remaining_percent": round(max(0.0, min(100.0, 100.0 - clamped)), 1),
        "used": None,
        "limit": None,
        "unit": "%",
        "reset_at": reset_at,
        "detail": None,
    }


def parse_quota_usage_payload(
    data: dict[str, Any] | None, *, now: float | None = None
) -> dict[str, Any] | None:
    """Normalize a ``GET /backend-api/codex/usage`` payload into quota windows."""

    if not isinstance(data, dict):
        return None
    ts = float(now if now is not None else time.time())
    plan_label = str(data.get("plan_type") or "").strip() or None
    windows: list[dict[str, Any]] = []
    rate_limit = data.get("rate_limit")
    if isinstance(rate_limit, dict):
        for slot in ("primary_window", "secondary_window"):
            win = rate_limit.get(slot)
            if not isinstance(win, dict):
                continue
            used = _opt_float(win.get("used_percent"))
            if used is None:
                continue
            win_seconds = _opt_float(win.get("limit_window_seconds"))
            reset_at = _parse_reset_ts(win.get("reset_at"), now=ts)
            if reset_at is None:
                reset_after = _opt_float(win.get("reset_after_seconds"))
                if reset_after is not None:
                    reset_at = ts + max(0.0, reset_after)
            windows.append(
                _quota_window(
                    label=_format_window_label(win_seconds),
                    used_percent=used,
                    reset_at=reset_at,
                )
            )
    notes: list[str] = []
    credits = data.get("credits")
    if isinstance(credits, dict):
        balance = str(credits.get("balance") or "").strip()
        if credits.get("unlimited"):
            notes.append("Credits: unlimited")
        elif credits.get("has_credits") or balance:
            notes.append(f"Credits: {balance or '0'}")
        if credits.get("overage_limit_reached"):
            notes.append("Overage limit reached")
    if isinstance(rate_limit, dict) and rate_limit.get("limit_reached"):
        reached_type = str(data.get("rate_limit_reached_type") or "").strip()
        notes.append(f"Rate limit reached: {reached_type}" if reached_type else "Rate limit reached")
    spend = data.get("spend_control")
    if isinstance(spend, dict) and spend.get("reached"):
        notes.append("Spend control limit reached")
    note = "; ".join(notes) or None
    if not windows and note is None:
        return None
    return {
        "plan_label": plan_label,
        "windows": windows,
        "note": note,
        "fetched_at": ts,
    }


def parse_quota_headers(
    headers: dict[str, str] | None, *, now: float | None = None
) -> dict[str, Any] | None:
    """Parse passively captured ``x-codex-*`` response headers into quota windows."""

    if not isinstance(headers, dict) or not headers:
        return None
    low = {
        str(k).strip().lower(): str(v).strip()
        for k, v in headers.items()
        if str(k).strip()
    }
    ts = float(now if now is not None else time.time())
    windows: list[dict[str, Any]] = []
    for slot in ("primary", "secondary"):
        used = _opt_float(low.get(f"x-codex-{slot}-used-percent"))
        if used is None:
            continue
        win_minutes = _opt_float(low.get(f"x-codex-{slot}-window-minutes"))
        reset_at = _parse_reset_ts(low.get(f"x-codex-{slot}-reset-at"), now=ts)
        if reset_at is None:
            reset_after = _opt_float(low.get(f"x-codex-{slot}-reset-after-seconds"))
            if reset_after is not None:
                reset_at = ts + max(0.0, reset_after)
        windows.append(
            _quota_window(
                label=_format_window_label_from_minutes(win_minutes),
                used_percent=used,
                reset_at=reset_at,
            )
        )
    plan_label = (low.get("x-codex-plan-type") or "").strip() or None
    credits = (low.get("x-codex-credits-balance") or "").strip()
    note = f"Credits: {credits}" if credits else None
    if not windows and note is None:
        return None
    return {
        "plan_label": plan_label,
        "windows": windows,
        "note": note,
        "fetched_at": ts,
    }
