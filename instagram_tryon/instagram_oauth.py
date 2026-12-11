"""Instagram Login (Meta "Instagram API with Instagram Login", graph.instagram.com): the signed
connect "state", and the few Graph calls the connect flow and the token renewal need.

Safety: access tokens, the app secret and OAuth codes are never logged, never returned to a
frontend and never put in an error message. InstagramApiError carries only the step, the HTTP
status and Meta's own error text with every secret value removed.
Must not import whatsapp_state or whatsapp_watcher (the retired bot).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import threading
import time
import uuid
from typing import Any, Optional
from urllib.parse import urlencode

import httpx
from cachetools import TTLCache

from config import get_settings

LOG = "[ig_connect]"

AUTHORIZE_URL = "https://www.instagram.com/oauth/authorize"
SHORT_TOKEN_URL = "https://api.instagram.com/oauth/access_token"
GRAPH_HOST = "https://graph.instagram.com"
SCOPES = "instagram_business_basic,instagram_business_manage_comments,instagram_business_manage_messages"
WEBHOOK_FIELDS = "comments,messages"

STATE_TTL_SECONDS = 15 * 60
# Where the login was started: the admin panel (default, as before) or the shop's own app.
ORIGIN_ADMIN = "admin"
ORIGIN_SHOP = "shop"
ORIGINS = (ORIGIN_ADMIN, ORIGIN_SHOP)
_STATE_PURPOSE = b"ig-connect-state:v1:"

_http = httpx.Client(timeout=20)


class InstagramNotConfigured(Exception):
    """INSTAGRAM_APP_ID / INSTAGRAM_APP_SECRET / INSTAGRAM_REDIRECT_URI missing."""


class StateError(Exception):
    """reason: 'invalid' (forged / tampered / malformed), 'expired' or 'used'."""

    def __init__(self, reason: str, shop_id: Optional[str] = None, origin: str = ORIGIN_ADMIN) -> None:
        super().__init__(reason)
        self.reason = reason
        # Set only for an expired state whose signature IS valid (safe to send the owner back there).
        self.shop_id = shop_id
        self.origin = origin


class InstagramApiError(Exception):
    def __init__(self, step: str, status: Optional[int], message: str) -> None:
        self.step = step
        self.status = status
        self.safe_message = message
        super().__init__(f"{step} failed (HTTP {status}): {message}")


def missing_settings() -> list[str]:
    """Names (never values) of the settings the connect flow needs but does not have."""
    settings = get_settings()
    names = ("INSTAGRAM_APP_ID", "INSTAGRAM_APP_SECRET", "INSTAGRAM_REDIRECT_URI")
    return [name for name in names if not str(getattr(settings, name, "") or "").strip()]


def require_configured() -> None:
    missing = missing_settings()
    if missing:
        raise InstagramNotConfigured(
            "Instagram connect is not set up on the backend yet (missing: " + ", ".join(missing) + ")."
        )


def _secret() -> bytes:
    return str(get_settings().INSTAGRAM_APP_SECRET or "").strip().encode("utf-8")


# ---------------------------------------------------------------- scrubbing

_TOKEN_LIKE = re.compile(r"\b(?:IG|EA)[A-Za-z0-9_\-]{20,}")
_KEY_VALUE = re.compile(r"(?i)\b((?:access_token|client_secret|code|token)\s*[=:]\s*)[^\s&\"',;]+")


def scrub(text: Any, *extra_secrets: Optional[str], limit: int = 300) -> str:
    cleaned = str(text or "")
    values = [str(get_settings().INSTAGRAM_APP_SECRET or "")] + [str(v or "") for v in extra_secrets]
    for value in values:
        if len(value) >= 6:
            cleaned = cleaned.replace(value, "[redacted]")
    cleaned = _TOKEN_LIKE.sub("[redacted]", cleaned)
    cleaned = _KEY_VALUE.sub(r"\1[redacted]", cleaned)
    return cleaned[:limit]


# ---------------------------------------------------------------- signed state

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(payload: str) -> str:
    return _b64(hmac.new(_secret(), _STATE_PURPOSE + payload.encode("ascii"), hashlib.sha256).digest())


def make_state(shop_id: str, now: Optional[float] = None, origin: str = ORIGIN_ADMIN) -> str:
    """"<payload>.<signature>": payload = base64url("<shop_id>|<expires unix>|<nonce>") for a
    login started from the admin panel (the format as before), with "|shop" added for one started
    from the shop app. Signature = HMAC-SHA256 with INSTAGRAM_APP_SECRET, so the origin cannot be
    changed. Valid for 15 minutes, accepted once."""
    require_configured()
    if origin not in ORIGINS:
        raise ValueError("unknown origin")
    shop_id = str(uuid.UUID(str(shop_id)))
    expires = int((time.time() if now is None else now) + STATE_TTL_SECONDS)
    text = f"{shop_id}|{expires}|{secrets.token_urlsafe(16)}"
    if origin != ORIGIN_ADMIN:
        text += f"|{origin}"
    payload = _b64(text.encode("ascii"))
    return f"{payload}.{_sign(payload)}"


def verify_state_with_origin(state: Optional[str], now: Optional[float] = None) -> tuple[str, str, str]:
    """(shop_id, nonce, origin) for a genuine, unexpired state. Raises StateError otherwise."""
    if not _secret():
        raise StateError("invalid")
    try:
        payload, signature = str(state or "").strip().split(".")
        if not hmac.compare_digest(_sign(payload), signature):
            raise ValueError("bad signature")
        parts = _unb64(payload).decode("ascii").split("|")
        if len(parts) == 3:
            shop_id, expires, nonce = parts
            origin = ORIGIN_ADMIN
        else:
            shop_id, expires, nonce, origin = parts
        if origin not in ORIGINS:
            raise ValueError("unknown origin")
        shop_id = str(uuid.UUID(shop_id))
        expires_at = int(expires)
        if not nonce:
            raise ValueError("no nonce")
    except Exception:
        raise StateError("invalid") from None
    if (time.time() if now is None else now) > expires_at:
        raise StateError("expired", shop_id=shop_id, origin=origin)
    return shop_id, nonce, origin


def verify_state(state: Optional[str], now: Optional[float] = None) -> tuple[str, str]:
    """(shop_id, nonce) for a genuine, unexpired state. Raises StateError otherwise."""
    shop_id, nonce, _origin = verify_state_with_origin(state, now)
    return shop_id, nonce


# Each state is accepted once (per backend process; the OAuth code itself is also single-use).
_used_nonces: TTLCache = TTLCache(maxsize=10_000, ttl=STATE_TTL_SECONDS + 60)
_nonce_lock = threading.Lock()


def consume_nonce(nonce: str) -> None:
    with _nonce_lock:
        if nonce in _used_nonces:
            raise StateError("used")
        _used_nonces[nonce] = True


def reset_used_states() -> None:
    """For tests."""
    with _nonce_lock:
        _used_nonces.clear()


def authorize_url(shop_id: str, origin: str = ORIGIN_ADMIN) -> str:
    require_configured()
    settings = get_settings()
    query = {
        "client_id": settings.INSTAGRAM_APP_ID.strip(),
        "redirect_uri": settings.INSTAGRAM_REDIRECT_URI.strip(),
        "response_type": "code",
        "scope": SCOPES,
        "state": make_state(shop_id, origin=origin),
    }
    return f"{AUTHORIZE_URL}?{urlencode(query)}"


# ---------------------------------------------------------------- Graph calls

def _graph_versioned(path: str) -> str:
    version = str(get_settings().INSTAGRAM_GRAPH_VERSION or "v25.0").strip()
    return f"{GRAPH_HOST}/{version}/{path.lstrip('/')}"


def _first(body: Any) -> dict:
    """Meta documents some answers flat and some wrapped in {"data": [ {...} ]}: accept both."""
    if isinstance(body, dict) and isinstance(body.get("data"), list):
        body = body["data"][0] if body["data"] else {}
    return body if isinstance(body, dict) else {}


def _call(step: str, method: str, url: str, *, secrets_in_call: tuple, http=None, **kwargs) -> dict:
    client = http or _http
    try:
        response = client.request(method, url, **kwargs)
    except Exception as exc:  # httpx errors can carry the URL (with a token): never pass them on
        raise InstagramApiError(step, None, f"network error ({type(exc).__name__})") from None
    try:
        body = response.json()
    except Exception:
        body = {}
    if response.status_code >= 400 or (isinstance(body, dict) and body.get("error")):
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict):
            message = err.get("message") or err.get("type") or "error"
        else:
            message = (body.get("error_message") if isinstance(body, dict) else None) or str(err or "error")
        raise InstagramApiError(step, response.status_code, scrub(message, *secrets_in_call))
    return body if isinstance(body, dict) else {}


def clean_code(code: Optional[str]) -> str:
    """Instagram appends "#_" to the redirect; it is not part of the code."""
    code = str(code or "").strip()
    return code[:-2] if code.endswith("#_") else code


def exchange_code(code: str, *, http=None) -> dict:
    """OAuth code -> short-lived token (1 hour). Returns {"access_token", "user_id"}."""
    settings = get_settings()
    body = _call(
        "code exchange",
        "POST",
        SHORT_TOKEN_URL,
        data={
            "client_id": settings.INSTAGRAM_APP_ID.strip(),
            "client_secret": settings.INSTAGRAM_APP_SECRET.strip(),
            "grant_type": "authorization_code",
            "redirect_uri": settings.INSTAGRAM_REDIRECT_URI.strip(),
            "code": code,
        },
        secrets_in_call=(code,),
        http=http,
    )
    info = _first(body)
    if not info.get("access_token"):
        raise InstagramApiError("code exchange", 200, "no access token in the answer")
    return {"access_token": str(info["access_token"]), "user_id": str(info.get("user_id") or "")}


def exchange_long_lived(short_token: str, *, http=None) -> dict:
    """Short-lived -> long-lived token (60 days). Returns {"access_token", "expires_in"}."""
    body = _call(
        "long-lived exchange",
        "GET",
        f"{GRAPH_HOST}/access_token",
        params={
            "grant_type": "ig_exchange_token",
            "client_secret": get_settings().INSTAGRAM_APP_SECRET.strip(),
            "access_token": short_token,
        },
        secrets_in_call=(short_token,),
        http=http,
    )
    if not body.get("access_token"):
        raise InstagramApiError("long-lived exchange", 200, "no access token in the answer")
    return {"access_token": str(body["access_token"]), "expires_in": _int_or_none(body.get("expires_in"))}


def refresh_token(token: str, *, http=None) -> dict:
    """Long-lived token (>= 24 h old, unexpired) -> a new 60-day token. {"access_token", "expires_in"}."""
    body = _call(
        "token refresh",
        "GET",
        f"{GRAPH_HOST}/refresh_access_token",
        params={"grant_type": "ig_refresh_token", "access_token": token},
        secrets_in_call=(token,),
        http=http,
    )
    if not body.get("access_token"):
        raise InstagramApiError("token refresh", 200, "no access token in the answer")
    return {"access_token": str(body["access_token"]), "expires_in": _int_or_none(body.get("expires_in"))}


def read_profile(token: str, *, http=None) -> dict:
    """{"user_id", "username"}: user_id is the professional account id webhooks use as entry.id."""
    body = _call(
        "profile read",
        "GET",
        _graph_versioned("me"),
        params={"fields": "user_id,username", "access_token": token},
        secrets_in_call=(token,),
        http=http,
    )
    info = _first(body)
    user_id = str(info.get("user_id") or "").strip()
    if not user_id:
        raise InstagramApiError("profile read", 200, "no user_id in the answer")
    return {"user_id": user_id, "username": str(info.get("username") or "").strip() or None}


def subscribe_webhooks(token: str, *, http=None) -> None:
    body = _call(
        "webhook subscribe",
        "POST",
        _graph_versioned("me/subscribed_apps"),
        params={"subscribed_fields": WEBHOOK_FIELDS, "access_token": token},
        secrets_in_call=(token,),
        http=http,
    )
    if body.get("success") is False:
        raise InstagramApiError("webhook subscribe", 200, "Meta answered success=false")


def send_private_reply(ig_user_id: str, token: str, comment_id: str, message: dict, *, http=None) -> dict:
    """Private reply (one DM) to the author of a comment: recipient {"comment_id": ...}."""
    return _call(
        "private reply",
        "POST",
        _graph_versioned(f"{ig_user_id}/messages"),
        headers={"Authorization": f"Bearer {token}"},
        json={"recipient": {"comment_id": comment_id}, "message": message},
        secrets_in_call=(token,),
        http=http,
    )


def reply_to_comment(comment_id: str, token: str, text: str, *, http=None) -> dict:
    """Public reply under a comment."""
    return _call(
        "comment reply",
        "POST",
        _graph_versioned(f"{comment_id}/replies"),
        params={"message": text, "access_token": token},
        secrets_in_call=(token,),
        http=http,
    )


MEDIA_FIELDS = (
    "id,media_type,media_url,thumbnail_url,permalink,caption,media_product_type,timestamp,"
    "children{media_type,media_url,thumbnail_url}"
)
RECENT_MEDIA_LIMIT = 30


def read_media(media_id: str, token: str, *, http=None) -> dict:
    """One post of the shop's own account: type, picture / video links, permalink, caption and,
    for a carousel, its children. The token goes in a header, never in the URL."""
    media_id = str(media_id or "").strip()
    if not media_id.isdigit():
        raise InstagramApiError("media read", None, "invalid media id")
    return _call(
        "media read",
        "GET",
        _graph_versioned(media_id),
        headers={"Authorization": f"Bearer {token}"},
        params={"fields": MEDIA_FIELDS},
        secrets_in_call=(token,),
        http=http,
    )


def list_recent_media(token: str, *, limit: int = RECENT_MEDIA_LIMIT, http=None) -> list[dict]:
    """The account's newest posts (one page, at most `limit`), newest first, each with the same
    fields as read_media. The token goes in a header, never in the URL."""
    body = _call(
        "media list",
        "GET",
        _graph_versioned("me/media"),
        headers={"Authorization": f"Bearer {token}"},
        params={"fields": MEDIA_FIELDS, "limit": max(1, min(int(limit), 100))},
        secrets_in_call=(token,),
        http=http,
    )
    items = body.get("data")
    return [item for item in items if isinstance(item, dict) and item.get("id")] if isinstance(items, list) else []


def _int_or_none(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
