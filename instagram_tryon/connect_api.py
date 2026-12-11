"""Connect a shop's Instagram account (admin panel -> Instagram login -> callback here).

- POST /admin/shops/{shop_id}/instagram/connect-url  (admin only)  -> {"authorize_url"}
- GET  /admin/shops/{shop_id}/instagram              (admin only)  -> connection status, never the token
- POST /admin/shops/{shop_id}/instagram/disconnect   (admin only)  -> sets disconnected_at, nothing else
- GET  /instagram/connect/callback?code=&state=      (public)      -> saves the token, subscribes
  the account to webhooks (comments, messages), then sends the browser back to where the login
  was started (signed into the state): the admin panel, or the shop app
  (TRYON_PUBLIC_BASE_URL + "/instagram?connected=1" / "?connect_error=<reason>").
  The shop app's own endpoints are in shop_api.py.

Touches only public.instagram_accounts (plus a read of public.shops to check the shop exists),
and only the row of the shop named in the signed state. Tokens never leave the backend.
Must not import whatsapp_state or whatsapp_watcher (the retired bot).
"""
from __future__ import annotations

import html
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from admin_deps import verify_admin_secret
from config import get_settings
from instagram_tryon import instagram_oauth as ig
from supabase_client import get_supabase_admin_client

LOG = ig.LOG
TABLE = "instagram_accounts"
DEFAULT_TOKEN_DAYS = 60  # Meta: long-lived tokens last 60 days (used if expires_in is missing)

# Columns ever sent to a frontend. access_token is never in this list.
_STATUS_COLUMNS = "shop_id, ig_user_id, ig_username, token_expires_at, connected_at, disconnected_at"

admin_router = APIRouter(
    prefix="/admin/shops/{shop_id}/instagram",
    tags=["Admin", "Instagram"],
    dependencies=[Depends(verify_admin_secret)],
)
public_router = APIRouter(prefix="/instagram", tags=["Instagram"])

# Short reasons in ?instagram=error&reason=... (never any token, code or Meta text).
REASON_TEXT = {
    "denied": "Instagram login was cancelled.",
    "not_configured": "Instagram connect is not set up on the backend yet.",
    "invalid_state": "This connect link is not valid. Start again.",
    "expired_state": "This connect link expired (15 minutes). Start again.",
    "state_used": "This connect link was already used. Start again.",
    "missing_code": "Instagram did not send a login code. Try again.",
    "shop_not_found": "The shop no longer exists.",
    "token_exchange_failed": "Instagram did not accept the login. Try again.",
    "profile_failed": "Could not read the Instagram account. Try again.",
    "linked_to_other_shop": "This Instagram account is already linked to another shop.",
    "save_failed": "Could not save the connection. Try again.",
    "webhook_subscribe_failed": "Connected, but Instagram notifications could not be switched on. Connect again to retry.",
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _rows(result: Any) -> list[dict]:
    data = getattr(result, "data", None)
    return data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])


def _clean_shop_id(shop_id: str) -> str:
    try:
        return str(uuid.UUID(str(shop_id)))
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid shop id") from None


def _shop_exists(client: Any, shop_id: str) -> bool:
    return bool(_rows(client.table("shops").select("id").eq("id", shop_id).limit(1).execute()))


def _status_payload(row: Optional[dict], now: Optional[datetime] = None) -> dict:
    now = now or _utc_now()
    connected = bool(row) and not row.get("disconnected_at")
    expires = row.get("token_expires_at") if row else None
    expired = False
    if connected and expires:
        try:
            expired = datetime.fromisoformat(str(expires).replace("Z", "+00:00")) <= now
        except ValueError:
            expired = False
    return {
        "connected": connected,
        "ig_username": (row or {}).get("ig_username") if connected else None,
        "ig_user_id": (row or {}).get("ig_user_id") if connected else None,
        "connected_at": (row or {}).get("connected_at") if connected else None,
        "token_expires_at": expires if connected else None,
        "token_expired": expired,
        "disconnected_at": (row or {}).get("disconnected_at"),
        "configured": not ig.missing_settings(),
    }


# ---------------------------------------------------------------- admin endpoints

def status_for(client: Any, shop_id: str) -> dict:
    """Connection status of this shop only (never the token)."""
    rows = _rows(client.table(TABLE).select(_STATUS_COLUMNS).eq("shop_id", shop_id).limit(1).execute())
    return _status_payload(rows[0] if rows else None)


def disconnect(client: Any, shop_id: str) -> dict:
    """Sets disconnected_at on this shop's row only; nothing else changes."""
    (
        client.table(TABLE)
        .update({"disconnected_at": _utc_now().isoformat()})
        .eq("shop_id", shop_id)
        .is_("disconnected_at", "null")
        .execute()
    )
    print(f"{LOG} disconnected shop={shop_id}", flush=True)
    return status_for(client, shop_id)


@admin_router.get("")
def instagram_status(shop_id: str):
    return status_for(get_supabase_admin_client(), _clean_shop_id(shop_id))


@admin_router.post("/connect-url")
def instagram_connect_url(shop_id: str):
    shop_id = _clean_shop_id(shop_id)
    try:
        ig.require_configured()
    except ig.InstagramNotConfigured as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from None
    if not _shop_exists(get_supabase_admin_client(), shop_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Shop not found")
    return {"authorize_url": ig.authorize_url(shop_id), "expires_in_seconds": ig.STATE_TTL_SECONDS}


@admin_router.post("/disconnect")
def instagram_disconnect(shop_id: str):
    return disconnect(get_supabase_admin_client(), _clean_shop_id(shop_id))


# ---------------------------------------------------------------- callback

class _ConnectFailed(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _finish(reason: Optional[str], shop_id: Optional[str], origin: str = ig.ORIGIN_ADMIN) -> Response:
    """Back to where the login was started: the shop app's Instagram tab, or the admin panel (the
    shop's settings page when the shop is known). A plain page when that address is not set."""
    if origin == ig.ORIGIN_SHOP:
        shop_base = str(get_settings().TRYON_PUBLIC_BASE_URL or "").strip().rstrip("/")
        if shop_base:
            query = {"connected": "1"} if reason is None else {"connect_error": reason}
            return RedirectResponse(f"{shop_base}/instagram?{urlencode(query)}", status_code=status.HTTP_302_FOUND)
    base = str(get_settings().ADMIN_PANEL_URL or "").strip().rstrip("/") if origin == ig.ORIGIN_ADMIN else ""
    query = {"instagram": "connected"} if reason is None else {"instagram": "error", "reason": reason}
    if base:
        path = f"/shops/{shop_id}/settings" if shop_id else "/"
        return RedirectResponse(f"{base}{path}?{urlencode(query)}", status_code=status.HTTP_302_FOUND)

    if reason is None:
        title, text = "Instagram connected", "Instagram is connected. You can close this tab and go back to the admin panel."
    else:
        title = "Instagram not connected"
        text = REASON_TEXT.get(reason, "Something went wrong. Try again.")
    page = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>{t}</title>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'></head>"
        "<body style='font-family:system-ui,sans-serif;max-width:32rem;margin:4rem auto;padding:0 1rem'>"
        "<h1 style='font-size:1.4rem'>{t}</h1><p>{x}</p>{r}</body></html>"
    ).format(
        t=html.escape(title),
        x=html.escape(text),
        r="" if reason is None else f"<p style='color:#666'>Reason: {html.escape(reason)}</p>",
    )
    return HTMLResponse(page, status_code=200 if reason is None else 400)


def _save_account(client: Any, shop_id: str, profile: dict, token: str, expires_at: datetime, now: datetime) -> None:
    """Insert or update this shop's one row. Never writes a row of another shop."""
    ig_user_id = profile["user_id"]
    owner = _rows(client.table(TABLE).select("shop_id").eq("ig_user_id", ig_user_id).limit(1).execute())
    if owner and str(owner[0].get("shop_id")) != shop_id:
        raise _ConnectFailed("linked_to_other_shop")

    values = {
        "ig_user_id": ig_user_id,
        "ig_username": profile.get("username"),
        "access_token": token,
        "token_expires_at": expires_at.isoformat(),
        "connected_at": now.isoformat(),
        "disconnected_at": None,
    }
    mine = _rows(client.table(TABLE).select("id").eq("shop_id", shop_id).limit(1).execute())
    try:
        if mine:
            client.table(TABLE).update(values).eq("shop_id", shop_id).execute()
        else:
            client.table(TABLE).insert({"shop_id": shop_id, **values}).execute()
    except Exception as exc:
        text = str(exc)
        if "ig_user_id" in text and ("23505" in text or "duplicate" in text.lower()):
            raise _ConnectFailed("linked_to_other_shop") from None  # lost a race with another shop
        print(f"{LOG} save failed shop={shop_id}: {type(exc).__name__}: {ig.scrub(text, token)}", flush=True)
        raise _ConnectFailed("save_failed") from None


def handle_callback(
    *,
    code: Optional[str],
    state: Optional[str],
    error: Optional[str] = None,
    client: Any = None,
    http: Any = None,
    now: Optional[datetime] = None,
) -> Response:
    try:
        ig.require_configured()
    except ig.InstagramNotConfigured:
        print(f"{LOG} callback refused: not configured (missing {', '.join(ig.missing_settings())})", flush=True)
        return _finish("not_configured", None)

    try:
        shop_id, nonce, origin = ig.verify_state_with_origin(state)
    except ig.StateError as exc:
        print(f"{LOG} callback refused: {exc.reason} state", flush=True)
        return _finish(f"{exc.reason}_state", exc.shop_id, exc.origin)

    if error:
        print(f"{LOG} callback: owner cancelled the Instagram login shop={shop_id}", flush=True)
        return _finish("denied", shop_id, origin)

    code = ig.clean_code(code)
    if not code:
        return _finish("missing_code", shop_id, origin)

    try:
        ig.consume_nonce(nonce)
    except ig.StateError:
        print(f"{LOG} callback refused: state already used shop={shop_id}", flush=True)
        return _finish("state_used", shop_id, origin)

    client = client or get_supabase_admin_client()
    now = now or _utc_now()
    try:
        if not _shop_exists(client, shop_id):
            raise _ConnectFailed("shop_not_found")
        try:
            short = ig.exchange_code(code, http=http)
            long_lived = ig.exchange_long_lived(short["access_token"], http=http)
        except ig.InstagramApiError as exc:
            print(f"{LOG} connect shop={shop_id}: {exc}", flush=True)
            raise _ConnectFailed("token_exchange_failed") from None
        token = long_lived["access_token"]
        expires_at = now + timedelta(seconds=long_lived["expires_in"] or DEFAULT_TOKEN_DAYS * 86400)

        try:
            profile = ig.read_profile(token, http=http)
        except ig.InstagramApiError as exc:
            print(f"{LOG} connect shop={shop_id}: {exc}", flush=True)
            raise _ConnectFailed("profile_failed") from None

        _save_account(client, shop_id, profile, token, expires_at, now)
        print(
            f"{LOG} connected shop={shop_id} ig_user_id={profile['user_id']} "
            f"username=@{profile.get('username') or '?'} token_expires_at={expires_at.isoformat()}",
            flush=True,
        )

        try:
            ig.subscribe_webhooks(token, http=http)
        except ig.InstagramApiError as exc:
            print(f"{LOG} connect shop={shop_id}: {exc}", flush=True)
            raise _ConnectFailed("webhook_subscribe_failed") from None
        print(f"{LOG} webhooks subscribed ({ig.WEBHOOK_FIELDS}) shop={shop_id} from={origin}", flush=True)
    except _ConnectFailed as exc:
        if exc.reason == "linked_to_other_shop":
            print(f"{LOG} connect refused shop={shop_id}: Instagram account already linked to another shop", flush=True)
        return _finish(exc.reason, shop_id, origin)
    except Exception as exc:  # never a 500 page with details: a short reason only
        print(f"{LOG} connect shop={shop_id} failed: {type(exc).__name__}: {ig.scrub(exc)}", flush=True)
        return _finish("save_failed", shop_id, origin)

    return _finish(None, shop_id, origin)


CALLBACK_PATH = "/instagram/connect/callback"
# Paths whose query string carries a secret: the callback's ?code=&state=, and the webhook
# verification's ?hub.verify_token=.
_HIDDEN_QUERY_PATHS = (CALLBACK_PATH, "/webhook/instagram")


class _HideCallbackQuery(logging.Filter):
    """uvicorn's access log prints the full request line: drop those paths' query strings from it."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            args = record.args
            if isinstance(args, tuple) and len(args) >= 3:
                path = str(args[2])
                for hidden in _HIDDEN_QUERY_PATHS:
                    if path.startswith(hidden + "?"):
                        record.args = args[:2] + (hidden + "?[hidden]",) + args[3:]
                        break
        except Exception:
            pass
        return True


def install_access_log_redaction() -> None:
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _HideCallbackQuery) for f in access_logger.filters):
        access_logger.addFilter(_HideCallbackQuery())


@public_router.get("/connect/callback", include_in_schema=False)
def instagram_connect_callback(
    code: Optional[str] = Query(default=None),
    state: Optional[str] = Query(default=None),
    error: Optional[str] = Query(default=None),
):
    return handle_callback(code=code, state=state, error=error)
