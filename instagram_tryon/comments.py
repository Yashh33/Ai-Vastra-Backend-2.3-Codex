"""Instagram comment -> private DM with a "Try it on" button (POST /webhook/instagram, background).

For each comment, in order, stopping at the first "no":
 1. connected account (instagram_accounts.ig_user_id = entry id, disconnected_at null)
 2. shop has ig_enabled and is not suspended
 3. not written by the shop's own account
 4. a shop keyword appears as a whole word
 5. no session and no held row yet for this comment id (Meta can send the same event twice)
 6. instagram_posts row for the media (created as 'pending' if new, never overwritten); none
    (no media, or the media is another shop's) -> ignored
 7. the post is not live (no piece photo yet) -> the comment is HELD (ig_held_comments: comment
    id, post, commenter id, time). No DM, no session, nothing charged.
 8. daily limit (sessions created today, India time) -> 'limit_reached' row, no DM
 9. ig_tryon_sessions row with a fresh 8-character code, status 'dm_sent'
10. private reply: button template, else plain text once; both fail -> status 'failed'
11. public "Check your DM" reply (unless IG_PUBLIC_COMMENT_REPLY=false); failure only logged

A post is live when it has a piece photo (source_frame_path) and status 'ready'. When the shop
sets a post live, release_held_comments() runs steps 8-11 for each held comment on it that is
less than 7 days old (Instagram allows a private reply only within 7 days of the comment); older
ones are marked 'expired'. Each held comment is released at most once (conditional update).

Every comment is handled on its own: one failing never stops the others, nothing raises.
Logs carry shop / comment ids only: never tokens, never the comment text.
Must not import whatsapp_state or whatsapp_watcher (the retired bot).
"""
from __future__ import annotations

import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from config import get_settings
from instagram_tryon import instagram_oauth as ig
from instagram_tryon import sessions
from supabase_client import get_supabase_admin_client

LOG = "[ig_webhook]"
IST = timezone(timedelta(hours=5, minutes=30))  # Asia/Kolkata (no daylight saving)

DM_TEXT = "Hi 👋 Want to see how this piece looks on you? Tap below 👇"
BUTTON_TITLE = "Try it on"
PUBLIC_REPLY_TEXT = "Check your DM 📩"
CODE_ATTEMPTS = 5
ERROR_MAX = 300
HELD_TABLE = "ig_held_comments"
HOLD_MAX_AGE = timedelta(days=7)  # Instagram: private replies only within 7 days of the comment


# ---------------------------------------------------------------- small helpers

def _rows(result: Any) -> list[dict]:
    data = getattr(result, "data", None)
    return data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _is_unique_violation(exc: BaseException, column: str) -> bool:
    text = str(exc)
    return column in text and ("23505" in text or "duplicate" in text.lower())


def _truthy_setting(value: Any) -> bool:
    return str(value or "").strip().lower() != "false"


def missing_settings() -> list[str]:
    """Settings without which no DM is sent (names only)."""
    settings = get_settings()
    names = ("INSTAGRAM_VERIFY_TOKEN", "TRYON_PUBLIC_BASE_URL")
    return [name for name in names if not str(getattr(settings, name, "") or "").strip()]


def tryon_link(code: str) -> str:
    return f"{str(get_settings().TRYON_PUBLIC_BASE_URL).strip().rstrip('/')}/t/{code}"


# ---------------------------------------------------------------- keywords

def _wordish(ch: str) -> bool:
    # Letters, digits, "_" and combining marks (Devanagari vowel signs etc.) are part of a word.
    return ch.isalnum() or ch == "_" or unicodedata.category(ch).startswith("M")


def keyword_match(text: Any, keywords: Optional[Iterable[Any]]) -> Optional[str]:
    """The first keyword that appears in text as a whole word (case ignored), or None.
    "price?" and "Price pls" match "price"; "priceless" does not."""
    haystack = unicodedata.normalize("NFC", str(text or "")).casefold()
    if not haystack:
        return None
    for raw in keywords or []:
        keyword = unicodedata.normalize("NFC", str(raw or "")).strip().casefold()
        if not keyword:
            continue
        start = haystack.find(keyword)
        while start != -1:
            end = start + len(keyword)
            before_ok = start == 0 or not _wordish(haystack[start - 1])
            after_ok = end == len(haystack) or not _wordish(haystack[end])
            if before_ok and after_ok:
                return str(raw).strip()
            start = haystack.find(keyword, start + 1)
    return None


# ---------------------------------------------------------------- webhook body

def comment_events(body: Any) -> tuple[list[tuple[str, dict]], list[str]]:
    """([(entry id, comment value), ...], [other event types]) from an "instagram" webhook body."""
    comments: list[tuple[str, dict]] = []
    others: list[str] = []
    if not isinstance(body, dict):
        return comments, ["unreadable"]
    if body.get("object") != "instagram":
        return comments, [f"object={str(body.get('object'))[:30]}"]
    for entry in body.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        entry_id = str(entry.get("id") or "")
        for change in entry.get("changes") or []:
            if not isinstance(change, dict):
                continue
            field = str(change.get("field") or "unknown")
            if field == "comments" and isinstance(change.get("value"), dict):
                comments.append((entry_id, change["value"]))
            else:
                others.append(field[:40])
        for item in entry.get("messaging") or []:
            others.append(_messaging_type(item))
    return comments, others


def _messaging_type(item: Any) -> str:
    if not isinstance(item, dict):
        return "messaging"
    message = item.get("message")
    if isinstance(message, dict):
        return "message_echo" if message.get("is_echo") else "messages"
    for key in ("postback", "reaction", "read", "referral", "optin"):
        if key in item:
            return f"messaging_{key}"
    return "messaging"


# ---------------------------------------------------------------- the steps

def _account(client: Any, ig_user_id: str) -> Optional[dict]:
    if not ig_user_id:
        return None
    rows = _rows(
        client.table("instagram_accounts")
        .select("shop_id, ig_user_id, ig_username, access_token, disconnected_at")
        .eq("ig_user_id", ig_user_id)
        .is_("disconnected_at", "null")
        .limit(1)
        .execute()
    )
    return rows[0] if rows else None


def _account_for_shop(client: Any, shop_id: str) -> Optional[dict]:
    rows = _rows(
        client.table("instagram_accounts")
        .select("shop_id, ig_user_id, ig_username, access_token, disconnected_at")
        .eq("shop_id", shop_id)
        .is_("disconnected_at", "null")
        .limit(1)
        .execute()
    )
    return rows[0] if rows else None


def post_is_live(post: Optional[dict]) -> bool:
    """Live = the shop's piece photo is set (source_frame_path) and the post is 'ready'."""
    return bool(post) and str(post.get("status") or "") == "ready" and bool(str(post.get("source_frame_path") or "").strip())


def _shop(client: Any, shop_id: str) -> Optional[dict]:
    # "*": a database without shops.is_suspended still works (the column is optional there).
    rows = _rows(client.table("shops").select("*").eq("id", shop_id).limit(1).execute())
    return rows[0] if rows else None


def _session_exists(client: Any, comment_id: str) -> bool:
    return bool(_rows(client.table(sessions.TABLE).select("id").eq("ig_comment_id", comment_id).limit(1).execute()))


def _held_exists(client: Any, comment_id: str) -> bool:
    return bool(_rows(client.table(HELD_TABLE).select("id").eq("ig_comment_id", comment_id).limit(1).execute()))


def _hold(client: Any, shop_id: str, post_id: str, comment_id: str, commenter_id: Optional[str], now: datetime) -> bool:
    """Keep only what is needed to reply later. False if this comment is already held."""
    try:
        client.table(HELD_TABLE).insert({
            "shop_id": shop_id,
            "post_id": post_id,
            "ig_comment_id": comment_id,
            "ig_commenter_id": commenter_id,
            "commented_at": now.isoformat(),
            "status": "held",
        }).execute()
        return True
    except Exception as exc:
        if _is_unique_violation(exc, "ig_comment_id"):
            return False
        raise


def _today_count(client: Any, shop_id: str, now: datetime) -> int:
    start_ist = now.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    result = (
        client.table(sessions.TABLE)
        .select("id", count="exact")
        .eq("shop_id", shop_id)
        .gte("created_at", start_ist.astimezone(timezone.utc).isoformat())
        .execute()
    )
    count = getattr(result, "count", None)
    return int(count) if count is not None else len(_rows(result))


def _daily_limit(shop: dict) -> int:
    try:
        return max(0, int(shop.get("ig_daily_tryon_limit")))
    except (TypeError, ValueError):
        return 30  # the column default


_POST_COLUMNS = "id, shop_id, status, source_frame_path"


def _post(client: Any, shop_id: str, media: dict) -> Optional[dict]:
    """This shop's instagram_posts row for the media, created as 'pending' if new. Never overwritten."""
    media_id = str(media.get("id") or "").strip()
    if not media_id:
        return None

    def find() -> Optional[dict]:
        rows = _rows(
            client.table("instagram_posts").select(_POST_COLUMNS).eq("ig_media_id", media_id).limit(1).execute()
        )
        return rows[0] if rows else None

    row = find()
    if row is None:
        try:
            inserted = _rows(
                client.table("instagram_posts")
                .insert({
                    "shop_id": shop_id,
                    "ig_media_id": media_id,
                    "media_type": (str(media.get("media_product_type") or "").strip() or None),
                    "status": "pending",
                })
                .execute()
            )
            row = inserted[0] if inserted else find()
        except Exception as exc:
            if not _is_unique_violation(exc, "ig_media_id"):
                raise
            row = find()  # created meanwhile by a duplicate delivery
    if row is None:
        return None
    if str(row.get("shop_id")) != shop_id:
        print(f"{LOG} shop={shop_id} media belongs to another shop's post row: ignored", flush=True)
        return None
    return row


def _insert_session(client: Any, values: dict) -> Optional[dict]:
    """Insert with a fresh code (new one on a clash). None if this comment already has a session."""
    for _ in range(CODE_ATTEMPTS):
        row = {**values, "code": sessions.new_code()}
        try:
            inserted = _rows(client.table(sessions.TABLE).insert(row).execute())
            return inserted[0] if inserted else row
        except Exception as exc:
            if _is_unique_violation(exc, "ig_comment_id"):
                return None
            if _is_unique_violation(exc, "code"):
                continue
            raise
    raise RuntimeError("could not find a free session code")


def _button_message(link: str) -> dict:
    return {
        "attachment": {
            "type": "template",
            "payload": {
                "template_type": "button",
                "text": DM_TEXT,
                "buttons": [{"type": "web_url", "url": link, "title": BUTTON_TITLE}],
            },
        }
    }


def _send_dm(account: dict, comment_id: str, link: str, http: Any) -> Optional[str]:
    """None when a DM went out, else a short error (never a token)."""
    ig_user_id, token = str(account["ig_user_id"]), str(account.get("access_token") or "")
    try:
        ig.send_private_reply(ig_user_id, token, comment_id, _button_message(link), http=http)
        return None
    except ig.InstagramApiError as exc:
        if exc.status is None:
            # No answer from Meta: it may have been sent, so never send a second DM.
            return ig.scrub(str(exc), token, limit=ERROR_MAX)
        first = exc
    try:
        ig.send_private_reply(ig_user_id, token, comment_id, {"text": f"{DM_TEXT}\n{link}"}, http=http)
        print(f"{LOG} comment={comment_id}: button rejected ({first.status}), plain text sent instead", flush=True)
        return None
    except ig.InstagramApiError as exc:
        return ig.scrub(f"button: {first}; text: {exc}", token, limit=ERROR_MAX)


def handle_comment(entry_id: str, value: dict, *, client: Any = None, http: Any = None,
                   now: Optional[datetime] = None) -> str:
    """Handle one comment. Returns what happened (for logs and tests). Never raises."""
    comment_id = str((value or {}).get("id") or "").strip()
    try:
        return _handle_comment(entry_id, value, comment_id, client or get_supabase_admin_client(), http,
                               now or _utc_now())
    except Exception as exc:
        print(f"{LOG} comment={comment_id or '?'} failed: {type(exc).__name__}: {ig.scrub(exc)}", flush=True)
        return "error"


def _handle_comment(entry_id: str, value: dict, comment_id: str, client: Any, http: Any, now: datetime) -> str:
    if not comment_id:
        return "ignored:no_comment_id"
    sender = value.get("from") if isinstance(value.get("from"), dict) else {}
    media = value.get("media") if isinstance(value.get("media"), dict) else {}

    account = _account(client, str(entry_id or ""))                                   # 1
    if not account:
        return "ignored:no_connected_account"
    shop_id, ig_user_id = str(account["shop_id"]), str(account["ig_user_id"])

    shop = _shop(client, shop_id)                                                       # 2
    if not shop or shop.get("ig_enabled") is not True:
        return "ignored:shop_not_enabled"
    if shop.get("is_suspended"):
        return "ignored:shop_suspended"

    sender_id = str(sender.get("id") or "")                                             # 3
    own_name = str(account.get("ig_username") or "").lower()
    if sender_id == ig_user_id or (own_name and str(sender.get("username") or "").lower() == own_name):
        return "ignored:own_comment"

    if not keyword_match(value.get("text"), shop.get("ig_keywords")):                   # 4
        return "ignored:no_keyword"

    missing = missing_settings()
    if missing:
        print(f"{LOG} WARNING: comment={comment_id} shop={shop_id} matched but no DM sent: "
              f"{', '.join(missing)} not set", flush=True)
        return "skipped:not_configured"

    if _session_exists(client, comment_id) or _held_exists(client, comment_id):          # 5
        return "ignored:duplicate"

    post = _post(client, shop_id, media)                                                # 6
    if not post:
        return "ignored:no_post"
    post_id = str(post["id"])

    if not post_is_live(post):                                                          # 7
        if not _hold(client, shop_id, post_id, comment_id, sender_id or None, now):
            return "ignored:duplicate"
        print(f"{LOG} comment={comment_id} shop={shop_id} post={post_id}: post not live, comment held", flush=True)
        return "held"

    base = {
        "shop_id": shop_id,
        "ig_comment_id": comment_id,
        "ig_commenter_id": sender_id or None,
        "ig_username": (str(sender.get("username") or "").strip() or None),
    }
    return _dm(client, account, shop, base, post_id, http, now)


def _dm(client: Any, account: dict, shop: dict, base: dict, post_id: str, http: Any, now: datetime) -> str:
    """Steps 8-11 for one comment on a live post (a new comment, or a released held one)."""
    shop_id, comment_id = base["shop_id"], base["ig_comment_id"]
    limit = _daily_limit(shop)                                                          # 8
    if _today_count(client, shop_id, now) >= limit:
        row = _insert_session(client, {**base, "post_id": None, "status": "limit_reached"})
        if row is None:
            return "ignored:duplicate"
        print(f"{LOG} comment={comment_id} shop={shop_id}: daily limit {limit} reached, no DM", flush=True)
        return "limit_reached"

    session = _insert_session(client, {**base, "post_id": post_id, "status": "dm_sent"})  # 9
    if session is None:
        return "ignored:duplicate"

    error = _send_dm(account, comment_id, tryon_link(session["code"]), http)              # 10
    if error:
        client.table(sessions.TABLE).update({"status": "failed", "error": error}).eq(
            "ig_comment_id", comment_id
        ).eq("shop_id", shop_id).execute()
        print(f"{LOG} comment={comment_id} shop={shop_id}: DM failed: {error}", flush=True)
        return "failed"
    print(f"{LOG} comment={comment_id} shop={shop_id} post={post_id}: DM sent", flush=True)

    if _truthy_setting(get_settings().IG_PUBLIC_COMMENT_REPLY):                         # 11
        try:
            ig.reply_to_comment(comment_id, str(account.get("access_token") or ""), PUBLIC_REPLY_TEXT, http=http)
        except Exception as exc:
            print(f"{LOG} comment={comment_id}: public reply failed (session unchanged): "
                  f"{ig.scrub(exc, account.get('access_token'))}", flush=True)
    return "dm_sent"


# ---------------------------------------------------------------- held comments


def _parse_time(value: Any) -> Optional[datetime]:
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def held_counts(client: Any, shop_id: str, post_ids: list[str], now: Optional[datetime] = None) -> dict:
    """{post_id: number of held comments still young enough to be answered} for these posts."""
    if not post_ids:
        return {}
    oldest = ((now or _utc_now()) - HOLD_MAX_AGE).isoformat()
    rows = _rows(
        client.table(HELD_TABLE).select("post_id")
        .eq("shop_id", shop_id).eq("status", "held").in_("post_id", post_ids).gt("commented_at", oldest)
        .execute()
    )
    counts: dict[str, int] = {}
    for row in rows:
        key = str(row.get("post_id"))
        counts[key] = counts.get(key, 0) + 1
    return counts


def release_held_comments(shop_id: str, post_id: str, *, client: Any = None, http: Any = None,
                          now: Optional[datetime] = None) -> dict:
    """The post just went live: DM each held comment on it that is < 7 days old (steps 8-11, the
    same rules as a new comment); older ones -> 'expired'. Never raises. Returns counts."""
    counts = {"sent": 0, "failed": 0, "limit_reached": 0, "expired": 0, "skipped": 0, "waiting": 0}
    try:
        _release(str(shop_id), str(post_id), client or get_supabase_admin_client(), http, now or _utc_now(), counts)
    except Exception as exc:
        print(f"{LOG} release shop={shop_id} post={post_id} failed: {type(exc).__name__}: {ig.scrub(exc)}", flush=True)
    return counts


def _release(shop_id: str, post_id: str, client: Any, http: Any, now: datetime, counts: dict) -> None:
    held = _rows(
        client.table(HELD_TABLE).select("id, ig_comment_id, ig_commenter_id, commented_at")
        .eq("shop_id", shop_id).eq("post_id", post_id).eq("status", "held")
        .order("commented_at", desc=False).execute()
    )
    if not held:
        return

    young: list[dict] = []
    for row in held:
        when = _parse_time(row.get("commented_at"))
        if when is None or now - when >= HOLD_MAX_AGE:
            client.table(HELD_TABLE).update({"status": "expired"}).eq("id", row["id"]).eq("status", "held").execute()
            counts["expired"] += 1
        else:
            young.append(row)
    if counts["expired"]:
        print(f"{LOG} shop={shop_id} post={post_id}: {counts['expired']} held comment(s) older than 7 days expired", flush=True)
    if not young:
        return

    # Same gates as a new comment; when one is closed the comments stay held for a later go-live.
    posts = _rows(
        client.table("instagram_posts").select(_POST_COLUMNS).eq("id", post_id).eq("shop_id", shop_id).limit(1).execute()
    )
    account = _account_for_shop(client, shop_id)
    shop = _shop(client, shop_id)
    blocked = (
        "post not live" if not (posts and post_is_live(posts[0]))
        else "Instagram not connected" if not account
        else "shop not enabled" if not shop or shop.get("ig_enabled") is not True
        else "shop suspended" if shop.get("is_suspended")
        else "not configured" if missing_settings()
        else None
    )
    if blocked:
        counts["waiting"] = len(young)
        print(f"{LOG} shop={shop_id} post={post_id}: {len(young)} held comment(s) kept ({blocked})", flush=True)
        return

    for row in young:
        comment_id = str(row.get("ig_comment_id") or "")
        claimed = _rows(
            client.table(HELD_TABLE).update({"status": "released", "released_at": now.isoformat()})
            .eq("id", row["id"]).eq("status", "held").execute()
        )
        if not claimed or not comment_id or _session_exists(client, comment_id):
            counts["skipped"] += 1  # released by a parallel call, or already answered
            continue
        base = {
            "shop_id": shop_id,
            "ig_comment_id": comment_id,
            "ig_commenter_id": row.get("ig_commenter_id") or None,
            "ig_username": None,
        }
        try:
            outcome = _dm(client, account, shop, base, post_id, http, now)
        except Exception as exc:
            print(f"{LOG} held comment={comment_id} failed: {type(exc).__name__}: {ig.scrub(exc)}", flush=True)
            outcome = "failed"
        key = {"dm_sent": "sent", "failed": "failed", "limit_reached": "limit_reached"}.get(outcome, "skipped")
        counts[key] += 1
    print(f"{LOG} shop={shop_id} post={post_id}: held comments released {counts}", flush=True)


def handle_webhook_body(body: Any, *, client: Any = None, http: Any = None) -> list[str]:
    """Background task for POST /webhook/instagram. Never raises."""
    try:
        comments, others = comment_events(body)
    except Exception as exc:
        print(f"{LOG} unreadable webhook body: {type(exc).__name__}", flush=True)
        return []
    for kind in others:
        print(f"{LOG} ignored event type={kind}", flush=True)
    results = []
    for entry_id, value in comments:
        results.append(handle_comment(entry_id, value, client=client, http=http))
    return results
