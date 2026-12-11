"""The shop's own "Instagram" tab in the shop web app (logged in with the shop's normal login).

Auth: the same shop session as every other shop endpoint (auth_deps.get_current_shop_context).
The shop id ALWAYS comes from that session, never from the URL or the body, and every query is
filtered by it: a shop can never read or change another shop's account, posts or leads.
Every endpoint answers 403 while the shop's Instagram module (shops.ig_enabled) is off.

  GET  /shop/instagram/status              -> {connected, ig_username, connected_at, token_expired, configured}
  POST /shop/instagram/connect-url         -> {authorize_url, expires_in_seconds}; after the login the
                                              browser comes back to TRYON_PUBLIC_BASE_URL + "/instagram"
                                              with ?connected=1 or ?connect_error=<short code>
  POST /shop/instagram/disconnect          -> the status above
  POST /shop/instagram/posts/refresh       -> reads the 30 newest posts from Instagram, creates / updates
                                              their rows -> {fetched, created, updated, skipped}
  GET  /shop/instagram/posts?page=1        -> newest first, 20 a page, + off_count (badge)
  POST /shop/instagram/posts/{id}/setup    -> multipart: photo (required while the post is off),
                                              offer_text (max 60, "" = no offer), valid_days (3/7/15,
                                              default 7), piece_type (optional). Sets the post live and
                                              then DMs the comments held on it (< 7 days old).
  GET  /shop/instagram/leads?page=1        -> the shop's leads, newest first, 50 a page, full phone
                                              numbers (their own customers, who consented) + 7-day counts

A post is "live" when the shop's piece photo is set (source_frame_path) and status is 'ready'
(comments.post_is_live); otherwise "off" and comments on it are held, not answered.
The piece photo is a SHOP product photo, never a customer photo. Tokens never leave the backend.
Must not import whatsapp_state or whatsapp_watcher (the retired bot).
"""
from __future__ import annotations

import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.concurrency import run_in_threadpool

from auth_deps import CurrentShopContext, get_current_shop_context
from instagram_tryon import comments, connect_api, prompts
from instagram_tryon import instagram_oauth as ig
from instagram_tryon import shop_admin_api as admin
from instagram_tryon.public_api import signed_url
from supabase_client import get_supabase_admin_client

LOG = "[ig_shop]"
BUCKET = "instagram-posts"
POSTS = "instagram_posts"
SESSIONS = "ig_tryon_sessions"
LEADS = "tryon_leads"

POSTS_PAGE_SIZE = 20
LEADS_PAGE_SIZE = 50
SIGNED_URL_SECONDS = 15 * 60
CAPTION_CHARS = 120
DISPLAY_MAX_AGE = timedelta(hours=4)  # Instagram CDN links expire: re-read them after this
DISPLAY_REFRESH_MAX = 20  # at most this many Instagram reads per listing
DISPLAY_REFRESH_THREADS = 5

OFFER_MAX_CHARS = 60
VALID_DAYS = (3, 7, 15)
DEFAULT_VALID_DAYS = 7
MAX_PHOTO_BYTES = admin.MAX_IMAGE_BYTES  # 10 MB
STATS_DAYS = 7

POST_COLUMNS = (
    "id, shop_id, ig_media_id, media_type, permalink, caption, piece_type, status, source_frame_path, "
    "voucher_text, voucher_valid_days, posted_at, display_url, display_url_at, created_at"
)
LEAD_COLUMNS = (
    "id, created_at, phone_number, city, post_id, voucher_code, voucher_expires_at, whatsapp_status"
)

router = APIRouter(prefix="/shop/instagram", tags=["Shop", "Instagram"])

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_TZ_NO_COLON = re.compile(r"([+-]\d{2})(\d{2})$")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _rows(result: Any) -> list[dict]:
    data = getattr(result, "data", None)
    return data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])


def _bad(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def _clean_uuid(value: Any, what: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError):
        raise _bad(f"Invalid {what} id") from None


def _page(value: Any) -> int:
    try:
        page = int(str(value).strip())
    except (TypeError, ValueError):
        raise _bad("Page must be a whole number.") from None
    if page < 1 or page > 10_000:
        raise _bad("Page must be between 1 and 10000.")
    return page


def _parse_time(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        when = datetime.fromisoformat(_TZ_NO_COLON.sub(r"\1:\2", str(value).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- module + account


def require_module(client: Any, shop_id: str) -> dict:
    """The calling shop's row; 403 while its Instagram module is off."""
    rows = _rows(client.table("shops").select("*").eq("id", shop_id).limit(1).execute())
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Shop not found")
    if rows[0].get("ig_enabled") is not True:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Instagram try-on is not switched on for this shop."
        )
    return rows[0]


def _account(client: Any, shop_id: str) -> Optional[dict]:
    rows = _rows(
        client.table("instagram_accounts")
        .select("shop_id, ig_user_id, ig_username, access_token")
        .eq("shop_id", shop_id)
        .is_("disconnected_at", "null")
        .limit(1)
        .execute()
    )
    return rows[0] if rows else None


def connection_status(client: Any, shop_id: str) -> dict:
    full = connect_api.status_for(client, shop_id)
    return {
        "connected": full["connected"],
        "ig_username": full["ig_username"],
        "connected_at": full["connected_at"],
        "token_expired": full["token_expired"],
        "configured": full["configured"],
    }


def connect_url(client: Any, shop_id: str) -> dict:
    try:
        ig.require_configured()
    except ig.InstagramNotConfigured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Instagram connect is not available yet."
        ) from None
    return {
        "authorize_url": ig.authorize_url(shop_id, origin=ig.ORIGIN_SHOP),
        "expires_in_seconds": ig.STATE_TTL_SECONDS,
    }


# ---------------------------------------------------------------- display picture


def media_label(media_type: Any) -> str:
    kind = str(media_type or "").strip().upper()
    if kind in ("VIDEO", "REELS"):
        return "Reel"
    if kind == "CAROUSEL_ALBUM":
        return "Carousel"
    if kind == "IMAGE":
        return "Photo"
    return "Post"  # not read from Instagram yet (e.g. a post known only from a comment)


def display_picture(media: dict) -> Optional[str]:
    """The picture as shown on the profile grid: the cover (thumbnail_url) for a video / reel,
    media_url for a photo, the first child's picture for a carousel. A reel with licensed audio
    may have no media_url: its cover is enough."""
    kind = str(media.get("media_type") or "").upper()
    if kind == "CAROUSEL_ALBUM":
        children = (media.get("children") or {}).get("data") if isinstance(media.get("children"), dict) else None
        first = children[0] if isinstance(children, list) and children and isinstance(children[0], dict) else None
        if first:
            picture = display_picture(first)
            if picture:
                return picture
    if kind == "VIDEO":
        return media.get("thumbnail_url") or None
    return media.get("media_url") or media.get("thumbnail_url") or None


def media_values(media: dict, now: datetime) -> dict:
    """The row fields one Instagram media read gives us."""
    values: dict = {"display_url": display_picture(media), "display_url_at": now.isoformat()}
    if media.get("media_type"):
        values["media_type"] = str(media["media_type"]).upper()
    if media.get("permalink"):
        values["permalink"] = str(media["permalink"])
    if media.get("caption") is not None:
        values["caption"] = str(media.get("caption") or "")
    posted = _parse_time(media.get("timestamp"))
    if posted:
        values["posted_at"] = posted.astimezone(timezone.utc).isoformat()
    return values


def refresh_posts(client: Any, shop_id: str, *, http: Any = None, now: Optional[datetime] = None) -> dict:
    """Read the account's newest posts and create / update this shop's rows for them. A media id
    that already belongs to another shop's row is skipped (never changed)."""
    now = now or _utc_now()
    account = _account(client, shop_id)
    if not account:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Connect your Instagram account first.")
    token = str(account.get("access_token") or "")
    try:
        items = ig.list_recent_media(token, http=http)
    except ig.InstagramApiError as exc:
        print(f"{LOG} refresh shop={shop_id}: {ig.scrub(exc, token)}", flush=True)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="Instagram did not answer. Try again in a minute."
        ) from None

    ids = [str(item["id"]) for item in items]
    existing = {
        str(row["ig_media_id"]): row
        for row in _rows(client.table(POSTS).select("id, shop_id, ig_media_id").in_("ig_media_id", ids).execute())
    } if ids else {}
    created = updated = skipped = 0
    for item in items:
        media_id = str(item["id"])
        values = media_values(item, now)
        row = existing.get(media_id)
        if row is None:
            try:
                client.table(POSTS).insert({"shop_id": shop_id, "ig_media_id": media_id, "status": "pending", **values}).execute()
                created += 1
                continue
            except Exception as exc:
                if not comments._is_unique_violation(exc, "ig_media_id"):
                    raise
                found = _rows(client.table(POSTS).select("id, shop_id, ig_media_id").eq("ig_media_id", media_id).limit(1).execute())
                row = found[0] if found else None
        if row is None or str(row.get("shop_id")) != shop_id:
            skipped += 1
            continue
        client.table(POSTS).update(values).eq("id", row["id"]).eq("shop_id", shop_id).execute()
        updated += 1
    print(f"{LOG} refresh shop={shop_id}: {len(items)} read, {created} new, {updated} updated, {skipped} skipped", flush=True)
    return {"fetched": len(items), "created": created, "updated": updated, "skipped": skipped}


def _stale(row: dict, now: datetime) -> bool:
    read_at = _parse_time(row.get("display_url_at"))
    return read_at is None or now - read_at >= DISPLAY_MAX_AGE


def refresh_stale_pictures(client: Any, shop_id: str, rows: list[dict], *, http: Any = None,
                           now: Optional[datetime] = None) -> None:
    """Re-read posts whose picture link is missing or older than 4 hours (Instagram's links
    expire), updating `rows` in place. Never raises: on any problem the old link stays."""
    now = now or _utc_now()
    stale = [row for row in rows if row.get("ig_media_id") and _stale(row, now)][:DISPLAY_REFRESH_MAX]
    if not stale:
        return
    try:
        account = _account(client, shop_id)
    except Exception:
        return
    if not account:
        return
    token = str(account.get("access_token") or "")

    def read(row: dict) -> Optional[dict]:
        try:
            return ig.read_media(str(row["ig_media_id"]), token, http=http)
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=DISPLAY_REFRESH_THREADS) as pool:
        results = list(pool.map(read, stale))
    failed = 0
    for row, media in zip(stale, results):
        # A failed read is not retried for 4 hours either (no hammering Instagram for a deleted post).
        values = media_values(media, now) if media else {"display_url_at": now.isoformat()}
        failed += 0 if media else 1
        try:
            client.table(POSTS).update(values).eq("id", row["id"]).eq("shop_id", shop_id).execute()
            row.update(values)
        except Exception as exc:
            print(f"{LOG} picture refresh shop={shop_id} post={row.get('id')}: {type(exc).__name__}", flush=True)
    if failed:
        print(f"{LOG} picture refresh shop={shop_id}: {failed} of {len(stale)} post(s) could not be read", flush=True)


# ---------------------------------------------------------------- posts


def _count(result: Any) -> int:
    count = getattr(result, "count", None)
    return int(count) if isinstance(count, int) else len(_rows(result))


def _post_counts(client: Any, shop_id: str, post_ids: list[str]) -> dict:
    """{post_id: {"sent", "leads"}} for these posts of this shop."""
    counts = {pid: {"sent": 0, "leads": 0} for pid in post_ids}
    if not post_ids:
        return counts
    for row in _rows(
        client.table(SESSIONS).select("post_id").eq("shop_id", shop_id).eq("status", "sent").in_("post_id", post_ids).execute()
    ):
        if str(row.get("post_id")) in counts:
            counts[str(row["post_id"])]["sent"] += 1
    for row in _rows(client.table(LEADS).select("post_id").eq("shop_id", shop_id).in_("post_id", post_ids).execute()):
        if str(row.get("post_id")) in counts:
            counts[str(row["post_id"])]["leads"] += 1
    return counts


def _post_payload(client: Any, row: dict, counts: dict, held: dict) -> dict:
    post_id = str(row.get("id"))
    live = comments.post_is_live(row)
    caption = row.get("caption")
    offer = row.get("voucher_text")
    return {
        "id": row.get("id"),
        "posted_at": row.get("posted_at") or row.get("created_at"),
        "media_type": media_label(row.get("media_type")),
        "display_url": row.get("display_url"),
        "permalink": row.get("permalink"),
        "caption": str(caption)[:CAPTION_CHARS] if caption else None,
        "status": "live" if live else "off",
        "piece_photo_url": signed_url(client, BUCKET, row.get("source_frame_path"), SIGNED_URL_SECONDS) if live else None,
        "offer_text": str(offer).strip() or None if offer is not None else None,
        "valid_days": row.get("voucher_valid_days") or DEFAULT_VALID_DAYS,
        "piece_type": row.get("piece_type") or "unknown",
        "tryons_sent_count": counts.get(post_id, {}).get("sent", 0),
        "leads_count": counts.get(post_id, {}).get("leads", 0),
        "held_comments_count": held.get(post_id, 0),
    }


def _shop_post(client: Any, shop_id: str, post_id: str) -> dict:
    rows = _rows(client.table(POSTS).select(POST_COLUMNS).eq("id", post_id).eq("shop_id", shop_id).limit(1).execute())
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Post not found")
    return rows[0]


def post_payload(client: Any, shop_id: str, row: dict, now: Optional[datetime] = None) -> dict:
    post_id = str(row["id"])
    return _post_payload(
        client, row, _post_counts(client, shop_id, [post_id]), comments.held_counts(client, shop_id, [post_id], now)
    )


def list_posts(client: Any, shop_id: str, page: int = 1, *, http: Any = None, now: Optional[datetime] = None) -> dict:
    now = now or _utc_now()
    start = (page - 1) * POSTS_PAGE_SIZE
    result = (
        client.table(POSTS)
        .select(POST_COLUMNS, count="exact")
        .eq("shop_id", shop_id)
        .order("posted_at", desc=True, nullsfirst=False)
        .order("created_at", desc=True)
        .order("id", desc=True)
        .range(start, start + POSTS_PAGE_SIZE - 1)
        .execute()
    )
    rows = _rows(result)
    total = getattr(result, "count", None)
    live_total = _count(
        client.table(POSTS).select("id", count="exact").eq("shop_id", shop_id).eq("status", "ready")
        .not_.is_("source_frame_path", "null").execute()
    )
    refresh_stale_pictures(client, shop_id, rows, http=http, now=now)
    post_ids = [str(row["id"]) for row in rows if row.get("id")]
    counts = _post_counts(client, shop_id, post_ids)
    held = comments.held_counts(client, shop_id, post_ids, now)
    total_count = total if isinstance(total, int) else None
    return {
        "page": page,
        "page_size": POSTS_PAGE_SIZE,
        "total": total_count,
        "has_more": (start + len(rows) < total_count) if total_count is not None else len(rows) == POSTS_PAGE_SIZE,
        "off_count": max(0, total_count - live_total) if total_count is not None else None,
        "posts": [_post_payload(client, row, counts, held) for row in rows],
    }


def clean_offer(value: Any) -> str:
    """Trimmed, one line, at most 60 characters. "" = no offer."""
    text = str(value or "").strip()
    if _CONTROL.search(text):
        raise _bad("The offer must be a single line.")
    if len(text) > OFFER_MAX_CHARS:
        raise _bad(f"The offer can be at most {OFFER_MAX_CHARS} characters.")
    return text


def clean_valid_days(value: Any) -> int:
    try:
        days = int(str(value).strip())
    except (TypeError, ValueError):
        days = None
    if days not in VALID_DAYS:
        raise _bad("Valid days must be 3, 7 or 15.")
    return days


def setup_post(
    client: Any,
    shop_id: str,
    post_id: str,
    *,
    photo: Optional[bytes] = None,
    content_type: Optional[str] = None,
    offer_text: Optional[str] = None,
    valid_days: Optional[str] = None,
    piece_type: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Set the piece photo and the offer, and make the post live. None = field not sent (kept)."""
    now = now or _utc_now()
    row = _shop_post(client, shop_id, post_id)
    previous = str(row.get("status") or "")
    if previous == "preparing":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="This post is being prepared right now. Try again in a few minutes."
        )
    was_live = comments.post_is_live(row)
    has_photo = bool(photo)
    if not has_photo and not was_live:
        raise _bad("Upload a clear photo of the piece to put this post live.")

    # Every field is checked before anything is saved.
    values: dict = {}
    if offer_text is not None:
        values["voucher_text"] = clean_offer(offer_text)
    elif row.get("voucher_text") is None:
        values["voucher_text"] = ""  # the shop manages this post: no fallback to a shop-wide offer
    if valid_days is not None and str(valid_days).strip():
        values["voucher_valid_days"] = clean_valid_days(valid_days)
    elif row.get("voucher_valid_days") not in VALID_DAYS:
        values["voucher_valid_days"] = DEFAULT_VALID_DAYS
    if piece_type is not None and str(piece_type).strip():
        piece = str(piece_type).strip().lower()
        if piece not in prompts.PIECE_TYPES:
            raise _bad(f"Piece type must be one of: {', '.join(prompts.PIECE_TYPES)}.")
        values["piece_type"] = piece

    if has_photo:
        jpeg = admin.prepare_jewellery_photo(photo, content_type)  # 400 unless a readable photo <= 10 MB
        stamp = now.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S%f")
        path = f"{shop_id}/{post_id}/piece_{stamp}.jpg"
        client.storage.from_(BUCKET).upload(path, jpeg, {"content-type": "image/jpeg", "upsert": "true"})
        values.update({
            "source_frame_path": path,
            "is_overridden": True,
            "model_image_path": None,
            "status": "ready",
            "prepared_at": now.isoformat(),
            "error": None,
        })

    if values:
        # Only if nothing changed in between (a worker could have claimed it a moment ago).
        changed = _rows(
            client.table(POSTS).update(values).eq("id", post_id).eq("shop_id", shop_id).eq("status", previous).execute()
        )
        if not changed:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The post changed just now. Try again.")
    print(
        f"{LOG} post set up shop={shop_id} post={post_id} photo={'new' if has_photo else 'kept'} "
        f"fields={','.join(sorted(values))}",
        flush=True,
    )
    return post_payload(client, shop_id, _shop_post(client, shop_id, post_id), now)


# ---------------------------------------------------------------- leads


def list_leads(client: Any, shop_id: str, page: int = 1, *, http: Any = None, now: Optional[datetime] = None) -> dict:
    now = now or _utc_now()
    start = (page - 1) * LEADS_PAGE_SIZE
    result = (
        client.table(LEADS)
        .select(LEAD_COLUMNS, count="exact")
        .eq("shop_id", shop_id)
        .order("created_at", desc=True)
        .order("id", desc=True)
        .range(start, start + LEADS_PAGE_SIZE - 1)
        .execute()
    )
    rows = _rows(result)
    total = getattr(result, "count", None)

    post_ids = sorted({str(row["post_id"]) for row in rows if row.get("post_id")})
    posts = (
        _rows(client.table(POSTS).select(POST_COLUMNS).eq("shop_id", shop_id).in_("id", post_ids).execute())
        if post_ids else []
    )
    refresh_stale_pictures(client, shop_id, posts, http=http, now=now)
    by_id = {str(post["id"]): post for post in posts}

    since = admin.window_start(STATS_DAYS, now).isoformat()
    leads_7 = _count(client.table(LEADS).select("id", count="exact").eq("shop_id", shop_id).gte("created_at", since).execute())
    sent_7 = _count(
        client.table(SESSIONS).select("id", count="exact").eq("shop_id", shop_id).eq("status", "sent")
        .gte("created_at", since).execute()
    )
    total_count = total if isinstance(total, int) else None
    return {
        "page": page,
        "page_size": LEADS_PAGE_SIZE,
        "total": total_count,
        "has_more": (start + len(rows) < total_count) if total_count is not None else len(rows) == LEADS_PAGE_SIZE,
        "leads_last_7_days": leads_7,
        "tryons_sent_last_7_days": sent_7,
        "leads": [
            {
                "id": row.get("id"),
                "created_at": row.get("created_at"),
                "phone_number": row.get("phone_number"),
                "city": row.get("city"),
                "voucher_code": row.get("voucher_code"),
                "voucher_expires_at": row.get("voucher_expires_at"),
                "whatsapp_status": row.get("whatsapp_status"),
                "post_id": row.get("post_id"),
                "post_display_url": by_id.get(str(row.get("post_id")), {}).get("display_url"),
                "post_permalink": by_id.get(str(row.get("post_id")), {}).get("permalink"),
            }
            for row in rows
        ],
    }


# ---------------------------------------------------------------- endpoints


def _client_for(current: CurrentShopContext, client: Any = None) -> tuple[Any, str]:
    client = client or get_supabase_admin_client()
    require_module(client, current.shop_id)
    return client, current.shop_id


@router.get("/status")
def shop_instagram_status(current: CurrentShopContext = Depends(get_current_shop_context)):
    client, shop_id = _client_for(current)
    return connection_status(client, shop_id)


@router.post("/connect-url")
def shop_instagram_connect_url(current: CurrentShopContext = Depends(get_current_shop_context)):
    client, shop_id = _client_for(current)
    return connect_url(client, shop_id)


@router.post("/disconnect")
def shop_instagram_disconnect(current: CurrentShopContext = Depends(get_current_shop_context)):
    client, shop_id = _client_for(current)
    connect_api.disconnect(client, shop_id)
    return connection_status(client, shop_id)


@router.post("/posts/refresh")
def shop_instagram_refresh_posts(current: CurrentShopContext = Depends(get_current_shop_context)):
    client, shop_id = _client_for(current)
    return refresh_posts(client, shop_id)


@router.get("/posts")
def shop_instagram_posts(page: str = Query(default="1"), current: CurrentShopContext = Depends(get_current_shop_context)):
    client, shop_id = _client_for(current)
    return list_posts(client, shop_id, _page(page))


@router.post("/posts/{post_id}/setup")
async def shop_instagram_setup_post(
    post_id: str,
    background_tasks: BackgroundTasks,
    photo: Optional[UploadFile] = File(default=None),
    offer_text: Optional[str] = Form(default=None),
    valid_days: Optional[str] = Form(default=None),
    piece_type: Optional[str] = Form(default=None),
    current: CurrentShopContext = Depends(get_current_shop_context),
):
    post_id = _clean_uuid(post_id, "post")
    data = await photo.read(MAX_PHOTO_BYTES + 1) if photo is not None else b""
    content_type = photo.content_type if photo is not None else None

    client = get_supabase_admin_client()

    def run() -> dict:
        _, shop_id = _client_for(current, client)
        return setup_post(
            client, shop_id, post_id, photo=data or None, content_type=content_type,
            offer_text=offer_text, valid_days=valid_days, piece_type=piece_type,
        )

    payload = await run_in_threadpool(run)
    if payload["status"] == "live" and payload["held_comments_count"]:
        # After the answer: DM the comments that waited for this post (each at most once).
        background_tasks.add_task(comments.release_held_comments, current.shop_id, post_id, client=client)
    return payload


@router.get("/leads")
def shop_instagram_leads(page: str = Query(default="1"), current: CurrentShopContext = Depends(get_current_shop_context)):
    client, shop_id = _client_for(current)
    return list_leads(client, shop_id, _page(page))
