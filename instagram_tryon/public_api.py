"""Public endpoints for the customer try-on page /t/<code> (the page lives in the web app repo).

No login: the 8-character session code is the only key. Every error is
{"detail": "<friendly text the page can show>", "error_code": "<short code>"}.

  GET  /ig-tryon/session/{code}         what the page shows (opens the session the first time);
                                        piece_image_url = the picked picture of the piece,
                                        model_image_url = the AI model image or null (usually
                                        null: it is off by default); both only when ready
  POST /ig-tryon/session/{code}/city    {"city": "..."} -> {"allowed": true|false, ...}
  POST /ig-tryon/session/{code}/submit  multipart: selfie, phone, consent, consent_text -> 202
  GET  /ig-tryon/session/{code}/status  {"status": ..., "error": short code | null}

Never returned: tokens, the commenter's id or username, phone numbers, other sessions.
At most RATE_LIMIT requests per minute per IP across these endpoints (in memory, one instance).

SELFIE RULES: the upload is parsed in memory only (Starlette's default parser would move a file
over 1 MB to a temporary file on disk), is never stored or logged, and is handed to the background
job (tryon_job), which drops it when done.

Must not import whatsapp_state or whatsapp_watcher (the retired bot).
"""
from __future__ import annotations

import io
import re
import secrets
import threading
import time
import unicodedata
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncGenerator, Optional

import anyio.to_thread
from cachetools import TTLCache
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

import attempt_log
import tryon_credits
from config import get_settings
from instagram_tryon import sessions, tryon_job
from instagram_tryon.whatsapp import mask_phone
from supabase_client import get_supabase_admin_client, retry_once

LOG = "[ig_tryon]"
IST = timezone(timedelta(hours=5, minutes=30))  # Asia/Kolkata (no daylight saving)

SESSION_TTL = timedelta(days=7)
SIGNED_URL_SECONDS = 30 * 60
POSTS_BUCKET = tryon_job.POSTS_BUCKET
LOGO_BUCKET = "shop-logos"

MAX_TRYONS_PER_PHONE_PER_DAY = 3
MAX_SELFIE_BYTES = 10 * 1024 * 1024
MAX_BODY_BYTES = MAX_SELFIE_BYTES + 256 * 1024  # the selfie plus the small text fields
MAX_SELFIE_EDGE = 1536
MAX_SELFIE_PIXELS = 40_000_000
SELFIE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
MAX_CONSENT_TEXT = 2000
MAX_CITY = 80
VOUCHER_ATTEMPTS = 5
DEFAULT_VOUCHER_DAYS = 7

RATE_LIMIT = 30
RATE_WINDOW_SECONDS = 60.0

# Statuses from which a try-on may be submitted ('failed' only after "no credits": nothing was
# charged then, so trying again later is safe).
_OPEN_STATUSES = frozenset({"dm_sent", "opened", "outside_city", "selfie_taken", "number_given"})


class PublicError(HTTPException):
    """main.py's HTTPException handler adds "error_code" beside "detail"."""

    def __init__(self, status_code: int, error_code: str, detail: str, headers: Optional[dict] = None) -> None:
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.error_code = error_code


def _err(status_code: int, error_code: str, detail: str):
    return lambda: PublicError(status_code, error_code, detail)


NOT_FOUND = _err(404, "not_found", "This link is not valid. Please check the link in your Instagram DM.")
EXPIRED = _err(410, "expired", "This link has expired")
CITY_REQUIRED = _err(400, "city_required", "Please choose your city first.")
OUTSIDE_CITY = _err(403, "outside_city", "Try-on isn't available in your city yet. You're welcome to visit our store!")
PREPARING = _err(409, "preparing", "This piece is still being prepared. Please try again in a minute.")
PIECE_UNAVAILABLE = _err(409, "piece_unavailable", "Try-on isn't available for this piece. Please visit the store.")
ALREADY_SENT = _err(409, "already_sent", "You've already tried on this piece. Please check your WhatsApp.")
ALREADY_GENERATING = _err(409, "already_generating", "Your try-on is already being made. It will arrive on WhatsApp shortly.")
ALREADY_USED = _err(409, "already_used", "This link has already been used. Comment on the post again to get a new link.")
CONSENT_REQUIRED = _err(400, "consent_required", "Please tick the box to agree before we make your try-on.")
INVALID_PHONE = _err(400, "invalid_phone", "Please enter a valid 10-digit Indian mobile number.")
DAILY_LIMIT = _err(
    429, "daily_limit", f"You've reached today's limit of {MAX_TRYONS_PER_PHONE_PER_DAY} try-ons. Please try again tomorrow."
)
SELFIE_REQUIRED = _err(400, "selfie_required", "Please take or choose a selfie first.")
SELFIE_TYPE = _err(415, "selfie_type", "Please use a JPG, PNG or WebP photo.")
SELFIE_TOO_LARGE = _err(413, "selfie_too_large", "This photo is too large. Please use a photo under 10 MB.")
SELFIE_UNREADABLE = _err(400, "selfie_unreadable", "We couldn't read this photo. Please try another one.")
BAD_UPLOAD = _err(400, "bad_request", "Something went wrong with the upload. Please try again.")
UNAVAILABLE = _err(503, "unavailable", "Try-on isn't available right now. Please visit the store.")
FAILED = _err(500, "failed", "Something went wrong. Please visit the store.")


# ---------------------------------------------------------------- rate limit

_hits: TTLCache = TTLCache(maxsize=50_000, ttl=RATE_WINDOW_SECONDS * 2)
_hits_lock = threading.Lock()


def reset_rate_limit() -> None:
    """For tests."""
    with _hits_lock:
        _hits.clear()


def client_ip(request: Request) -> str:
    # Render's proxy puts the customer's address first in X-Forwarded-For.
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else "unknown"


def rate_limit(request: Request) -> None:
    ip = client_ip(request)
    now = time.monotonic()
    with _hits_lock:
        hits = _hits.get(ip) or deque()
        while hits and now - hits[0] >= RATE_WINDOW_SECONDS:
            hits.popleft()
        if len(hits) >= RATE_LIMIT:
            _hits[ip] = hits
            raise PublicError(
                429,
                "rate_limited",
                "Too many requests. Please wait a minute and try again.",
                headers={"Retry-After": str(int(RATE_WINDOW_SECONDS))},
            )
        hits.append(now)
        _hits[ip] = hits


router = APIRouter(prefix="/ig-tryon", tags=["Instagram try-on (public)"], dependencies=[Depends(rate_limit)])


# ---------------------------------------------------------------- small helpers

def _rows(result: Any) -> list[dict]:
    data = getattr(result, "data", None)
    return data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _parse_time(value: Any) -> Optional[datetime]:
    return tryon_job._parse_time(value) if value else None


def _city_key(value: Any) -> str:
    return " ".join(_clean(value).casefold().split())


def allowed_city(city: Any, allowed: Any) -> Optional[str]:
    """The shop's own spelling of the city if it is allowed (case and spaces ignored), else None.
    "Other" is never allowed."""
    key = _city_key(city)
    if not key or key == "other":
        return None
    for name in allowed or []:
        if _city_key(name) == key:
            return _clean(name)
    return None


def normalize_phone(raw: Any) -> Optional[str]:
    """Indian mobile -> '91XXXXXXXXXX', or None. Accepts 10 digits starting 6-9, optionally with
    +91, 91 or 0 in front; spaces, dashes and brackets are ignored."""
    text = _clean(raw)
    # One optional "+" at the start (an opening bracket or spaces may come first).
    if not text or not re.fullmatch(r"[\s(]*\+?[\d\s\-().]+", text):
        return None
    digits = re.sub(r"\D", "", text)
    if "+" in text:
        local = digits[2:] if len(digits) == 12 and digits.startswith("91") else ""
    elif len(digits) == 10:
        local = digits
    elif len(digits) == 12 and digits.startswith("91"):
        local = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        local = digits[1:]
    else:
        local = ""
    if len(local) != 10 or local[0] not in "6789":
        return None
    return f"91{local}"


def voucher_prefix(shop_name: Any) -> str:
    """Two uppercase letters from the shop name: the initials of the first two words, else its
    first two letters, padded with X ("Shree Jewels" -> "SJ", "Tanishq" -> "TA")."""
    ascii_name = unicodedata.normalize("NFKD", _clean(shop_name)).encode("ascii", "ignore").decode("ascii")
    words = [re.sub(r"[^A-Za-z]", "", word) for word in ascii_name.split()]
    words = [word for word in words if word]
    if len(words) >= 2:
        letters = words[0][0] + words[1][0]
    else:
        letters = (words[0] if words else "")[:2]
    return (letters.upper() + "XX")[:2]


def new_voucher_code(shop_name: Any) -> str:
    return f"{voucher_prefix(shop_name)}-{secrets.randbelow(10_000):04d}"


def voucher_terms(post: Optional[dict], shop: dict) -> tuple[Optional[str], int]:
    """(text, valid days): the post's own values when set, else the shop's. A post whose offer the
    shop left empty in the shop app stores "" (not null): that means no offer, no shop fallback."""
    post = post or {}
    own = post.get("voucher_text")
    text = (_clean(own) if own is not None else _clean(shop.get("ig_voucher_text"))) or None
    days = post.get("voucher_valid_days")
    if days is None:
        days = shop.get("ig_voucher_valid_days")
    try:
        days = max(0, int(days))
    except (TypeError, ValueError):
        days = DEFAULT_VOUCHER_DAYS
    return text, days


def voucher_expiry(days: int, now: Optional[datetime] = None) -> datetime:
    """End of the day (India time) `days` days from now."""
    today = (now or _utc_now()).astimezone(IST).date()
    end = datetime(today.year, today.month, today.day, 23, 59, 59, tzinfo=IST) + timedelta(days=days)
    return end.astimezone(timezone.utc)


def _today_start_utc(now: Optional[datetime] = None) -> str:
    start = (now or _utc_now()).astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).isoformat()


def post_status(post: Optional[dict]) -> str:
    status = _clean((post or {}).get("status"))
    if status in ("pending", "preparing"):
        return "preparing"
    if status == "ready":
        return "ready"
    return "failed"  # failed, or no post at all


def _extract_signed_url(signed: Any) -> Optional[str]:
    if isinstance(signed, dict):
        nested = signed.get("data") if isinstance(signed.get("data"), dict) else {}
        for source in (signed, nested):
            for key in ("signedURL", "signedUrl", "signed_url"):
                if source.get(key):
                    return str(source[key])
    return None


def signed_url(client: Any, bucket: str, path: Any, seconds: int = SIGNED_URL_SECONDS) -> Optional[str]:
    path = _clean(path)
    if not path:
        return None
    try:
        url = _extract_signed_url(client.storage.from_(bucket).create_signed_url(path, seconds))
    except Exception as exc:
        print(f"{LOG} signed URL failed bucket={bucket} ({type(exc).__name__})", flush=True)
        return None
    if url and url.startswith("/"):
        url = f"{get_settings().SUPABASE_URL.rstrip('/')}{url}"
    return url


# ---------------------------------------------------------------- loading a session

def _load(client: Any, code: str) -> dict:
    """{"session", "shop", "post"}: 404 for an unknown code, 410 when older than 7 days."""
    found = sessions.get_session_by_code(code, client)
    if not found or not found.get("shop"):
        raise NOT_FOUND()
    created = _parse_time(found["session"].get("created_at"))
    if created is not None and _utc_now() - created > SESSION_TTL:
        raise EXPIRED()
    return found


def _used_error(session: dict) -> Optional[PublicError]:
    status = session.get("status")
    if status == "sent":
        return ALREADY_SENT()
    if status == "generating":
        return ALREADY_GENERATING()
    if status in _OPEN_STATUSES or (status == "failed" and session.get("error") == tryon_job.NO_CREDITS):
        return None
    return ALREADY_USED()


def _session_payload(client: Any, found: dict) -> dict:
    session, shop, post = found["session"], found["shop"], found.get("post")
    state = post_status(post)
    created = _parse_time(session.get("created_at"))
    voucher_text, _days = voucher_terms(post, shop)
    return {
        "shop_name": shop.get("name"),
        "shop_logo_url": signed_url(client, LOGO_BUCKET, shop.get("logo_path")),
        "allowed_cities": list(shop.get("ig_allowed_cities") or []),
        "piece_type": (post or {}).get("piece_type") or "unknown",
        "post_status": state,
        "model_image_url": signed_url(client, POSTS_BUCKET, post.get("model_image_path")) if state == "ready" else None,
        "piece_image_url": signed_url(client, POSTS_BUCKET, post.get("source_frame_path")) if state == "ready" else None,
        "store_address": shop.get("store_address"),
        "store_maps_url": shop.get("store_maps_url"),
        "voucher_text": voucher_text,
        "city": session.get("city"),
        "status": session.get("status"),
        "error": tryon_job.public_error(session.get("error")),
        "tryon_sent": session.get("status") == "sent",
        "expires_at": (created + SESSION_TTL).isoformat() if created else None,
    }


# ---------------------------------------------------------------- a) the session

@router.get("/session/{code}")
def get_session(code: str):
    client = get_supabase_admin_client()
    found = _load(client, code)
    session = found["session"]
    now = _utc_now().isoformat()

    if session.get("status") == "dm_sent":
        payload = {"status": "opened"}
        if not session.get("opened_at"):
            payload["opened_at"] = now
        rows = _rows(
            retry_once(
                lambda: client.table(sessions.TABLE).update(payload).eq("id", session["id"]).eq("status", "dm_sent").execute()
            )
        )
        if rows:
            session.update(payload)
    elif not session.get("opened_at"):
        retry_once(
            lambda: client.table(sessions.TABLE).update({"opened_at": now}).eq("id", session["id"]).is_("opened_at", "null").execute()
        )
        session["opened_at"] = now

    if tryon_job.expire_if_stuck(client, session):
        session.update(status="failed", error=tryon_job.TIMEOUT)
    return _session_payload(client, found)


# ---------------------------------------------------------------- b) the city

class CityBody(BaseModel):
    city: Optional[str] = None


@router.post("/session/{code}/city")
def set_city(code: str, body: CityBody):
    client = get_supabase_admin_client()
    found = _load(client, code)
    session, shop = found["session"], found["shop"]
    if session.get("status") in ("generating", "sent"):
        raise _used_error(session)

    typed = _clean(body.city)[:MAX_CITY]
    if not typed:
        raise CITY_REQUIRED()
    match = allowed_city(typed, shop.get("ig_allowed_cities"))
    payload: dict[str, Any] = {"city": match or typed}
    status = session.get("status")
    if not match:
        if status in _OPEN_STATUSES:
            payload["status"] = "outside_city"
    elif status in ("dm_sent", "outside_city"):
        payload["status"] = "opened"
        if not session.get("opened_at"):
            payload["opened_at"] = _utc_now().isoformat()
    retry_once(lambda: client.table(sessions.TABLE).update(payload).eq("id", session["id"]).execute())

    if not match:
        return {"allowed": False, "store_address": shop.get("store_address"), "store_maps_url": shop.get("store_maps_url")}
    return {"allowed": True}


# ---------------------------------------------------------------- c) the try-on

class _InMemoryMultiPartParser(MultiPartParser):
    # Far above MAX_BODY_BYTES (the stream is cut off there), so the upload never rolls over to
    # a temporary file on disk.
    spool_max_size = MAX_BODY_BYTES * 4


async def _capped(stream: AsyncGenerator[bytes, None]) -> AsyncGenerator[bytes, None]:
    total = 0
    async for chunk in stream:
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise SELFIE_TOO_LARGE()
        yield chunk


async def _read_form(request: Request) -> dict:
    """{"selfie": (bytes, content type) | None, "phone", "consent", "consent_text"}, in memory."""
    if not (request.headers.get("content-type") or "").lower().startswith("multipart/form-data"):
        raise BAD_UPLOAD()
    length = request.headers.get("content-length") or ""
    if length.isdigit() and int(length) > MAX_BODY_BYTES:
        raise SELFIE_TOO_LARGE()
    parser = _InMemoryMultiPartParser(
        request.headers, _capped(request.stream()), max_files=1, max_fields=10, max_part_size=64 * 1024
    )
    try:
        form = await parser.parse()
    except MultiPartException:
        raise BAD_UPLOAD() from None
    except (KeyError, ValueError):
        raise BAD_UPLOAD() from None

    out: dict[str, Any] = {"selfie": None}
    try:
        for name in ("phone", "consent", "consent_text"):
            value = form.get(name)
            out[name] = value if isinstance(value, str) else ""
        upload = form.get("selfie")
        if isinstance(upload, UploadFile):
            data = await upload.read()
            if data:
                content_type = (upload.content_type or "").split(";")[0].strip().lower()
                out["selfie"] = (data, content_type)
            data = None
    finally:
        await form.close()
    return out


def prepare_selfie(data: bytes) -> tuple[bytes, str]:
    """Decoded, turned upright, at most 1536 px on the long side, re-encoded as JPEG. In memory
    only (no EXIF, so no location data, goes any further)."""
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(data)) as opened:
            if opened.width * opened.height > MAX_SELFIE_PIXELS:
                raise SELFIE_TOO_LARGE()
            opened.load()
            image = ImageOps.exif_transpose(opened).convert("RGB")
        image.thumbnail((MAX_SELFIE_EDGE, MAX_SELFIE_EDGE), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=90)
        return buf.getvalue(), "image/jpeg"
    except PublicError:
        raise
    except Exception:
        raise SELFIE_UNREADABLE() from None


def _check_ready_for_submit(client: Any, found: dict) -> None:
    session, shop, post = found["session"], found["shop"], found.get("post")
    if not _clean(session.get("city")):
        raise CITY_REQUIRED()
    if session.get("status") == "outside_city" or not allowed_city(session.get("city"), shop.get("ig_allowed_cities")):
        raise OUTSIDE_CITY()
    state = post_status(post)
    if state == "preparing":
        raise PREPARING()
    if state != "ready" or not _clean(post.get("source_frame_path")):
        raise PIECE_UNAVAILABLE()
    used = _used_error(session)
    if used:
        raise used
    lead = _rows(
        retry_once(lambda: client.table("tryon_leads").select("id").eq("session_id", session["id"]).limit(1).execute())
    )
    if lead:
        raise ALREADY_USED()
    shop_row = _rows(retry_once(lambda: client.table("shops").select("*").eq("id", shop["id"]).limit(1).execute()))
    if shop_row and shop_row[0].get("is_suspended"):
        raise UNAVAILABLE()


def limit_exempt_phones(raw: Any = None) -> frozenset[str]:
    """TRYON_LIMIT_EXEMPT_PHONES: comma-separated numbers, each normalised like a stored lead
    phone ('91XXXXXXXXXX'), so '+919099282473', '919099282473' and '9099282473' all match.
    Spaces trimmed; empty or unreadable entries ignored."""
    text = get_settings().TRYON_LIMIT_EXEMPT_PHONES if raw is None else raw
    numbers = (normalize_phone(entry) for entry in str(text or "").split(",") if entry.strip())
    return frozenset(number for number in numbers if number)


def _check_phone_limit(client: Any, shop_id: str, phone: str) -> None:
    """At most MAX_TRYONS_PER_PHONE_PER_DAY try-ons per phone per shop per India day. Not counted:
    leads whose WhatsApp delivery failed, and leads whose session ended 'failed' (refunded).
    Numbers in TRYON_LIMIT_EXEMPT_PHONES skip this check (credits are still charged)."""
    if phone in limit_exempt_phones():
        print(f"{LOG} per-phone daily limit skipped for {mask_phone(phone)} (exempt number)", flush=True)
        return
    leads = _rows(
        retry_once(
            lambda: client.table("tryon_leads")
            .select("id, session_id, whatsapp_status")
            .eq("shop_id", shop_id)
            .eq("phone_number", phone)
            .gte("consented_at", _today_start_utc())
            .execute()
        )
    )
    # Filtered here, not in the query: "whatsapp_status != 'failed'" in SQL would also drop the
    # NULLs (no status yet), which must count.
    counted = [lead for lead in leads if _clean(lead.get("whatsapp_status")).lower() != "failed"]
    if len(counted) < MAX_TRYONS_PER_PHONE_PER_DAY:
        return
    session_ids = sorted({str(lead["session_id"]) for lead in counted if lead.get("session_id")})
    failed: set[str] = set()
    if session_ids:
        failed = {
            str(row.get("id"))
            for row in _rows(
                retry_once(
                    lambda: client.table(sessions.TABLE)
                    .select("id")
                    .in_("id", session_ids)
                    .eq("status", "failed")
                    .execute()
                )
            )
        }
    counted = [lead for lead in counted if str(lead.get("session_id") or "") not in failed]
    if len(counted) >= MAX_TRYONS_PER_PHONE_PER_DAY:
        raise DAILY_LIMIT()


def _is_unique_violation(exc: BaseException, column: str) -> bool:
    text = str(exc)
    return column in text and ("23505" in text or "duplicate" in text.lower())


def _create_lead(client: Any, found: dict, *, phone: str, consent_text: str) -> dict:
    """The tryon_leads row (with a voucher only when a voucher text exists). Raises ALREADY_*
    when another submit for this session got there first (session_id is unique)."""
    session, shop, post = found["session"], found["shop"], found.get("post") or {}
    now = _utc_now()
    row: dict[str, Any] = {
        "shop_id": shop["id"],
        "session_id": session["id"],
        "post_id": post.get("id"),
        "phone_number": phone,
        "city": session.get("city"),
        "consent_text": consent_text,
        "consented_at": now.isoformat(),
    }
    voucher_text, days = voucher_terms(post, shop)
    if voucher_text:
        row["voucher_expires_at"] = voucher_expiry(days, now).isoformat()
    for _ in range(VOUCHER_ATTEMPTS):
        if voucher_text:
            row["voucher_code"] = new_voucher_code(shop.get("name"))
        try:
            rows = _rows(client.table("tryon_leads").insert(row).execute())
            return rows[0] if rows else dict(row)
        except Exception as exc:
            if _is_unique_violation(exc, "session_id"):
                raise ALREADY_GENERATING() from None
            if voucher_text and _is_unique_violation(exc, "voucher_code"):
                continue
            raise
    raise RuntimeError("no free voucher code after several tries")


def _start_tryon(client: Any, found: dict, *, phone: str, consent_text: str, user_agent: Optional[str]) -> tuple:
    """Charge, lead, 'generating'. Returns (lead, credits_charged, attempt, prompt). Runs in a thread."""
    session, shop, post = found["session"], found["shop"], found["post"]
    session_id, shop_id = str(session["id"]), str(shop["id"])
    prompt = tryon_job.tryon_prompt(post.get("piece_type"))
    attempt = attempt_log.begin(
        tryon_job.ATTEMPT_TYPE,
        tryon_job.ENDPOINT,
        shop_id=shop_id,
        user_agent=user_agent,
        model_id=tryon_job.MODEL_ID,
        image_size=tryon_job.IMAGE_SIZE,
        prompt_text=prompt,
    )

    # 1. Charge (keyed by the session id: a repeated or parallel submit is never charged twice).
    attempt.set_step("credits")
    try:
        credits = tryon_credits.charge(
            client, shop_id=shop_id, charge_key=session_id, amount=get_settings().CREDITS_PER_IMAGE
        )
    except HTTPException as exc:
        if exc.status_code == 402:
            retry_once(
                lambda: client.table(sessions.TABLE)
                .update({"status": "failed", "error": tryon_job.NO_CREDITS})
                .eq("id", session_id)
                .execute()
            )
            attempt.fail("credits", user_message=tryon_credits.INSUFFICIENT_CREDITS_DETAIL, http_status=402)
            print(f"{LOG} session={session_id} shop={shop_id}: not enough credits", flush=True)
            raise UNAVAILABLE() from None
        refunded = _fail_session(client, session_id, shop_id, tryon_job.CHARGE_FAILED, None)
        attempt.fail("credits", error=exc, http_status=500, credits_refunded=refunded)
        raise FAILED() from None
    attempt.update(credits_charged=credits)

    # 2. Lead (+ voucher).
    attempt.set_step("db_save")
    try:
        lead = _create_lead(client, found, phone=phone, consent_text=consent_text)
    except PublicError:
        # Another submit for this session won: its charge is this same charge, so no refund.
        attempt.fail("validation", user_message="Another submit for this session is already running", http_status=409)
        raise
    except Exception as exc:
        refunded = _fail_session(client, session_id, shop_id, tryon_job.INTERNAL, credits)
        attempt.fail("db_save", error=exc, http_status=500, credits_refunded=refunded)
        raise FAILED() from None

    # 3. 'generating' (what the page polls for).
    try:
        retry_once(
            lambda: client.table(sessions.TABLE)
            .update({"status": "generating", "error": None, "completed_at": None})
            .eq("id", session_id)
            .execute()
        )
    except Exception as exc:
        refunded = _fail_session(client, session_id, shop_id, tryon_job.INTERNAL, credits)
        attempt.fail("db_save", error=exc, http_status=500, credits_refunded=refunded)
        raise FAILED() from None
    attempt.set_step("ai_call")
    return lead, credits, attempt, prompt


def _fail_session(client: Any, session_id: str, shop_id: str, error: str, credits: Optional[int]) -> Optional[int]:
    """Before the job started: session 'failed' (best effort) + one refund."""
    try:
        retry_once(
            lambda: client.table(sessions.TABLE)
            .update({"status": "failed", "error": error, "completed_at": _utc_now().isoformat()})
            .eq("id", session_id)
            .execute()
        )
    except Exception as exc:
        print(f"{LOG} session={session_id}: could not mark failed ({type(exc).__name__})", flush=True)
    if credits == 0:
        return 0
    return tryon_credits.refund(client, shop_id=shop_id, charge_key=session_id)


@router.post("/session/{code}/submit", status_code=202)
async def submit_tryon(code: str, request: Request, background_tasks: BackgroundTasks):
    client = get_supabase_admin_client()
    found = await anyio.to_thread.run_sync(_load, client, code)
    await anyio.to_thread.run_sync(_check_ready_for_submit, client, found)

    form = await _read_form(request)
    selfie: Optional[bytes] = None
    try:
        if _clean(form.get("consent")).lower() != "true" or not _clean(form.get("consent_text")):
            raise CONSENT_REQUIRED()
        consent_text = _clean(form.get("consent_text"))[:MAX_CONSENT_TEXT]

        phone = normalize_phone(form.get("phone"))
        if not phone:
            raise INVALID_PHONE()
        shop_id = str(found["shop"]["id"])
        await anyio.to_thread.run_sync(_check_phone_limit, client, shop_id, phone)

        upload = form.get("selfie")
        if not upload:
            raise SELFIE_REQUIRED()
        raw, content_type = upload
        form["selfie"] = upload = None
        if content_type not in SELFIE_TYPES:
            raise SELFIE_TYPE()
        if len(raw) > MAX_SELFIE_BYTES:
            raise SELFIE_TOO_LARGE()
        selfie, selfie_mime = await anyio.to_thread.run_sync(prepare_selfie, raw)
        raw = None

        lead, credits, attempt, prompt = await anyio.to_thread.run_sync(
            lambda: _start_tryon(client, found, phone=phone, consent_text=consent_text, user_agent=request.headers.get("user-agent"))
        )
        job = tryon_job.TryonJob(
            session_id=str(found["session"]["id"]),
            shop_id=shop_id,
            shop_name=_clean(found["shop"].get("name")),
            lead_id=str(lead.get("id")),
            phone=phone,
            source_frame_path=_clean(found["post"].get("source_frame_path")),
            prompt=prompt,
            credits_charged=credits,
            attempt=attempt,
            selfie=selfie,
            selfie_mime=selfie_mime,
        )
        background_tasks.add_task(tryon_job.run, job)
        print(
            f"{LOG} try-on started session={job.session_id} shop={shop_id} to={mask_phone(phone)} "
            f"credits={credits}",
            flush=True,
        )
        return {"status": "generating"}
    finally:
        # The job holds the only reference now (and drops it when done).
        form.clear()
        selfie = None
        raw = None  # noqa: F841


# ---------------------------------------------------------------- d) polling

@router.get("/session/{code}/status")
def get_status(code: str):
    client = get_supabase_admin_client()
    session = _load(client, code)["session"]
    if tryon_job.expire_if_stuck(client, session):
        session.update(status="failed", error=tryon_job.TIMEOUT)
    return {"status": session.get("status"), "error": tryon_job.public_error(session.get("error"))}
