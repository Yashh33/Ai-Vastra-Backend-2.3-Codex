"""Admin only: the "Instagram" tab of a shop in the admin panel.

- GET  /admin/shops/{shop_id}/instagram/settings          -> the shop's Instagram try-on settings
- PUT  /admin/shops/{shop_id}/instagram/settings          -> validate + save them (partial body allowed)
- GET  /admin/shops/{shop_id}/instagram/funnel            -> session / lead counts, last 7 and 30 days (India time)
- GET  /admin/shops/{shop_id}/instagram/posts?page=1      -> posts, newest first, 20 a page, signed image URLs
- PUT  /admin/shops/{shop_id}/instagram/posts/{post_id}   -> piece type and the post's own voucher terms
- POST /admin/shops/{shop_id}/instagram/posts/{post_id}/image  (multipart: file, piece_type?)
       -> swap the picked picture for a shop-uploaded jewellery photo (is_overridden = true).
          The post is 'ready' (live) at once, no model image, and comments held on it get their
          DM; only when IG_MODEL_IMAGE_ENABLED and IG_AUTO_PREP_ENABLED are both on is it
          'pending' so the worker draws the model image from it.
- GET  /admin/shops/{shop_id}/instagram/leads?page=1      -> leads, newest first, 50 a page (full phone numbers)
- GET  /admin/shops/{shop_id}/instagram/leads.csv?date_from=&date_to=  -> the same columns as CSV

Same protection as admin_api.py (X-Admin-Secret). Every query is filtered by the shop in the URL:
nothing of another shop is ever read or written. The swapped picture is a SHOP product photo,
never a customer photo. Must not import whatsapp_state or whatsapp_watcher (the retired bot).
"""
from __future__ import annotations

import csv
import io
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, Body, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import Response

from admin_deps import verify_admin_secret
from config import get_settings
from instagram_tryon import prompts
from instagram_tryon.public_api import signed_url
from supabase_client import get_supabase_admin_client

LOG = "[ig_admin]"
IST = timezone(timedelta(hours=5, minutes=30))  # Asia/Kolkata (no daylight saving)
BUCKET = "instagram-posts"
POSTS = "instagram_posts"
SESSIONS = "ig_tryon_sessions"
LEADS = "tryon_leads"

POSTS_PAGE_SIZE = 20
LEADS_PAGE_SIZE = 50
SIGNED_URL_SECONDS = 15 * 60
CAPTION_CHARS = 120
FETCH_CHUNK = 1000  # PostgREST returns at most 1000 rows per request
FETCH_MAX_ROWS = 100_000
CSV_DEFAULT_DAYS = 30
CSV_MAX_DAYS = 366

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_EDGE = 1536
MAX_PIXELS = 40_000_000
IMAGE_TYPES = {"image/jpeg": "JPEG", "image/jpg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}

SESSION_STATUSES = (
    "dm_sent", "opened", "outside_city", "selfie_taken", "number_given", "generating", "sent", "failed", "limit_reached",
)
PIECE_TYPES = prompts.PIECE_TYPES  # earrings, necklace, ring, bangle, set, other

SETTINGS_COLUMNS = (
    "ig_enabled", "ig_keywords", "ig_allowed_cities", "ig_voucher_text", "ig_voucher_valid_days",
    "ig_daily_tryon_limit", "store_address", "store_maps_url",
)
POST_COLUMNS = (
    "id, ig_media_id, permalink, caption, media_type, piece_type, status, error, is_overridden, "
    "voucher_text, voucher_valid_days, prepared_at, source_frame_path, model_image_path, created_at"
)
LEAD_COLUMNS = (
    "id, created_at, phone_number, city, post_id, voucher_code, voucher_expires_at, whatsapp_status, opted_out_at"
)
CSV_HEADER = (
    "created_at", "phone_number", "city", "post_permalink", "voucher_code", "voucher_expires_at",
    "whatsapp_status", "opted_out_at",
)

router = APIRouter(
    prefix="/admin/shops/{shop_id}/instagram",
    tags=["Admin", "Instagram"],
    dependencies=[Depends(verify_admin_secret)],
)


# ---------------------------------------------------------------- small helpers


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


def _shop(client: Any, shop_id: str, columns: str = "id") -> dict:
    rows = _rows(client.table("shops").select(columns).eq("id", shop_id).limit(1).execute())
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Shop not found")
    return rows[0]


def _post(client: Any, shop_id: str, post_id: str, columns: str = POST_COLUMNS) -> dict:
    rows = _rows(client.table(POSTS).select(columns).eq("id", post_id).eq("shop_id", shop_id).limit(1).execute())
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Post not found for this shop")
    return rows[0]


def _has_connection(client: Any, shop_id: str) -> bool:
    return bool(
        _rows(
            client.table("instagram_accounts")
            .select("id")
            .eq("shop_id", shop_id)
            .is_("disconnected_at", "null")
            .limit(1)
            .execute()
        )
    )


def _fetch_all(make_query) -> list[dict]:
    """Every row of a query, 1000 at a time (make_query() returns a fresh, filtered query)."""
    out: list[dict] = []
    start = 0
    while start < FETCH_MAX_ROWS:
        chunk = _rows(make_query().range(start, start + FETCH_CHUNK - 1).execute())
        out.extend(chunk)
        if len(chunk) < FETCH_CHUNK:
            break
        start += FETCH_CHUNK
    return out


def _page(value: Any) -> int:
    try:
        page = int(value)
    except (TypeError, ValueError):
        raise _bad("Page must be a whole number (1, 2, 3 …).") from None
    if page < 1:
        raise _bad("Page must be 1 or more.")
    return page


# ---------------------------------------------------------------- validation


class Invalid(Exception):
    """One friendly message per wrong field."""


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _as_list(value: Any, what: str) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (list, tuple)):
        raise Invalid(f"{what} must be a list.")
    out = []
    for item in value:
        if not isinstance(item, (str, int, float)) or isinstance(item, bool):
            raise Invalid(f"{what} can only contain text.")
        out.append(str(item))
    return out


def clean_keywords(value: Any) -> list[str]:
    seen: list[str] = []
    for raw in _as_list(value, "Keywords"):
        word = " ".join(raw.split()).lower()
        if not word:
            continue
        if len(word) > 30:
            raise Invalid(f'Keyword "{word[:30]}…" is too long (max 30 characters).')
        if word not in seen:
            seen.append(word)
    if not seen:
        raise Invalid("Add at least one keyword.")
    if len(seen) > 30:
        raise Invalid(f"Too many keywords ({len(seen)}): max 30.")
    return seen


def clean_cities(value: Any) -> list[str]:
    seen: list[str] = []
    keys: set[str] = set()
    for raw in _as_list(value, "Cities"):
        city = " ".join(raw.split())
        if not city:
            continue
        if len(city) > 40:
            raise Invalid(f'City "{city[:40]}…" is too long (max 40 characters).')
        key = city.casefold()
        if key not in keys:
            keys.add(key)
            seen.append(city)
    if not seen:
        raise Invalid("Add at least one city.")
    if len(seen) > 20:
        raise Invalid(f"Too many cities ({len(seen)}): max 20.")
    return seen


def clean_voucher_text(value: Any) -> Optional[str]:
    """None for empty. Max 80 characters, one line."""
    if _is_blank(value):
        return None
    if not isinstance(value, str):
        raise Invalid("Voucher text must be text.")
    if "\n" in value or "\r" in value:
        raise Invalid("Voucher text must be a single line (no line breaks).")
    text = value.strip()
    if len(text) > 80:
        raise Invalid(f"Voucher text is too long ({len(text)} characters): max 80.")
    return text


def _whole_number(value: Any, what: str, low: int, high: int) -> int:
    if isinstance(value, bool):
        raise Invalid(f"{what} must be a whole number from {low} to {high}.")
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        raise Invalid(f"{what} must be a whole number from {low} to {high}.") from None
    if number != number or number != int(number) or not low <= number <= high:
        raise Invalid(f"{what} must be a whole number from {low} to {high}.")
    return int(number)


def clean_voucher_days(value: Any) -> int:
    return _whole_number(value, "Voucher valid days", 1, 60)


def clean_daily_limit(value: Any) -> int:
    return _whole_number(value, "Daily try-on limit", 0, 500)


def clean_address(value: Any) -> Optional[str]:
    if _is_blank(value):
        return None
    if not isinstance(value, str):
        raise Invalid("Store address must be text.")
    text = value.strip()
    if len(text) > 200:
        raise Invalid(f"Store address is too long ({len(text)} characters): max 200.")
    return text


def clean_maps_url(value: Any) -> Optional[str]:
    if _is_blank(value):
        return None
    if not isinstance(value, str):
        raise Invalid("Google Maps link must be text.")
    url = value.strip()
    if not url.lower().startswith("https://") or len(url) <= len("https://") or any(c.isspace() for c in url):
        raise Invalid("Google Maps link must start with https:// (or leave it empty).")
    if len(url) > 500:
        raise Invalid("Google Maps link is too long (max 500 characters).")
    return url


def clean_bool(value: Any, what: str) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "1", "on", "yes"):
        return True
    if text in ("false", "0", "off", "no"):
        return False
    raise Invalid(f"{what} must be on or off.")


_SETTING_CLEANERS = {
    "ig_enabled": lambda v: clean_bool(v, "Instagram try-on"),
    "ig_keywords": clean_keywords,
    "ig_allowed_cities": clean_cities,
    "ig_voucher_text": clean_voucher_text,
    "ig_voucher_valid_days": clean_voucher_days,
    "ig_daily_tryon_limit": clean_daily_limit,
    "store_address": clean_address,
    "store_maps_url": clean_maps_url,
}


def validate_settings(body: Any) -> dict:
    """The fields present in body, cleaned. Raises HTTP 400 listing every wrong field."""
    if not isinstance(body, dict):
        raise _bad("Send the settings as a JSON object.")
    cleaned: dict = {}
    errors: list[str] = []
    for key, cleaner in _SETTING_CLEANERS.items():
        if key not in body:
            continue
        try:
            cleaned[key] = cleaner(body[key])
        except Invalid as exc:
            errors.append(str(exc))
    if errors:
        raise _bad(" ".join(errors))
    if not cleaned:
        raise _bad("Nothing to save.")
    return cleaned


def _settings_payload(shop: dict, connected: bool) -> dict:
    out = {key: shop.get(key) for key in SETTINGS_COLUMNS}
    out["ig_enabled"] = shop.get("ig_enabled") is True
    out["ig_keywords"] = list(shop.get("ig_keywords") or [])
    out["ig_allowed_cities"] = list(shop.get("ig_allowed_cities") or [])
    out["instagram_connected"] = connected
    return out


# ---------------------------------------------------------------- settings


def get_settings_for(client: Any, shop_id: str) -> dict:
    shop = _shop(client, shop_id, "id, " + ", ".join(SETTINGS_COLUMNS))
    return _settings_payload(shop, _has_connection(client, shop_id))


def save_settings(client: Any, shop_id: str, body: Any) -> dict:
    _shop(client, shop_id)
    values = validate_settings(body)
    connected = _has_connection(client, shop_id)
    # Switching it ON from off still needs a connection here. When it is already on (e.g. the
    # module was switched on in Shop settings so the shop can connect from its own app), saving
    # the other settings must keep working.
    already_on = _shop(client, shop_id, "id, ig_enabled").get("ig_enabled") is True
    if values.get("ig_enabled") and not connected and not already_on:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Connect this shop's Instagram account first, then switch Instagram try-on on.",
        )
    client.table("shops").update(values).eq("id", shop_id).execute()
    print(f"{LOG} settings saved shop={shop_id} fields={','.join(sorted(values))}", flush=True)
    return get_settings_for(client, shop_id)


@router.get("/settings")
def instagram_settings(shop_id: str):
    return get_settings_for(get_supabase_admin_client(), _clean_uuid(shop_id, "shop"))


@router.put("/settings")
def instagram_settings_save(shop_id: str, body: Any = Body(default=None)):
    return save_settings(get_supabase_admin_client(), _clean_uuid(shop_id, "shop"), body)


# ---------------------------------------------------------------- funnel


def window_start(days: int, now: Optional[datetime] = None) -> datetime:
    """Midnight India time at the start of the window: today plus the days - 1 days before it."""
    today = (now or _utc_now()).astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    return today - timedelta(days=days - 1)


def _parse_time(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def count_window(sessions: list[dict], leads: list[dict], start: datetime) -> dict:
    by_status = {name: 0 for name in SESSION_STATUSES}
    total = opened = 0
    for row in sessions:
        moment = _parse_time(row.get("created_at"))
        if not moment or moment < start:
            continue
        total += 1
        name = str(row.get("status") or "")
        if name in by_status:
            by_status[name] += 1
        if row.get("opened_at") or name not in ("dm_sent", "limit_reached"):
            opened += 1
    in_window = []
    for row in leads:
        moment = _parse_time(row.get("created_at"))
        if moment and moment >= start:
            in_window.append(row)
    leads_total = len(in_window)
    opted_out = sum(1 for row in in_window if row.get("opted_out_at"))
    return {
        "from": start.isoformat(),
        "by_status": by_status,
        "total_sessions": total,
        "total_leads": leads_total,
        "opted_out_leads": opted_out,
        # The tab's funnel row (status counts are where each session is NOW).
        "comments": total,
        "dms_sent": total - by_status["limit_reached"],
        "opened": opened,
        "outside_city": by_status["outside_city"],
        "tryons_sent": by_status["sent"],
        "failed": by_status["failed"],
        "limit_reached": by_status["limit_reached"],
        "leads": leads_total,
        "opted_out": opted_out,
    }


def funnel_for(client: Any, shop_id: str, now: Optional[datetime] = None) -> dict:
    _shop(client, shop_id)
    now = now or _utc_now()
    start30, start7 = window_start(30, now), window_start(7, now)
    since = start30.isoformat()
    sessions = _fetch_all(
        lambda: client.table(SESSIONS).select("status, opened_at, created_at")
        .eq("shop_id", shop_id).gte("created_at", since).order("created_at", desc=False)
    )
    leads = _fetch_all(
        lambda: client.table(LEADS).select("created_at, opted_out_at")
        .eq("shop_id", shop_id).gte("created_at", since).order("created_at", desc=False)
    )
    return {
        "timezone": "Asia/Kolkata",
        "last_7_days": count_window(sessions, leads, start7),
        "last_30_days": count_window(sessions, leads, start30),
    }


@router.get("/funnel")
def instagram_funnel(shop_id: str):
    return funnel_for(get_supabase_admin_client(), _clean_uuid(shop_id, "shop"))


# ---------------------------------------------------------------- posts


def _post_payload(client: Any, row: dict, counts: dict) -> dict:
    caption = row.get("caption")
    return {
        "id": row.get("id"),
        "ig_media_id": row.get("ig_media_id"),
        "permalink": row.get("permalink"),
        "caption": str(caption)[:CAPTION_CHARS] if caption else caption,
        "media_type": row.get("media_type"),
        "piece_type": row.get("piece_type"),
        "status": row.get("status"),
        "error": row.get("error"),
        "is_overridden": bool(row.get("is_overridden")),
        "voucher_text": row.get("voucher_text"),
        "voucher_valid_days": row.get("voucher_valid_days"),
        "prepared_at": row.get("prepared_at"),
        "created_at": row.get("created_at"),
        "source_frame_url": signed_url(client, BUCKET, row.get("source_frame_path"), SIGNED_URL_SECONDS),
        "model_image_url": signed_url(client, BUCKET, row.get("model_image_path"), SIGNED_URL_SECONDS),
        "sessions_count": counts.get(str(row.get("id")), {}).get("sessions", 0),
        "tryons_sent_count": counts.get(str(row.get("id")), {}).get("sent", 0),
    }


def _session_counts(client: Any, shop_id: str, post_ids: list[str]) -> dict:
    if not post_ids:
        return {}
    rows = _fetch_all(
        lambda: client.table(SESSIONS).select("id, post_id, status")
        .eq("shop_id", shop_id).in_("post_id", post_ids).order("id", desc=False)
    )
    counts: dict[str, dict] = {pid: {"sessions": 0, "sent": 0} for pid in post_ids}
    for row in rows:
        entry = counts.get(str(row.get("post_id")))
        if entry is None:
            continue
        entry["sessions"] += 1
        if row.get("status") == "sent":
            entry["sent"] += 1
    return counts


def list_posts(client: Any, shop_id: str, page: int = 1) -> dict:
    _shop(client, shop_id)
    start = (page - 1) * POSTS_PAGE_SIZE
    result = (
        client.table(POSTS)
        .select(POST_COLUMNS, count="exact")
        .eq("shop_id", shop_id)
        .order("created_at", desc=True)
        .order("id", desc=True)
        .range(start, start + POSTS_PAGE_SIZE - 1)
        .execute()
    )
    rows = _rows(result)
    total = getattr(result, "count", None)
    counts = _session_counts(client, shop_id, [str(row["id"]) for row in rows if row.get("id")])
    return {
        "page": page,
        "page_size": POSTS_PAGE_SIZE,
        "total": total if isinstance(total, int) else None,
        "has_more": (start + len(rows) < total) if isinstance(total, int) else len(rows) == POSTS_PAGE_SIZE,
        "posts": [_post_payload(client, row, counts) for row in rows],
    }


def get_post(client: Any, shop_id: str, post_id: str) -> dict:
    row = _post(client, shop_id, post_id)
    return _post_payload(client, row, _session_counts(client, shop_id, [post_id]))


def clean_piece_type(value: Any) -> str:
    piece = str(value or "").strip().lower()
    if piece not in PIECE_TYPES:
        raise Invalid(f"Piece type must be one of: {', '.join(PIECE_TYPES)}.")
    return piece


def clean_post_days(value: Any) -> Optional[int]:
    return None if _is_blank(value) else _whole_number(value, "Voucher valid days", 1, 60)


_POST_CLEANERS = {
    "piece_type": clean_piece_type,
    "voucher_text": clean_voucher_text,
    "voucher_valid_days": clean_post_days,
}


def validate_post_update(body: Any) -> dict:
    if not isinstance(body, dict):
        raise _bad("Send the post fields as a JSON object.")
    cleaned: dict = {}
    errors: list[str] = []
    for key, cleaner in _POST_CLEANERS.items():
        if key not in body:
            continue
        try:
            cleaned[key] = cleaner(body[key])
        except Invalid as exc:
            errors.append(str(exc))
    if errors:
        raise _bad(" ".join(errors))
    if not cleaned:
        raise _bad("Nothing to save.")
    return cleaned


def update_post(client: Any, shop_id: str, post_id: str, body: Any) -> dict:
    _post(client, shop_id, post_id, "id")
    values = validate_post_update(body)
    client.table(POSTS).update(values).eq("id", post_id).eq("shop_id", shop_id).execute()
    print(f"{LOG} post saved shop={shop_id} post={post_id} fields={','.join(sorted(values))}", flush=True)
    return get_post(client, shop_id, post_id)


@router.get("/posts")
def instagram_posts(shop_id: str, page: str = Query(default="1")):
    return list_posts(get_supabase_admin_client(), _clean_uuid(shop_id, "shop"), _page(page))


@router.get("/posts/{post_id}")
def instagram_post(shop_id: str, post_id: str):
    return get_post(get_supabase_admin_client(), _clean_uuid(shop_id, "shop"), _clean_uuid(post_id, "post"))


@router.put("/posts/{post_id}")
def instagram_post_save(shop_id: str, post_id: str, body: Any = Body(default=None)):
    return update_post(
        get_supabase_admin_client(), _clean_uuid(shop_id, "shop"), _clean_uuid(post_id, "post"), body
    )


# ---------------------------------------------------------------- swap image


def prepare_jewellery_photo(data: bytes, content_type: Optional[str]) -> bytes:
    """The shop's photo as JPEG, long side at most 1536 px. Raises HTTP 400 when it is not a
    readable JPEG / PNG / WebP of at most 10 MB."""
    from PIL import Image, ImageOps

    kind = str(content_type or "").split(";")[0].strip().lower()
    if kind and kind not in IMAGE_TYPES and kind != "application/octet-stream":
        raise _bad("Upload a JPEG, PNG or WebP photo.")
    if not data:
        raise _bad("The photo is empty.")
    if len(data) > MAX_IMAGE_BYTES:
        raise _bad("The photo is over 10 MB. Upload a smaller one.")
    try:
        image = Image.open(io.BytesIO(data))
        if image.format not in ("JPEG", "PNG", "WEBP"):
            raise _bad("Upload a JPEG, PNG or WebP photo.")
        if image.width * image.height > MAX_PIXELS:
            raise _bad("The photo is too large (too many pixels).")
        image.load()
        image = ImageOps.exif_transpose(image)
        if image.mode in ("RGBA", "LA", "P"):
            image = image.convert("RGBA")
            background = Image.new("RGB", image.size, (255, 255, 255))
            background.paste(image, mask=image.split()[-1])
            image = background
        else:
            image = image.convert("RGB")
    except HTTPException:
        raise
    except Exception:
        raise _bad("This file could not be read as a photo.") from None
    if max(image.size) > MAX_IMAGE_EDGE:
        image.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=92)
    return out.getvalue()


def swap_post_image(
    client: Any,
    shop_id: str,
    post_id: str,
    data: bytes,
    content_type: Optional[str],
    piece_type: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict:
    row = _post(client, shop_id, post_id, "id, status")
    previous = str(row.get("status") or "")
    if previous == "preparing":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This post is being prepared right now. Try again in a few minutes.",
        )
    piece: Optional[str] = None
    if not _is_blank(piece_type):
        try:
            piece = clean_piece_type(piece_type)
        except Invalid as exc:
            raise _bad(str(exc)) from None
    jpeg = prepare_jewellery_photo(data, content_type)

    stamp = (now or _utc_now()).astimezone(timezone.utc).strftime("%Y%m%d%H%M%S%f")
    path = f"{shop_id}/{post_id}/frame_custom_{stamp}.jpg"
    client.storage.from_(BUCKET).upload(path, jpeg, {"content-type": "image/jpeg", "upsert": "true"})

    values: dict = {
        "source_frame_path": path,
        "is_overridden": True,
        "model_image_path": None,
        "error": None,
        "status": "pending",
    }
    settings = get_settings()
    if not (settings.IG_MODEL_IMAGE_ENABLED and settings.IG_AUTO_PREP_ENABLED):
        # No model image to draw: the saved picture is all the try-on needs, so ready now.
        values["status"] = "ready"
        values["prepared_at"] = (now or _utc_now()).astimezone(timezone.utc).isoformat()
    if piece:
        values["piece_type"] = piece
    # Only if nothing changed in between (a worker could have claimed it a moment ago).
    changed = _rows(
        client.table(POSTS).update(values).eq("id", post_id).eq("shop_id", shop_id).eq("status", previous).execute()
    )
    if not changed:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The post changed just now. Try again.")
    print(f"{LOG} image swapped shop={shop_id} post={post_id} ({len(jpeg)} bytes)", flush=True)
    return get_post(client, shop_id, post_id)


@router.post("/posts/{post_id}/image")
async def instagram_post_swap_image(
    shop_id: str,
    post_id: str,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    piece_type: Optional[str] = Form(default=None),
):
    shop_id, post_id = _clean_uuid(shop_id, "shop"), _clean_uuid(post_id, "post")
    data = await file.read(MAX_IMAGE_BYTES + 1)
    client = get_supabase_admin_client()
    result = swap_post_image(client, shop_id, post_id, data, file.content_type, piece_type)
    if result.get("status") == "ready":
        # The post is live now: DM the comments that waited for it (after the answer).
        from instagram_tryon import comments

        background_tasks.add_task(comments.release_held_comments, shop_id, post_id, client=client)
    return result


# ---------------------------------------------------------------- leads


def _permalinks(client: Any, shop_id: str, post_ids: list[str]) -> dict:
    ids = sorted({pid for pid in post_ids if pid})
    if not ids:
        return {}
    rows = _rows(client.table(POSTS).select("id, permalink").eq("shop_id", shop_id).in_("id", ids).execute())
    return {str(row["id"]): row.get("permalink") for row in rows}


def _lead_payload(row: dict, links: dict) -> dict:
    return {
        "id": row.get("id"),
        "created_at": row.get("created_at"),
        "phone_number": row.get("phone_number"),
        "city": row.get("city"),
        "post_permalink": links.get(str(row.get("post_id"))),
        "voucher_code": row.get("voucher_code"),
        "voucher_expires_at": row.get("voucher_expires_at"),
        "whatsapp_status": row.get("whatsapp_status"),
        "opted_out_at": row.get("opted_out_at"),
    }


def list_leads(client: Any, shop_id: str, page: int = 1) -> dict:
    _shop(client, shop_id)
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
    links = _permalinks(client, shop_id, [str(row.get("post_id") or "") for row in rows])
    return {
        "page": page,
        "page_size": LEADS_PAGE_SIZE,
        "total": total if isinstance(total, int) else None,
        "has_more": (start + len(rows) < total) if isinstance(total, int) else len(rows) == LEADS_PAGE_SIZE,
        "leads": [_lead_payload(row, links) for row in rows],
    }


def _parse_day(value: Optional[str], what: str) -> Optional[date]:
    if _is_blank(value):
        return None
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError:
        raise _bad(f"{what} must be a date like 2026-12-31.") from None


def csv_range(date_from: Optional[str], date_to: Optional[str], now: Optional[datetime] = None) -> tuple[date, date]:
    """(first day, last day), both included, India time. Default: the last 30 days."""
    today = (now or _utc_now()).astimezone(IST).date()
    end = _parse_day(date_to, "End date") or today
    start = _parse_day(date_from, "Start date") or (end - timedelta(days=CSV_DEFAULT_DAYS - 1))
    if start > end:
        raise _bad("The start date is after the end date.")
    if (end - start).days + 1 > CSV_MAX_DAYS:
        raise _bad(f"Pick at most {CSV_MAX_DAYS} days at a time.")
    return start, end


def _ist_text(value: Any) -> str:
    moment = _parse_time(value)
    return moment.astimezone(IST).strftime("%Y-%m-%d %H:%M") if moment else ""


def _csv_cell(value: Any) -> str:
    """Text for one cell; a leading = + - @ is neutralised so a spreadsheet never runs it."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _file_slug(name: Any, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")[:40].strip("-")
    return slug or fallback


def leads_csv(
    client: Any,
    shop_id: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    now: Optional[datetime] = None,
) -> tuple[str, str]:
    """(file name, CSV text) of the shop's leads created in the range (India days, both included)."""
    shop = _shop(client, shop_id, "id, name")
    start_day, end_day = csv_range(date_from, date_to, now)
    start = datetime(start_day.year, start_day.month, start_day.day, tzinfo=IST)
    end = datetime(end_day.year, end_day.month, end_day.day, tzinfo=IST) + timedelta(days=1)
    rows = _fetch_all(
        lambda: client.table(LEADS).select(LEAD_COLUMNS)
        .eq("shop_id", shop_id)
        .gte("created_at", start.isoformat())
        .lt("created_at", end.isoformat())
        .order("created_at", desc=True)
        .order("id", desc=True)
    )
    links = _permalinks(client, shop_id, [str(row.get("post_id") or "") for row in rows])
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(CSV_HEADER)
    for row in rows:
        lead = _lead_payload(row, links)
        writer.writerow(
            [
                _csv_cell(_ist_text(lead["created_at"])),
                _csv_cell(lead["phone_number"]),
                _csv_cell(lead["city"]),
                _csv_cell(lead["post_permalink"]),
                _csv_cell(lead["voucher_code"]),
                _csv_cell(_ist_text(lead["voucher_expires_at"])),
                _csv_cell(lead["whatsapp_status"]),
                _csv_cell(_ist_text(lead["opted_out_at"])),
            ]
        )
    today = (now or _utc_now()).astimezone(IST).date().isoformat()
    filename = f"instagram-leads-{_file_slug(shop.get('name'), shop_id[:8])}-{today}.csv"
    return filename, buf.getvalue()


@router.get("/leads")
def instagram_leads(shop_id: str, page: str = Query(default="1")):
    return list_leads(get_supabase_admin_client(), _clean_uuid(shop_id, "shop"), _page(page))


@router.get("/leads.csv")
def instagram_leads_csv(
    shop_id: str,
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
):
    filename, text = leads_csv(get_supabase_admin_client(), _clean_uuid(shop_id, "shop"), date_from, date_to)
    return Response(
        content="﻿" + text,  # BOM: Excel opens it as UTF-8
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    )
