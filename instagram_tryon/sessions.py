"""Try-on sessions (public.ig_tryon_sessions): the short code in the DM link, and reading a
session with its shop and post for the public try-on page (next step).

Never returns a token: instagram_accounts is not read here at all.
Must not import whatsapp_state or whatsapp_watcher (the retired bot).
"""
from __future__ import annotations

import re
import secrets
import string
from typing import Any, Optional

from supabase_client import get_supabase_admin_client

TABLE = "ig_tryon_sessions"
CODE_LENGTH = 8
CODE_ALPHABET = string.ascii_letters + string.digits
CODE_RE = re.compile(rf"^[A-Za-z0-9]{{{CODE_LENGTH}}}$")

# Only what the public page needs. No owner, credit or login data.
SESSION_COLUMNS = (
    "id, code, shop_id, post_id, ig_username, city, status, error, created_at, opened_at, completed_at"
)
SHOP_PUBLIC_COLUMNS = (
    "id, name, header_display_text, logo_path, ig_allowed_cities, ig_voucher_text, "
    "ig_voucher_valid_days, store_address, store_maps_url"
)
POST_PUBLIC_COLUMNS = (
    "id, ig_media_id, media_type, permalink, caption, piece_type, status, source_frame_path, "
    "model_image_path, voucher_text, voucher_valid_days"
)


def new_code() -> str:
    """8 random letters and digits (62^8 ≈ 2·10^14): URL-safe and not guessable."""
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def valid_code(code: Any) -> bool:
    return bool(CODE_RE.match(str(code or "")))


def _first(result: Any) -> Optional[dict]:
    data = getattr(result, "data", None)
    if isinstance(data, list):
        return data[0] if data else None
    return data if isinstance(data, dict) else None


def get_session_by_code(code: str, client: Any = None) -> Optional[dict]:
    """{"session": {...}, "shop": {...} | None, "post": {...} | None}, or None for an unknown or
    malformed code. The shop and post are read with the session's own shop_id only."""
    if not valid_code(code):
        return None
    client = client or get_supabase_admin_client()
    session = _first(client.table(TABLE).select(SESSION_COLUMNS).eq("code", code).limit(1).execute())
    if not session:
        return None
    shop_id = session.get("shop_id")
    shop = _first(client.table("shops").select(SHOP_PUBLIC_COLUMNS).eq("id", shop_id).limit(1).execute())
    post = None
    if session.get("post_id"):
        post = _first(
            client.table("instagram_posts")
            .select(POST_PUBLIC_COLUMNS)
            .eq("id", session["post_id"])
            .eq("shop_id", shop_id)
            .limit(1)
            .execute()
        )
    return {"session": session, "shop": shop, "post": post}
