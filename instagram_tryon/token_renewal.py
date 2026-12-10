"""Keep connected shops' Instagram tokens alive (worker only, at most once every 6 hours).

A long-lived Instagram token lasts 60 days and can be refreshed once it is 24+ hours old and
not expired. Every connected row (disconnected_at is null) whose token expires within 10 days
and is at least 24 hours old is refreshed; the new token and expiry are saved on that row only.

Runs on its own background thread with its own database client, so it never delays claiming
or processing looks. A failure is logged (never the token) and retried on the next run.
Must not import whatsapp_state or whatsapp_watcher (the retired bot).
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from instagram_tryon import instagram_oauth as ig

LOG = "[ig_token_renewal]"
TABLE = "instagram_accounts"

RUN_EVERY_SECONDS = 6 * 60 * 60
RENEW_WITHIN = timedelta(days=10)
MIN_TOKEN_AGE = timedelta(hours=24)
DEFAULT_TOKEN_DAYS = 60
MAX_PER_RUN = 200

_running = threading.Lock()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_time(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _token_issued_at(row: dict) -> Optional[datetime]:
    """The token was saved at the later of connected_at (connect) and updated_at (last refresh)."""
    times = [t for t in (_as_time(row.get("connected_at")), _as_time(row.get("updated_at"))) if t]
    return max(times) if times else None


def is_due(row: dict, now: datetime) -> bool:
    if row.get("disconnected_at") or not row.get("access_token"):
        return False
    expires = _as_time(row.get("token_expires_at"))
    issued = _token_issued_at(row)
    if expires is None or issued is None:
        return False
    if expires <= now:
        return False  # already expired: Meta cannot refresh it, the shop must connect again
    return expires - now <= RENEW_WITHIN and now - issued >= MIN_TOKEN_AGE


def select_due(rows: list[dict], now: datetime) -> list[dict]:
    return [row for row in rows if is_due(row, now)]


def renew_due_tokens(client: Any, *, http: Any = None, now: Optional[datetime] = None) -> int:
    """Refresh every due token. Returns how many were renewed. Never raises."""
    now = now or _utc_now()
    try:
        rows = (
            client.table(TABLE)
            .select("id, shop_id, ig_user_id, access_token, token_expires_at, connected_at, updated_at, disconnected_at")
            .is_("disconnected_at", "null")
            .lt("token_expires_at", (now + RENEW_WITHIN).isoformat())
            .order("token_expires_at")
            .limit(MAX_PER_RUN)
            .execute()
        ).data or []
    except Exception as exc:
        print(f"{LOG} read failed: {type(exc).__name__}: {ig.scrub(exc)}", flush=True)
        return 0

    expired = [row for row in rows if not row.get("disconnected_at") and (_as_time(row.get("token_expires_at")) or now) <= now]
    for row in expired:
        print(f"{LOG} shop={row.get('shop_id')}: token already expired, the shop must connect Instagram again", flush=True)

    renewed = 0
    for row in select_due(rows, now):
        shop_id, old_token = str(row.get("shop_id")), str(row.get("access_token"))
        try:
            fresh = ig.refresh_token(old_token, http=http)
            expires_at = now + timedelta(seconds=fresh["expires_in"] or DEFAULT_TOKEN_DAYS * 86400)
            saved = (
                client.table(TABLE)
                .update({"access_token": fresh["access_token"], "token_expires_at": expires_at.isoformat()})
                .eq("id", row.get("id"))
                .eq("shop_id", shop_id)
                .eq("access_token", old_token)  # a reconnect in the meantime wins: never overwrite it
                .is_("disconnected_at", "null")
                .execute()
            ).data or []
            if not saved:
                print(f"{LOG} shop={shop_id}: row changed meanwhile (reconnected or disconnected), not saved", flush=True)
                continue
            renewed += 1
            print(f"{LOG} shop={shop_id}: renewed, token_expires_at={expires_at.isoformat()}", flush=True)
        except ig.InstagramApiError as exc:
            print(f"{LOG} shop={shop_id}: renewal failed, retry next run: {exc}", flush=True)
        except Exception as exc:
            print(
                f"{LOG} shop={shop_id}: renewal failed, retry next run: {type(exc).__name__}: "
                f"{ig.scrub(exc, old_token)}",
                flush=True,
            )
    return renewed


def maybe_start(state: dict, client_factory: Callable[[], Any], now_monotonic: float) -> bool:
    """Called from the worker's housekeeping. Starts one background run if 6 hours have passed
    since the last start and no run is still going. Returns True if a run was started."""
    if now_monotonic - state.get("last_ig_token_renewal", float("-inf")) < RUN_EVERY_SECONDS:
        return False
    if not _running.acquire(blocking=False):
        return False
    state["last_ig_token_renewal"] = now_monotonic

    def _run() -> None:
        try:
            renewed = renew_due_tokens(client_factory())
            if renewed:
                print(f"{LOG} renewed {renewed} token(s)", flush=True)
        except Exception as exc:  # renew_due_tokens never raises; belt and braces
            print(f"{LOG} run failed: {type(exc).__name__}: {ig.scrub(exc)}", flush=True)
        finally:
            _running.release()

    try:
        threading.Thread(target=_run, name="ig-token-renewal", daemon=True).start()
    except Exception as exc:
        _running.release()
        print(f"{LOG} could not start: {type(exc).__name__}", flush=True)
        return False
    return True
