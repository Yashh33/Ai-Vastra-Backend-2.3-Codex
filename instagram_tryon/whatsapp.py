"""WhatsApp side of Instagram try-on: send the try-on result template, and answer what customers
send back (template quick replies, STOP, DELETE, anything else) plus delivery status updates.

Never logs a full phone number (only ****1234) or any token. Never downloads customer media.
Must not import whatsapp_state or whatsapp_watcher (the retired bot).
"""
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from cachetools import TTLCache

import whatsapp_transport
from config import get_settings
from instagram_tryon.whatsapp_parser import parse_tryon_webhook
from supabase_client import get_supabase_admin_client, retry_once

LOG = "[ig_tryon]"
IST = timezone(timedelta(hours=5, minutes=30))

SHOW_DETAILS_PREFIX = "SHOW_DETAILS:"
TRY_ANOTHER_PREFIX = "TRY_ANOTHER:"

HELP_TEXT = (
    "This number sends the try-on images you request from shops on Instagram. "
    "Reply STOP to stop offers or DELETE to delete your data."
)
STOP_REPLY = "You won't receive offers from us anymore."
DELETE_REPLY = "We've received your request. Your data will be deleted within 7 days."

# A later status never moves a lead back (statuses can arrive out of order).
_STATUS_RANK = {"sent": 1, "delivered": 2, "read": 3}

# Meta may deliver the same message twice: answer each message id once.
_seen_message_ids: TTLCache = TTLCache(maxsize=5000, ttl=24 * 3600)
# The help reply goes to a number at most once per 10 minutes (no reply loops with auto-replies).
HELP_COOLDOWN_SECONDS = 10 * 60
_help_sent_to: TTLCache = TTLCache(maxsize=5000, ttl=HELP_COOLDOWN_SECONDS)
_cache_lock = threading.Lock()


class TryonWhatsAppError(Exception):
    pass


def reset_caches() -> None:
    """For tests."""
    with _cache_lock:
        _seen_message_ids.clear()
        _help_sent_to.clear()


# ---------------------------------------------------------------- phone helpers

def _digits(phone: Any) -> str:
    return re.sub(r"\D", "", str(phone or ""))


def mask_phone(phone: Any) -> str:
    digits = _digits(phone)
    return f"****{digits[-4:]}" if digits else "****"


def _phone_variants(phone: Any) -> list[str]:
    """tryon_leads.phone_number may be stored with or without a leading +."""
    digits = _digits(phone)
    return [digits, f"+{digits}"] if digits else []


def _same_phone(a: Any, b: Any) -> bool:
    da, db = _digits(a), _digits(b)
    if not da or not db:
        return False
    if da == db:
        return True
    short, long_ = sorted((da, db), key=len)
    return len(short) >= 10 and long_.endswith(short)  # one saved without the country code


# ---------------------------------------------------------------- sending

def _error_summary(response: Any) -> str:
    try:
        error = (response.json() or {}).get("error") or {}
        return f"code={error.get('code')} message={str(error.get('message') or '')[:200]}"
    except Exception:
        return "unreadable error body"


def _post_message(payload: dict) -> str:
    """POST one message to the Cloud API; returns its message id. Raises TryonWhatsAppError."""
    settings = get_settings()
    url = f"{whatsapp_transport.GRAPH_BASE}/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
    where = f"to={mask_phone(payload.get('to'))} type={payload.get('type')}"
    try:
        response = whatsapp_transport._client.post(url, headers=whatsapp_transport._auth_headers(), json=payload)
    except Exception as exc:
        raise TryonWhatsAppError(f"send {where} raised {type(exc).__name__}") from None

    if response.status_code != 200:
        raise TryonWhatsAppError(f"send {where} failed status={response.status_code} {_error_summary(response)}")

    try:
        messages = (response.json() or {}).get("messages") or []
        return str(messages[0].get("id") or "") if messages else ""
    except Exception:
        return ""


def send_text_reply(to_phone: str, body: str) -> Optional[str]:
    """Plain text reply. Never raises; returns the message id, or None if it failed."""
    payload = {
        "messaging_product": "whatsapp",
        "to": _digits(to_phone),
        "type": "text",
        "text": {"body": body},
    }
    try:
        return _post_message(payload)
    except Exception as exc:
        print(f"{LOG} reply failed error={exc}")
        return None


def _template_text(value: Any, fallback: str) -> str:
    # Template text parameters may not contain new lines, tabs or runs of spaces.
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text or fallback


def send_tryon_result(to_phone: str, image_bytes: bytes, mime_type: str, shop_name: str, lead_id: str) -> str:
    """Upload the try-on image and send it with the approved template. Returns the WhatsApp
    message id and saves it on tryon_leads.whatsapp_message_id.

    Raises whatsapp_transport.WhatsAppTransportError (upload) or TryonWhatsAppError (send):
    then nothing was sent. A failure to save the id is only logged: the message did go out."""
    settings = get_settings()
    media_id = whatsapp_transport.upload_media(image_bytes, mime_type)

    payload = {
        "messaging_product": "whatsapp",
        "to": _digits(to_phone),
        "type": "template",
        "template": {
            "name": settings.WHATSAPP_TRYON_TEMPLATE_NAME,
            "language": {"code": settings.WHATSAPP_TRYON_TEMPLATE_LANG},
            "components": [
                {"type": "header", "parameters": [{"type": "image", "image": {"id": media_id}}]},
                {"type": "body", "parameters": [{"type": "text", "text": _template_text(shop_name, "our store")}]},
                {
                    "type": "button",
                    "sub_type": "quick_reply",
                    "index": "0",
                    "parameters": [{"type": "payload", "payload": f"{SHOW_DETAILS_PREFIX}{lead_id}"}],
                },
                {
                    "type": "button",
                    "sub_type": "quick_reply",
                    "index": "1",
                    "parameters": [{"type": "payload", "payload": f"{TRY_ANOTHER_PREFIX}{lead_id}"}],
                },
            ],
        },
    }
    message_id = _post_message(payload)
    print(f"{LOG} try-on result sent to={mask_phone(to_phone)} lead={lead_id} message={message_id or '?'}")

    if message_id:
        try:
            db = get_supabase_admin_client()
            retry_once(
                lambda: db.table("tryon_leads").update({"whatsapp_message_id": message_id}).eq("id", lead_id).execute()
            )
        except Exception as exc:
            print(f"{LOG} could not save message id lead={lead_id} error={type(exc).__name__}: {exc}")
    else:
        print(f"{LOG} send succeeded but no message id came back lead={lead_id}")
    return message_id


# ---------------------------------------------------------------- reading data

def _first(result: Any) -> Optional[dict]:
    rows = getattr(result, "data", None) or []
    return rows[0] if rows else None


def _load_lead(lead_id: str, from_phone: str) -> Optional[dict]:
    try:
        uuid.UUID(str(lead_id))
    except ValueError:
        print(f"{LOG} button with a bad lead id from={mask_phone(from_phone)}")
        return None

    db = get_supabase_admin_client()
    lead = _first(
        retry_once(
            lambda: db.table("tryon_leads")
            .select("id, shop_id, post_id, phone_number, voucher_code, voucher_expires_at")
            .eq("id", lead_id)
            .limit(1)
            .execute()
        )
    )
    if not lead:
        print(f"{LOG} lead not found lead={lead_id} from={mask_phone(from_phone)}")
        return None
    if not _same_phone(lead.get("phone_number"), from_phone):
        print(f"{LOG} lead belongs to another number lead={lead_id} from={mask_phone(from_phone)}")
        return None
    return lead


def _load_shop(shop_id: Any) -> dict:
    db = get_supabase_admin_client()
    shop = _first(
        retry_once(
            lambda: db.table("shops")
            .select("id, name, ig_voucher_text, store_address, store_maps_url")
            .eq("id", shop_id)
            .limit(1)
            .execute()
        )
    )
    return shop or {}


def _load_post(post_id: Any) -> dict:
    if not post_id:
        return {}
    db = get_supabase_admin_client()
    post = _first(
        retry_once(
            lambda: db.table("instagram_posts").select("id, voucher_text").eq("id", post_id).limit(1).execute()
        )
    )
    return post or {}


def _clean(value: Any) -> str:
    return str(value or "").strip()


def format_valid_till(value: Any) -> str:
    """'2026-12-20T18:29:00+00:00' -> '20 Dec' (India time). Empty if missing or unreadable."""
    if not value:
        return ""
    try:
        when = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    when = when.astimezone(IST)
    return f"{when.day} {when.strftime('%b')}"


def build_details_text(shop: dict, post: dict, lead: dict) -> str:
    """One short plain text message (short lines, so it does not wrap badly):

        <Shop name>
        🎁 <voucher text>
        Code: <voucher code> · Valid till 18 Dec
        📍 Get directions: <store_maps_url>

    No voucher text -> no 🎁 and no Code line. No Maps link -> "📍 <store_address>" instead;
    neither -> no 📍 line. Empty lines are left out."""
    own = post.get("voucher_text")  # "" = the shop chose no offer for this post (no shop fallback)
    voucher_text = _clean(own) if own is not None else _clean(shop.get("ig_voucher_text"))
    lines = [_clean(shop.get("name"))]
    if voucher_text:
        lines.append(f"🎁 {voucher_text}")
        code = _clean(lead.get("voucher_code"))
        valid_till = format_valid_till(lead.get("voucher_expires_at"))
        parts = [f"Code: {code}" if code else "", f"Valid till {valid_till}" if valid_till else ""]
        lines.append(" · ".join(part for part in parts if part))
    maps_url = _clean(shop.get("store_maps_url"))
    address = _clean(shop.get("store_address"))
    if maps_url:
        lines.append(f"📍 Get directions: {maps_url}")
    elif address:
        lines.append(f"📍 {address}")
    return "\n".join(line for line in lines if line)


def build_try_another_text(ig_username: Any) -> str:
    username = _clean(ig_username).lstrip("@")
    if not username:
        return "Comment TRY on any other post on our Instagram to try it on."
    return f"Comment TRY on any other post on our Instagram to try it on 👉 https://instagram.com/{username}"


# ---------------------------------------------------------------- incoming events

def _send_help(from_phone: str) -> None:
    key = _digits(from_phone)
    with _cache_lock:
        if key in _help_sent_to:
            print(f"{LOG} help reply skipped (sent recently) to={mask_phone(from_phone)}")
            return
        _help_sent_to[key] = True
    send_text_reply(from_phone, HELP_TEXT)


def _show_details(from_phone: str, lead_id: str) -> None:
    lead = _load_lead(lead_id, from_phone)
    if not lead:
        _send_help(from_phone)
        return
    text = build_details_text(_load_shop(lead.get("shop_id")), _load_post(lead.get("post_id")), lead)
    if text:
        send_text_reply(from_phone, text)
        print(f"{LOG} details sent lead={lead_id} to={mask_phone(from_phone)}")


def _try_another(from_phone: str, lead_id: str) -> None:
    lead = _load_lead(lead_id, from_phone)
    if not lead:
        _send_help(from_phone)
        return
    db = get_supabase_admin_client()
    account = _first(
        retry_once(
            lambda: db.table("instagram_accounts")
            .select("ig_username")
            .eq("shop_id", lead.get("shop_id"))
            .limit(1)
            .execute()
        )
    )
    send_text_reply(from_phone, build_try_another_text((account or {}).get("ig_username")))
    print(f"{LOG} try-another sent lead={lead_id} to={mask_phone(from_phone)}")


def _opt_out(from_phone: str) -> None:
    variants = _phone_variants(from_phone)
    if not variants:
        return
    db = get_supabase_admin_client()
    now = datetime.now(timezone.utc).isoformat()
    try:
        # Rows already opted out keep their first opt-out time.
        result = retry_once(
            lambda: db.table("tryon_leads")
            .update({"opted_out_at": now})
            .in_("phone_number", variants)
            .is_("opted_out_at", "null")
            .execute()
        )
    except Exception as exc:
        # No confirmation if it was not saved; the line below lets the owner find it.
        print(f"{LOG} STOP NOT SAVED phone={mask_phone(from_phone)} error={type(exc).__name__}: {exc}")
        return
    count = len(getattr(result, "data", None) or [])
    print(f"{LOG} STOP opted out phone={mask_phone(from_phone)} leads={count}")
    send_text_reply(from_phone, STOP_REPLY)


def _handle_text(from_phone: str, text: str) -> None:
    word = (text or "").strip().upper()
    if word == "STOP":
        _opt_out(from_phone)
    elif word == "DELETE":
        print(f"{LOG} DATA DELETION REQUEST phone={mask_phone(from_phone)}")
        send_text_reply(from_phone, DELETE_REPLY)
    else:
        _send_help(from_phone)


def _handle_button(from_phone: str, payload: str) -> None:
    payload = (payload or "").strip()
    if payload.startswith(SHOW_DETAILS_PREFIX):
        _show_details(from_phone, payload[len(SHOW_DETAILS_PREFIX):].strip())
    elif payload.startswith(TRY_ANOTHER_PREFIX):
        _try_another(from_phone, payload[len(TRY_ANOTHER_PREFIX):].strip())
    else:
        print(f"{LOG} unknown button payload ignored from={mask_phone(from_phone)}")


def _should_update_status(current: Any, new: str) -> bool:
    if not new or new == current or current == "failed":
        return False
    if new == "failed" or new not in _STATUS_RANK:
        return True
    return _STATUS_RANK[new] > _STATUS_RANK.get(str(current or ""), 0)


def _handle_status(event: dict) -> None:
    message_id = event.get("message_id")
    status = str(event.get("status") or "").strip().lower()
    if not message_id or not status:
        return
    if status == "failed":
        errors = "; ".join(f"{e.get('code')} {e.get('title') or ''}".strip() for e in event.get("errors") or [])
        print(f"{LOG} message failed message={message_id} to={mask_phone(event.get('recipient_id'))} errors={errors}")

    db = get_supabase_admin_client()
    rows = (
        retry_once(
            lambda: db.table("tryon_leads")
            .select("id, whatsapp_status")
            .eq("whatsapp_message_id", message_id)
            .execute()
        ).data
        or []
    )
    for row in rows:
        if not _should_update_status(row.get("whatsapp_status"), status):
            continue
        row_id = row.get("id")
        retry_once(lambda: db.table("tryon_leads").update({"whatsapp_status": status}).eq("id", row_id).execute())


def _first_time(message_id: Any) -> bool:
    if not message_id:
        return True
    with _cache_lock:
        if message_id in _seen_message_ids:
            return False
        _seen_message_ids[message_id] = True
        return True


def handle_event(event: dict) -> None:
    kind = event.get("kind")
    if kind == "status":
        _handle_status(event)  # never replied to
        return

    from_phone = event.get("from_phone")
    if not from_phone or not _first_time(event.get("message_id")):
        return

    if kind == "text":
        _handle_text(from_phone, event.get("text") or "")
    elif kind == "button":
        _handle_button(from_phone, event.get("payload") or "")
    else:
        # Images, audio, etc.: not downloaded, not stored, not answered.
        print(f"{LOG} ignored incoming {event.get('type')} message from={mask_phone(from_phone)}")


def handle_webhook_body(body: Any) -> None:
    """Entry point from POST /webhook/whatsapp (background task). Never raises."""
    try:
        events = parse_tryon_webhook(body)
    except Exception as exc:
        print(f"{LOG} could not read webhook body error={type(exc).__name__}")
        return

    for event in events:
        try:
            handle_event(event)
        except Exception as exc:
            print(f"{LOG} event failed kind={event.get('kind')} error={type(exc).__name__}: {exc}")
