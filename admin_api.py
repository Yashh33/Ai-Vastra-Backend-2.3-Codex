import io
import re
import time
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

import attempt_log
import credit_balance
import tryon_results
from admin_deps import verify_admin_secret
from config import IMAGE_MODELS, get_settings
from image_thumbs import (
    IMMUTABLE_CACHE_SECONDS,
    hero_thumbnail_path,
    look_thumbnail_path,
    sign_existing_paths,
    store_hero_thumbnail_best_effort,
    store_look_view_copy_best_effort,
)
from supabase_client import get_supabase_admin_client
from tryon_api import _upload_generated_output
from worker import build_thumbnail_jpeg_bytes

router = APIRouter(prefix="/admin", tags=["Admin"], dependencies=[Depends(verify_admin_secret)])


class AdminCreateShopRequest(BaseModel):
    shop_name: str = Field(..., min_length=1, max_length=120)
    email: str
    password: str = Field(..., min_length=6, max_length=128)
    opening_credits: int = Field(default=0, ge=0, le=1_000_000)
    carousel_mode_default: bool = False


class AdminUpdateShopRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    header_display_text: Optional[str] = Field(default=None, max_length=120)
    carousel_mode_default: Optional[bool] = None


class AdminSetImageModelRequest(BaseModel):
    # An id from config.IMAGE_MODELS, or null for Default. Required, so null is always deliberate.
    image_model_id: Optional[str]


class AdminSetScreenSlugRequest(BaseModel):
    screen_slug: str


class AdminResetPasswordRequest(BaseModel):
    password: str = Field(..., min_length=6, max_length=128)


class AdminSuspendShopRequest(BaseModel):
    suspended: bool = True


class AdminGrantCreditsRequest(BaseModel):
    delta: int
    reason: str


class AdminSetWhatsappMultifabricRequest(BaseModel):
    enabled: bool


class AdminSetModulesRequest(BaseModel):
    # Send only the switch(es) to change. Fabrics: the fabric features of the shop app.
    # Instagram try-on: shops.ig_enabled (the shop's Instagram tab, and comments are answered).
    fabrics_enabled: Optional[bool] = None
    ig_enabled: Optional[bool] = None


class AdminCreateFolderRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    prompt_template: str = ""
    use_custom_prompt: bool = False
    custom_look_prompt: Optional[str] = None
    custom_tryon_prompt: Optional[str] = None
    category: str = "unisex"


class AdminUpdateGarmentPromptRequest(BaseModel):
    look_prompt: str
    tryon_prompt: str
    # Try-on from an already-generated look. Optional; empty string clears it.
    look_tryon_prompt: Optional[str] = None
    category: str
    note: Optional[str] = None


class AdminUpdateDefaultHeroRequest(BaseModel):
    default_hero_image_id: Optional[str] = Field(...)


class AdminSetWhatsappMenuRequest(BaseModel):
    enabled: bool


class AdminCreateFabricSlotRequest(BaseModel):
    label: str = Field(..., min_length=1, max_length=80)
    apply_to: str
    sort_order: int = Field(default=0, ge=0, le=100)


class SetGenerationHeroRequest(BaseModel):
    is_hero: bool


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_text(value: str, field_name: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_name} cannot be blank",
        )
    return cleaned


# TV slug (shops.screen_slug): 3-40 chars, lowercase letters/digits/hyphens,
# no leading or trailing hyphen.
_SCREEN_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,38}[a-z0-9]$")
_SCREEN_SLUG_INVALID_DETAIL = (
    "TV slug must be 3–40 characters: lowercase letters, numbers and hyphens, "
    "and cannot start or end with a hyphen."
)
_SCREEN_SLUG_TAKEN_DETAIL = "That TV slug is already used by another shop."
_SCREEN_SLUG_SUGGESTION_BASE_MAX = 36  # leaves room for a "-NN" suffix


def _normalize_screen_slug(value: Optional[str]) -> str:
    slug = (value or "").strip().lower()
    if not _SCREEN_SLUG_RE.fullmatch(slug):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_SCREEN_SLUG_INVALID_DETAIL)
    return slug


def _screen_slug_taken(supabase, slug: str, exclude_shop_id: str) -> bool:
    # Case-insensitive exact match: valid slugs contain no LIKE wildcards (% or _).
    # Works before the unique index in sql/2026-10-23_unique_screen_slug.sql exists.
    result = (
        supabase.table("shops")
        .select("id")
        .ilike("screen_slug", slug)
        .neq("id", exclude_shop_id)
        .limit(1)
        .execute()
    )
    return bool(getattr(result, "data", None))


def _slugify_shop_name(name: Optional[str]) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    slug = slug[:_SCREEN_SLUG_SUGGESTION_BASE_MAX].strip("-") or "shop"
    if len(slug) < 3:
        slug = f"{slug}-tv"
    return slug


def _clean_email(value: str) -> str:
    cleaned = (value or "").strip().lower()
    if not cleaned or "@" not in cleaned:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Valid email is required",
        )
    return cleaned


def _extract_user_id(payload: Any) -> Optional[str]:
    if payload is None:
        return None

    if isinstance(payload, dict):
        direct = payload.get("id")
        if direct:
            return str(direct)

        for key in ("user", "data"):
            nested = _extract_user_id(payload.get(key))
            if nested:
                return nested

        return None

    model_dump = getattr(payload, "model_dump", None)
    if callable(model_dump):
        try:
            nested = _extract_user_id(model_dump())
            if nested:
                return nested
        except Exception:
            pass

    direct_id = getattr(payload, "id", None)
    if direct_id:
        return str(direct_id)

    nested_user = _extract_user_id(getattr(payload, "user", None))
    if nested_user:
        return nested_user

    nested_data = _extract_user_id(getattr(payload, "data", None))
    if nested_data:
        return nested_data

    return None


def _extract_user_email(payload: Any) -> Optional[str]:
    if payload is None:
        return None

    if isinstance(payload, dict):
        direct = payload.get("email")
        if direct:
            return str(direct)

        for key in ("user", "data"):
            nested = _extract_user_email(payload.get(key))
            if nested:
                return nested

        return None

    model_dump = getattr(payload, "model_dump", None)
    if callable(model_dump):
        try:
            nested = _extract_user_email(model_dump())
            if nested:
                return nested
        except Exception:
            pass

    direct_email = getattr(payload, "email", None)
    if direct_email:
        return str(direct_email)

    nested_user = _extract_user_email(getattr(payload, "user", None))
    if nested_user:
        return nested_user

    nested_data = _extract_user_email(getattr(payload, "data", None))
    if nested_data:
        return nested_data

    return None


def _get_shop_mapping_for_auth_user(supabase, auth_user_id: str) -> Optional[dict[str, Any]]:
    result = (
        supabase.table("shop_users")
        .select("shop_id, role")
        .eq("auth_user_id", auth_user_id)
        .limit(1)
        .execute()
    )

    rows = getattr(result, "data", None) or []
    return rows[0] if rows else None


def _insert_shop(
    *,
    supabase,
    shop_name: str,
    carousel_mode_default: bool,
) -> str:
    payload = {
        "name": shop_name,
        "carousel_mode_default": carousel_mode_default,
        "is_suspended": False,
    }

    try:
        inserted = supabase.table("shops").insert(payload).execute()
    except Exception as exc:
        message = str(exc).lower()
        if "is_suspended" in message:
            payload.pop("is_suspended", None)
            inserted = supabase.table("shops").insert(payload).execute()
        else:
            raise

    rows = getattr(inserted, "data", None) or []
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create shop record",
        )

    return str(rows[0]["id"])


def _update_shop_with_fallback(supabase, shop_id: str, payload: dict[str, Any]) -> Any:
    try:
        return (
            supabase.table("shops")
            .update(payload)
            .eq("id", shop_id)
            .execute()
        )
    except Exception as exc:
        message = str(exc).lower()
        if "is_suspended" in message and "is_suspended" in payload:
            retry_payload = dict(payload)
            retry_payload.pop("is_suspended", None)
            return (
                supabase.table("shops")
                .update(retry_payload)
                .eq("id", shop_id)
                .execute()
            )
        raise


def _ensure_shop_for_auth_user(
    *,
    supabase,
    auth_user_id: str,
    shop_name: str,
    carousel_mode_default: bool,
) -> tuple[str, str]:
    mapping = _get_shop_mapping_for_auth_user(supabase, auth_user_id)
    if mapping:
        return str(mapping["shop_id"]), str(mapping.get("role") or "owner")

    shop_id = _insert_shop(
        supabase=supabase,
        shop_name=shop_name,
        carousel_mode_default=carousel_mode_default,
    )

    (
        supabase.table("shop_users")
        .insert(
            {
                "shop_id": shop_id,
                "auth_user_id": auth_user_id,
                "role": "owner",
            }
        )
        .execute()
    )

    return shop_id, "owner"


def _get_shop_balance(supabase, shop_id: str) -> int:
    # The ledger total (get_shop_credit_balance), like GET /me; if that RPC fails, the newest
    # ledger row's balance_after as before.
    return credit_balance.shop_balance(supabase, shop_id)


def _append_credit_ledger(supabase, shop_id: str, delta: int, reason: str) -> dict[str, int]:
    balance_before = _get_shop_balance(supabase, shop_id)
    balance_after = balance_before + delta

    (
        supabase.table("credit_ledger")
        .insert(
            {
                "shop_id": shop_id,
                "delta": delta,
                "reason": reason,
                "balance_after": balance_after,
            }
        )
        .execute()
    )

    return {"balance_before": balance_before, "balance_after": balance_after}


def _guess_extension(filename: Optional[str], content_type: Optional[str]) -> str:
    if filename and "." in filename:
        ext = filename.rsplit(".", 1)[1].strip().lower()
        if re.fullmatch(r"[a-z0-9]{1,12}", ext):
            return ext

    if content_type and "/" in content_type:
        ext = content_type.split("/", 1)[1].strip().lower()
        ext = ext.replace("jpeg", "jpg")
        ext = re.sub(r"[^a-z0-9]", "", ext)
        if ext:
            return ext[:12]

    return "jpg"


def _upload_bytes_to_bucket(*, supabase, bucket: str, path: str, data: bytes, content_type: str) -> None:
    options = {
        "content-type": content_type,
        "upsert": "true",
    }

    try:
        supabase.storage.from_(bucket).upload(path, data, options)
    except Exception:
        try:
            supabase.storage.from_(bucket).update(path, data, options)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to upload file to {bucket}",
            ) from exc


def _collect_column_values(
    *,
    supabase,
    table: str,
    column: str,
    shop_id: str,
) -> list[str]:
    result = (
        supabase.table(table)
        .select(column)
        .eq("shop_id", shop_id)
        .limit(5000)
        .execute()
    )

    rows = getattr(result, "data", None) or []
    values: list[str] = []
    for row in rows:
        value = str(row.get(column) or "").strip()
        if value:
            values.append(value)

    return values


def _remove_storage_paths(*, supabase, bucket: str, paths: list[str]) -> list[str]:
    cleaned = [path.strip() for path in paths if path and path.strip()]
    if not cleaned:
        return []

    warnings: list[str] = []
    chunk_size = 100

    for index in range(0, len(cleaned), chunk_size):
        chunk = cleaned[index : index + chunk_size]
        try:
            supabase.storage.from_(bucket).remove(chunk)
        except Exception as exc:
            warnings.append(f"{bucket} cleanup failed for {len(chunk)} object(s): {exc}")

    return warnings


def _get_folder_start_sort_order(*, supabase, shop_id: str, folder_id: str) -> int:
    result = (
        supabase.table("catalog_images")
        .select("sort_order")
        .eq("shop_id", shop_id)
        .eq("folder_id", folder_id)
        .order("sort_order", desc=True)
        .limit(1)
        .execute()
    )
    rows = getattr(result, "data", None) or []
    if not rows:
        return 0
    return int(rows[0].get("sort_order") or 0) + 1


def _delete_generation_fabrics_if_present(*, supabase, shop_id: str) -> None:
    try:
        supabase.table("generation_fabrics").delete().eq("shop_id", shop_id).execute()
    except Exception as exc:
        message = str(exc).lower()
        if "generation_fabrics" in message and "does not exist" in message:
            return
        if "relation" in message and "generation_fabrics" in message:
            return
        raise


@router.get("/session")
def admin_session_ping():
    return {"ok": True}


@router.get("/shops")
def list_shops(
    search: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    supabase = get_supabase_admin_client()

    query = supabase.table("shops").select("*").order("created_at", desc=True)

    if search and search.strip():
        query = query.ilike("name", f"%{search.strip()}%")

    query = query.range(offset, offset + limit - 1)

    try:
        result = query.execute()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to fetch shops",
        ) from exc

    shops = getattr(result, "data", None) or []

    shop_ids = [str(row.get("id") or "") for row in shops if row.get("id")]
    owners_by_shop: dict[str, str] = {}

    if shop_ids:
        try:
            owner_result = (
                supabase.table("shop_users")
                .select("shop_id, auth_user_id, created_at")
                .in_("shop_id", shop_ids)
                .order("created_at", desc=False)
                .execute()
            )
            owner_rows = getattr(owner_result, "data", None) or []
            for row in owner_rows:
                target_shop_id = str(row.get("shop_id") or "")
                auth_user_id = str(row.get("auth_user_id") or "")
                if target_shop_id and auth_user_id and target_shop_id not in owners_by_shop:
                    owners_by_shop[target_shop_id] = auth_user_id
        except Exception:
            owners_by_shop = {}

    phones_by_shop: dict[str, str] = {}
    if shop_ids:
        try:
            phone_result = (
                supabase.table("whatsapp_sessions")
                .select("shop_id, phone_number, created_at")
                .in_("shop_id", shop_ids)
                .order("created_at", desc=False)
                .execute()
            )
            phone_rows = getattr(phone_result, "data", None) or []
            for row in phone_rows:
                target_shop_id = str(row.get("shop_id") or "")
                phone_number = str(row.get("phone_number") or "")
                if target_shop_id and phone_number and target_shop_id not in phones_by_shop:
                    phones_by_shop[target_shop_id] = phone_number
        except Exception:
            phones_by_shop = {}

    # Active garment types per shop (for the admin Shops table).
    garments_by_shop: dict[str, int] = {}
    if shop_ids:
        try:
            garment_result = (
                supabase.table("garment_types")
                .select("shop_id, is_active")
                .in_("shop_id", shop_ids)
                .execute()
            )
            for row in getattr(garment_result, "data", None) or []:
                if row.get("is_active") is False:
                    continue
                target_shop_id = str(row.get("shop_id") or "")
                garments_by_shop[target_shop_id] = garments_by_shop.get(target_shop_id, 0) + 1
        except Exception:
            garments_by_shop = {}

    emails_by_uid: dict[str, Optional[str]] = {}
    owner_uids = {uid for uid in owners_by_shop.values() if uid}
    for uid in owner_uids:
        try:
            user_result = supabase.auth.admin.get_user_by_id(uid)
            emails_by_uid[uid] = _extract_user_email(user_result)
        except Exception:
            emails_by_uid[uid] = None

    master_shop_id = get_settings().MASTER_SHOP_ID

    enriched = []
    for shop in shops:
        target_shop_id = str(shop.get("id") or "")
        balance = _get_shop_balance(supabase, target_shop_id) if target_shop_id else 0
        owner_auth_user_id = owners_by_shop.get(target_shop_id)
        whatsapp_phone = phones_by_shop.get(target_shop_id)
        shop_name = str(shop.get("name") or "")

        if master_shop_id and target_shop_id == master_shop_id:
            channel = "master"
            whatsapp_phone = None
        elif whatsapp_phone:
            channel = "whatsapp"
        elif shop_name.startswith("WA "):
            channel = "whatsapp"
            whatsapp_phone = shop_name[len("WA "):].strip()
        elif owner_auth_user_id:
            channel = "react"
        else:
            channel = "other"

        enriched.append(
            {
                **shop,
                "is_suspended": bool(shop.get("is_suspended", False)),
                "owner_auth_user_id": owner_auth_user_id,
                "credits_balance": balance,
                "whatsapp_phone": whatsapp_phone,
                "owner_email": emails_by_uid.get(owner_auth_user_id) if owner_auth_user_id else None,
                "channel": channel,
                "status": shop.get("status") or "active",
                "garments_count": garments_by_shop.get(target_shop_id, 0),
                **_shop_image_model_fields(shop),
            }
        )

    return enriched


@router.get("/shops/{shop_id}")
def get_shop(shop_id: str):
    supabase = get_supabase_admin_client()

    result = (
        supabase.table("shops")
        .select("*")
        .eq("id", shop_id)
        .limit(1)
        .execute()
    )

    rows = getattr(result, "data", None) or []
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    shop = rows[0]
    shop["is_suspended"] = bool(shop.get("is_suspended", False))
    shop["credits_balance"] = _get_shop_balance(supabase, shop_id)
    shop.update(_shop_image_model_fields(shop))

    mapping_result = (
        supabase.table("shop_users")
        .select("auth_user_id")
        .eq("shop_id", shop_id)
        .order("created_at", desc=False)
        .limit(1)
        .execute()
    )
    mapping_rows = getattr(mapping_result, "data", None) or []
    shop["owner_auth_user_id"] = (
        str(mapping_rows[0].get("auth_user_id")) if mapping_rows else None
    )

    return shop


@router.post("/shops")
def create_shop_with_login(body: AdminCreateShopRequest):
    supabase = get_supabase_admin_client()

    shop_name = _clean_text(body.shop_name, "shop_name")
    email = _clean_email(body.email)

    try:
        created_user = supabase.auth.admin.create_user(
            {
                "email": email,
                "password": body.password,
                "email_confirm": True,
                "user_metadata": {
                    "shop_name": shop_name,
                },
            }
        )
    except Exception as exc:
        message = str(exc).lower()
        if "already" in message and "registered" in message:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Email is already registered",
            ) from exc

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create auth user",
        ) from exc

    auth_user_id = _extract_user_id(created_user)
    if not auth_user_id:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Auth user created but id was not returned",
        )

    try:
        mapping = _get_shop_mapping_for_auth_user(supabase, auth_user_id)
        if mapping:
            shop_id = str(mapping["shop_id"])
            role = str(mapping.get("role") or "owner")
        else:
            shop_id, role = _ensure_shop_for_auth_user(
                supabase=supabase,
                auth_user_id=auth_user_id,
                shop_name=shop_name,
                carousel_mode_default=body.carousel_mode_default,
            )

        _update_shop_with_fallback(
            supabase,
            shop_id,
            {
                "name": shop_name,
                "carousel_mode_default": body.carousel_mode_default,
                "is_suspended": False,
                "updated_at": _utc_now_iso(),
            },
        )

        balance_before = _get_shop_balance(supabase, shop_id)
        balance_after = balance_before

        if body.opening_credits > 0:
            balances = _append_credit_ledger(
                supabase,
                shop_id=shop_id,
                delta=body.opening_credits,
                reason="admin_opening_credits",
            )
            balance_before = balances["balance_before"]
            balance_after = balances["balance_after"]

        return {
            "shop_id": shop_id,
            "shop_name": shop_name,
            "auth_user_id": auth_user_id,
            "email": email,
            "role": role,
            "opening_credits": body.opening_credits,
            "balance_before": balance_before,
            "balance_after": balance_after,
        }
    except Exception:
        try:
            supabase.auth.admin.delete_user(auth_user_id)
        except Exception:
            pass
        raise


@router.patch("/shops/{shop_id}")
def update_shop(shop_id: str, body: AdminUpdateShopRequest):
    supabase = get_supabase_admin_client()

    update_data = body.model_dump(exclude_unset=True)
    if not update_data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide at least one field to update",
        )

    if "name" in update_data and update_data["name"] is not None:
        update_data["name"] = _clean_text(update_data["name"], "name")
    if "header_display_text" in update_data and update_data["header_display_text"] is not None:
        update_data["header_display_text"] = _clean_text(
            update_data["header_display_text"], "header_display_text"
        )

    update_data["updated_at"] = _utc_now_iso()

    try:
        result = _update_shop_with_fallback(supabase, shop_id, update_data)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update shop",
        ) from exc

    rows = getattr(result, "data", None) or []
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    return rows[0]


def _shop_image_model_fields(shop: dict) -> dict:
    # .get: the column does not exist until sql/2026-11-02_shop_image_model.sql has run.
    return {
        "image_model_id": shop.get("image_model_id"),
        "default_image_model_id": get_settings().GEMINI_IMAGE_MODEL_ID,
    }


@router.get("/shops/{shop_id}/image-model")
def get_shop_image_model(shop_id: str):
    supabase = get_supabase_admin_client()
    result = supabase.table("shops").select("*").eq("id", shop_id).limit(1).execute()
    rows = getattr(result, "data", None) or []
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Shop not found")
    return {"shop_id": shop_id, **_shop_image_model_fields(rows[0])}


@router.patch("/shops/{shop_id}/image-model")
def set_shop_image_model(shop_id: str, body: AdminSetImageModelRequest):
    if body.image_model_id is not None and body.image_model_id not in IMAGE_MODELS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown image model")

    supabase = get_supabase_admin_client()
    try:
        # Only the model changes; nothing else on the shop is touched.
        result = (
            supabase.table("shops").update({"image_model_id": body.image_model_id}).eq("id", shop_id).execute()
        )
    except Exception as exc:
        if "image_model_id" in str(exc):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The database is not ready for this yet: run sql/2026-11-02_shop_image_model.sql first.",
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to save image model",
        ) from exc

    if not (getattr(result, "data", None) or []):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Shop not found")
    return {"shop_id": shop_id, **_shop_image_model_fields({"image_model_id": body.image_model_id})}


def _load_shop_for_slug(supabase, shop_id: str) -> dict:
    result = supabase.table("shops").select("id, name, screen_slug").eq("id", shop_id).limit(1).execute()
    rows = getattr(result, "data", None) or []
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Shop not found")
    return rows[0]


@router.patch("/shops/{shop_id}/screen-slug")
def set_shop_screen_slug(shop_id: str, body: AdminSetScreenSlugRequest):
    supabase = get_supabase_admin_client()
    slug = _normalize_screen_slug(body.screen_slug)
    _load_shop_for_slug(supabase, shop_id)

    if _screen_slug_taken(supabase, slug, shop_id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_SCREEN_SLUG_TAKEN_DETAIL)

    try:
        # Only the slug changes; nothing else on the shop is touched.
        supabase.table("shops").update({"screen_slug": slug}).eq("id", shop_id).execute()
    except Exception as exc:
        message = str(exc).lower()
        if "23505" in message or "duplicate key" in message or "unique" in message:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_SCREEN_SLUG_TAKEN_DETAIL) from exc
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to save TV slug",
        ) from exc

    return {"shop_id": shop_id, "screen_slug": slug}


@router.get("/shops/{shop_id}/screen-slug-suggestion")
def suggest_shop_screen_slug(shop_id: str):
    supabase = get_supabase_admin_client()
    shop = _load_shop_for_slug(supabase, shop_id)

    base = _slugify_shop_name(shop.get("name"))
    for candidate in [base, *(f"{base}-{n}" for n in range(2, 100))]:
        if not _screen_slug_taken(supabase, candidate, shop_id):
            return {"screen_slug": candidate}

    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Could not find a free TV slug for this name; please type one.",
    )


@router.post("/shops/{shop_id}/suspend")
def suspend_shop(shop_id: str, body: AdminSuspendShopRequest):
    supabase = get_supabase_admin_client()

    try:
        result = (
            supabase.table("shops")
            .update(
                {
                    "is_suspended": bool(body.suspended),
                    "updated_at": _utc_now_iso(),
                }
            )
            .eq("id", shop_id)
            .execute()
        )
    except Exception as exc:
        message = str(exc).lower()
        if "is_suspended" in message:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="shops.is_suspended column is missing. Run migration first.",
            ) from exc

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update shop suspend status",
        ) from exc

    rows = getattr(result, "data", None) or []
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    return {
        "shop_id": shop_id,
        "is_suspended": bool(rows[0].get("is_suspended", body.suspended)),
    }


@router.post("/shops/{shop_id}/credits")
def grant_shop_credits(shop_id: str, body: AdminGrantCreditsRequest):
    supabase = get_supabase_admin_client()

    reason = body.reason.strip()
    if not reason:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="reason is required",
        )

    delta = body.delta
    if delta == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="delta must be a non-zero integer",
        )

    if abs(delta) > 1_000_000:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="delta must not exceed 1,000,000 in magnitude",
        )

    shop_check = (
        supabase.table("shops")
        .select("id")
        .eq("id", shop_id)
        .limit(1)
        .execute()
    )
    shop_rows = getattr(shop_check, "data", None) or []
    if not shop_rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    balances = _append_credit_ledger(supabase, shop_id=shop_id, delta=delta, reason=reason)

    try:
        supabase.table("shops").update({"status": "active"}).eq("id", shop_id).execute()
    except Exception:
        pass

    return {
        "shop_id": shop_id,
        "delta": delta,
        "reason": reason,
        "balance_before": balances["balance_before"],
        "balance_after": balances["balance_after"],
    }


@router.post("/shops/{shop_id}/whatsapp-multifabric")
def set_whatsapp_multifabric(shop_id: str, body: AdminSetWhatsappMultifabricRequest):
    supabase = get_supabase_admin_client()

    shop_check = (
        supabase.table("shops")
        .select("id")
        .eq("id", shop_id)
        .limit(1)
        .execute()
    )
    shop_rows = getattr(shop_check, "data", None) or []
    if not shop_rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    supabase.table("shops").update(
        {"whatsapp_multifabric_enabled": body.enabled}
    ).eq("id", shop_id).execute()

    return {
        "shop_id": shop_id,
        "whatsapp_multifabric_enabled": body.enabled,
    }


def _modules_payload(shop_id: str, shop: dict) -> dict:
    # fabrics_enabled: missing column (SQL not run yet) = on, as for every shop before.
    return {
        "shop_id": shop_id,
        "fabrics_enabled": shop.get("fabrics_enabled") is not False,
        "ig_enabled": shop.get("ig_enabled") is True,
    }


@router.patch("/shops/{shop_id}/modules")
def set_shop_modules(shop_id: str, body: AdminSetModulesRequest):
    """Module switches (Fabrics / Instagram try-on). Only the sent switches change; nothing else."""
    values = {key: value for key, value in body.model_dump(exclude_unset=True).items() if value is not None}
    if not values:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Send fabrics_enabled and/or ig_enabled")
    supabase = get_supabase_admin_client()
    try:
        result = supabase.table("shops").update(values).eq("id", shop_id).execute()
    except Exception as exc:
        if "fabrics_enabled" in str(exc):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The database is not ready for this yet: run sql/2026-12-11_instagram_shop_self_serve.sql first.",
            ) from exc
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to save modules") from exc
    rows = getattr(result, "data", None) or []
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Shop not found")
    print(f"[admin] modules shop={shop_id} {values}", flush=True)
    return _modules_payload(shop_id, rows[0])


@router.delete("/shops/{shop_id}")
def delete_shop(shop_id: str):
    supabase = get_supabase_admin_client()

    shop_result = (
        supabase.table("shops")
        .select("id, name, logo_path")
        .eq("id", shop_id)
        .limit(1)
        .execute()
    )
    shop_rows = getattr(shop_result, "data", None) or []
    if not shop_rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    shop = shop_rows[0]

    mapping_result = (
        supabase.table("shop_users")
        .select("auth_user_id")
        .eq("shop_id", shop_id)
        .execute()
    )
    mapping_rows = getattr(mapping_result, "data", None) or []
    auth_user_ids = [str(row.get("auth_user_id") or "") for row in mapping_rows if row.get("auth_user_id")]

    hero_paths = _collect_column_values(
        supabase=supabase,
        table="hero_images",
        column="storage_path",
        shop_id=shop_id,
    )
    fabric_paths = _collect_column_values(
        supabase=supabase,
        table="fabric_images",
        column="storage_path",
        shop_id=shop_id,
    )
    output_paths = _collect_column_values(
        supabase=supabase,
        table="generations",
        column="output_path",
        shop_id=shop_id,
    )
    catalog_paths = _collect_column_values(
        supabase=supabase,
        table="catalog_images",
        column="storage_path",
        shop_id=shop_id,
    )
    logo_path = str(shop.get("logo_path") or "").strip()

    try:
        _delete_generation_fabrics_if_present(supabase=supabase, shop_id=shop_id)
        supabase.table("credit_ledger").delete().eq("shop_id", shop_id).execute()
        supabase.table("generations").delete().eq("shop_id", shop_id).execute()
        supabase.table("catalog_images").delete().eq("shop_id", shop_id).execute()
        supabase.table("hero_images").delete().eq("shop_id", shop_id).execute()
        supabase.table("fabric_images").delete().eq("shop_id", shop_id).execute()
        supabase.table("garment_types").delete().eq("shop_id", shop_id).execute()
        supabase.table("shop_users").delete().eq("shop_id", shop_id).execute()
        supabase.table("shops").delete().eq("id", shop_id).execute()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete shop data: {exc}",
        ) from exc

    warnings: list[str] = []
    warnings.extend(_remove_storage_paths(supabase=supabase, bucket="hero-images", paths=hero_paths))
    warnings.extend(_remove_storage_paths(supabase=supabase, bucket="fabric-images", paths=fabric_paths))
    warnings.extend(_remove_storage_paths(supabase=supabase, bucket="generated-outputs", paths=output_paths))
    warnings.extend(_remove_storage_paths(supabase=supabase, bucket="catalog-images", paths=catalog_paths))
    if logo_path:
        warnings.extend(_remove_storage_paths(supabase=supabase, bucket="shop-logos", paths=[logo_path]))

    deleted_auth_user_ids: list[str] = []
    skipped_auth_user_ids: list[str] = []

    for auth_user_id in auth_user_ids:
        try:
            remaining = (
                supabase.table("shop_users")
                .select("id")
                .eq("auth_user_id", auth_user_id)
                .limit(1)
                .execute()
            )
            remaining_rows = getattr(remaining, "data", None) or []
            if remaining_rows:
                skipped_auth_user_ids.append(auth_user_id)
                continue

            supabase.auth.admin.delete_user(auth_user_id)
            deleted_auth_user_ids.append(auth_user_id)
        except Exception as exc:
            skipped_auth_user_ids.append(auth_user_id)
            warnings.append(f"Failed to delete auth user {auth_user_id}: {exc}")

    response = {
        "deleted": True,
        "shop_id": shop_id,
        "shop_name": str(shop.get("name") or ""),
        "deleted_auth_user_ids": deleted_auth_user_ids,
        "skipped_auth_user_ids": skipped_auth_user_ids,
    }
    if warnings:
        response["warnings"] = warnings

    return response


@router.post("/shops/{shop_id}/reset-password")
def reset_shop_password(shop_id: str, body: AdminResetPasswordRequest):
    supabase = get_supabase_admin_client()

    mapping_result = (
        supabase.table("shop_users")
        .select("auth_user_id, created_at")
        .eq("shop_id", shop_id)
        .order("created_at", desc=False)
        .limit(1)
        .execute()
    )

    rows = getattr(mapping_result, "data", None) or []
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop login mapping not found",
        )

    auth_user_id = str(rows[0].get("auth_user_id") or "")
    if not auth_user_id:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Invalid auth_user_id mapping",
        )

    try:
        supabase.auth.admin.update_user_by_id(
            auth_user_id,
            {
                "password": body.password,
                "email_confirm": True,
            },
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to reset password",
        ) from exc

    return {
        "shop_id": shop_id,
        "auth_user_id": auth_user_id,
        "password_reset": True,
    }


@router.post("/shops/{shop_id}/logo")
async def upload_shop_logo(shop_id: str, file: UploadFile = File(...)):
    supabase = get_supabase_admin_client()

    content_type = (file.content_type or "").strip().lower()
    if not content_type.startswith("image/"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only image files are allowed for logo",
        )

    file_bytes = await file.read()
    if not file_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded logo file is empty",
        )

    ext = _guess_extension(file.filename, content_type)
    logo_path = f"{shop_id}/{int(datetime.now().timestamp())}-{uuid4().hex[:8]}.{ext}"

    _upload_bytes_to_bucket(
        supabase=supabase,
        bucket="shop-logos",
        path=logo_path,
        data=file_bytes,
        content_type=content_type,
    )

    try:
        updated = (
            supabase.table("shops")
            .update({"logo_path": logo_path, "updated_at": _utc_now_iso()})
            .eq("id", shop_id)
            .execute()
        )
    except Exception as exc:
        message = str(exc).lower()
        if "logo_path" in message:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="shops.logo_path column is missing. Run the migration first.",
            ) from exc

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update shop logo path",
        ) from exc

    rows = getattr(updated, "data", None) or []
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    return {
        "shop_id": shop_id,
        "logo_path": logo_path,
    }


@router.get("/shops/{shop_id}/folders")
def list_shop_folders(shop_id: str, include_archived: bool = Query(default=False)):
    supabase = get_supabase_admin_client()

    query = supabase.table("garment_types").select("*").eq("shop_id", shop_id)
    if not include_archived:
        query = query.or_("is_active.is.null,is_active.eq.true")

    result = query.order("created_at", desc=True).execute()

    return getattr(result, "data", None) or []


@router.post("/shops/{shop_id}/folders")
def create_shop_folder(shop_id: str, body: AdminCreateFolderRequest):
    supabase = get_supabase_admin_client()

    payload = {
        "shop_id": shop_id,
        "name": _clean_text(body.name, "name"),
        "prompt_template": (body.prompt_template or "").strip(),
        "use_custom_prompt": body.use_custom_prompt,
        "custom_look_prompt": body.custom_look_prompt,
        "custom_tryon_prompt": body.custom_tryon_prompt,
        "category": (body.category or "unisex").strip().lower(),
    }

    try:
        result = supabase.table("garment_types").insert(payload).execute()
    except Exception as exc:
        message = str(exc)
        if "hero_folders_shop_id_name_key" in message:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A folder with this name already exists for this shop",
            ) from exc

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create folder",
        ) from exc

    rows = getattr(result, "data", None) or []
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Folder created but no response was returned",
        )

    return rows[0]


@router.delete("/shops/{shop_id}/folders/{folder_id}")
async def delete_folder(
    shop_id: str,
    folder_id: str,
    _: None = Depends(verify_admin_secret),
):
    supabase = get_supabase_admin_client()

    folder_check = (
        supabase.table("garment_types")
        .select("id")
        .eq("id", folder_id)
        .eq("shop_id", shop_id)
        .limit(1)
        .execute()
    )
    if not (getattr(folder_check, "data", None) or []):
        raise HTTPException(status_code=404, detail="Folder not found")

    generations_result = (
        supabase.table("generations")
        .select("id")
        .eq("folder_id", folder_id)
        .eq("shop_id", shop_id)
        .execute()
    )
    generations_count = len(getattr(generations_result, "data", None) or [])

    def _archive() -> dict:
        supabase.table("garment_types").update({"is_active": False}).eq("id", folder_id).eq(
            "shop_id", shop_id
        ).execute()
        return {"deleted": False, "archived": True, "generations": generations_count}

    if generations_count > 0:
        return _archive()

    try:
        result = (
            supabase.table("garment_types")
            .delete()
            .eq("id", folder_id)
            .eq("shop_id", shop_id)
            .execute()
        )
    except Exception:
        return _archive()

    if not result.data:
        raise HTTPException(status_code=404, detail="Folder not found")
    return {"deleted": folder_id, "archived": False}


@router.patch("/shops/{shop_id}/folders/{folder_id}/restore")
def restore_folder(
    shop_id: str,
    folder_id: str,
    _: None = Depends(verify_admin_secret),
):
    supabase = get_supabase_admin_client()

    result = (
        supabase.table("garment_types")
        .update({"is_active": True})
        .eq("id", folder_id)
        .eq("shop_id", shop_id)
        .execute()
    )
    if not result.data:
        raise HTTPException(status_code=404, detail="Folder not found")
    return {"restored": folder_id}


_ALLOWED_GARMENT_CATEGORIES = {"men", "women", "unisex"}


@router.patch("/shops/{shop_id}/folders/{folder_id}/prompt")
def update_folder_prompt(
    shop_id: str,
    folder_id: str,
    body: AdminUpdateGarmentPromptRequest,
    _: None = Depends(verify_admin_secret),
):
    supabase = get_supabase_admin_client()

    category = (body.category or "").strip().lower()
    if category not in _ALLOWED_GARMENT_CATEGORIES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="category must be one of: men, women, unisex",
        )

    look_prompt = (body.look_prompt or "").strip()
    tryon_prompt = (body.tryon_prompt or "").strip()
    if not look_prompt or not tryon_prompt:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Both look and try-on prompts are required.",
        )

    update_payload: dict[str, Any] = {
        "look_prompt": look_prompt,
        "tryon_prompt": tryon_prompt,
        "category": category,
    }
    # Only touch look_tryon_prompt when the client sent it, so a client that
    # doesn't know the field yet can't wipe it.
    if "look_tryon_prompt" in body.model_fields_set:
        update_payload["look_tryon_prompt"] = (body.look_tryon_prompt or "").strip() or None

    result = (
        supabase.table("garment_types")
        .update(update_payload)
        .eq("id", folder_id)
        .eq("shop_id", shop_id)
        .execute()
    )
    if not result.data:
        raise HTTPException(status_code=404, detail="Folder not found")

    note = (body.note or "").strip() or None
    try:
        supabase.table("garment_prompt_versions").insert(
            {
                "garment_type_id": folder_id,
                "shop_id": shop_id,
                "look_prompt": look_prompt,
                "tryon_prompt": tryon_prompt,
                "look_tryon_prompt": result.data[0].get("look_tryon_prompt"),
                "note": note,
            }
        ).execute()
    except Exception as exc:
        print(f"[admin_api] WARNING: failed to record prompt version for folder {folder_id}: {exc}")

    return result.data[0]


@router.get("/shops/{shop_id}/folders/{folder_id}/prompt-versions")
def list_folder_prompt_versions(shop_id: str, folder_id: str):
    supabase = get_supabase_admin_client()

    result = (
        supabase.table("garment_prompt_versions")
        .select(
            "id, garment_type_id, shop_id, look_prompt, tryon_prompt, look_tryon_prompt, "
            "note, created_at"
        )
        .eq("garment_type_id", folder_id)
        .eq("shop_id", shop_id)
        .order("created_at", desc=True)
        .execute()
    )
    return getattr(result, "data", None) or []


@router.post("/shops/{shop_id}/folders/{folder_id}/prompt-versions/{version_id}/revert")
def revert_folder_prompt_version(
    shop_id: str,
    folder_id: str,
    version_id: str,
    _: None = Depends(verify_admin_secret),
):
    supabase = get_supabase_admin_client()

    version_result = (
        supabase.table("garment_prompt_versions")
        .select("look_prompt, tryon_prompt, look_tryon_prompt")
        .eq("id", version_id)
        .eq("garment_type_id", folder_id)
        .eq("shop_id", shop_id)
        .limit(1)
        .execute()
    )
    version_rows = getattr(version_result, "data", None) or []
    if not version_rows:
        raise HTTPException(status_code=404, detail="Prompt version not found")

    look_prompt = version_rows[0].get("look_prompt") or ""
    tryon_prompt = version_rows[0].get("tryon_prompt") or ""
    look_tryon_prompt = (version_rows[0].get("look_tryon_prompt") or "").strip() or None

    result = (
        supabase.table("garment_types")
        .update(
            {
                "look_prompt": look_prompt,
                "tryon_prompt": tryon_prompt,
                "look_tryon_prompt": look_tryon_prompt,
            }
        )
        .eq("id", folder_id)
        .eq("shop_id", shop_id)
        .execute()
    )
    if not result.data:
        raise HTTPException(status_code=404, detail="Folder not found")

    try:
        supabase.table("garment_prompt_versions").insert(
            {
                "garment_type_id": folder_id,
                "shop_id": shop_id,
                "look_prompt": look_prompt,
                "tryon_prompt": tryon_prompt,
                "look_tryon_prompt": look_tryon_prompt,
                "note": f"Reverted to version {version_id}",
            }
        ).execute()
    except Exception as exc:
        print(f"[admin_api] WARNING: failed to record revert version for folder {folder_id}: {exc}")

    return result.data[0]


@router.patch("/shops/{shop_id}/folders/{folder_id}/default-hero")
def update_shop_folder_default_hero(
    shop_id: str,
    folder_id: str,
    body: AdminUpdateDefaultHeroRequest,
):
    supabase = get_supabase_admin_client()

    default_hero_image_id = body.default_hero_image_id
    if default_hero_image_id is not None:
        default_hero_image_id = default_hero_image_id.strip()
        if not default_hero_image_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="default_hero_image_id must be a UUID string or null",
            )

        image_check = (
            supabase.table("hero_images")
            .select("id")
            .eq("id", default_hero_image_id)
            .eq("shop_id", shop_id)
            .limit(1)
            .execute()
        )
        image_rows = getattr(image_check, "data", None) or []
        if not image_rows:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Hero image not found for this shop",
            )

    try:
        result = (
            supabase.table("garment_types")
            .update(
                {
                    "default_hero_image_id": default_hero_image_id,
                    "updated_at": _utc_now_iso(),
                }
            )
            .eq("id", folder_id)
            .eq("shop_id", shop_id)
            .execute()
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update default hero image",
        ) from exc

    rows = getattr(result, "data", None) or []
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Folder not found for this shop",
        )

    return rows[0]


@router.post("/shops/{shop_id}/folders/{folder_id}/whatsapp-menu")
def set_folder_whatsapp_menu(
    shop_id: str,
    folder_id: str,
    body: AdminSetWhatsappMenuRequest,
):
    supabase = get_supabase_admin_client()

    try:
        result = (
            supabase.table("garment_types")
            .update(
                {
                    "show_in_whatsapp_menu": body.enabled,
                    "updated_at": _utc_now_iso(),
                }
            )
            .eq("id", folder_id)
            .eq("shop_id", shop_id)
            .execute()
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update WhatsApp menu flag",
        ) from exc

    rows = getattr(result, "data", None) or []
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Folder not found for this shop",
        )

    return {
        "folder_id": folder_id,
        "show_in_whatsapp_menu": body.enabled,
    }


@router.post("/shops/{shop_id}/folders/{folder_id}/fabric-slots")
def create_folder_fabric_slot(
    shop_id: str,
    folder_id: str,
    body: AdminCreateFabricSlotRequest,
):
    supabase = get_supabase_admin_client()

    folder_check = (
        supabase.table("garment_types")
        .select("id")
        .eq("id", folder_id)
        .eq("shop_id", shop_id)
        .limit(1)
        .execute()
    )
    folder_rows = getattr(folder_check, "data", None) or []
    if not folder_rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Folder not found",
        )

    apply_to = (body.apply_to or "").strip().lower()
    if not apply_to:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="apply_to is required",
        )

    existing_result = (
        supabase.table("garment_fabric_slots")
        .select("apply_to")
        .eq("folder_id", folder_id)
        .eq("shop_id", shop_id)
        .execute()
    )
    existing_rows = getattr(existing_result, "data", None) or []

    if len(existing_rows) >= 4:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A garment type can have at most 4 fabric slots",
        )

    existing_has_suit_full_body = any(
        row.get("apply_to") == "suit_full_body" for row in existing_rows
    )
    if (apply_to == "suit_full_body" and existing_rows) or existing_has_suit_full_body:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="suit_full_body cannot be combined with other fabric slots",
        )

    payload = {
        "folder_id": folder_id,
        "shop_id": shop_id,
        "label": _clean_text(body.label, "label"),
        "apply_to": apply_to,
        "sort_order": body.sort_order,
    }

    try:
        result = supabase.table("garment_fabric_slots").insert(payload).execute()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create fabric slot",
        ) from exc

    rows = getattr(result, "data", None) or []
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create fabric slot",
        )

    return rows[0]


@router.get("/shops/{shop_id}/folders/{folder_id}/fabric-slots")
def list_folder_fabric_slots(shop_id: str, folder_id: str):
    supabase = get_supabase_admin_client()

    folder_check = (
        supabase.table("garment_types")
        .select("id")
        .eq("id", folder_id)
        .eq("shop_id", shop_id)
        .limit(1)
        .execute()
    )
    folder_rows = getattr(folder_check, "data", None) or []
    if not folder_rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Folder not found",
        )

    result = (
        supabase.table("garment_fabric_slots")
        .select("*")
        .eq("folder_id", folder_id)
        .eq("shop_id", shop_id)
        .order("sort_order", desc=False)
        .order("created_at", desc=False)
        .execute()
    )

    return getattr(result, "data", None) or []


@router.delete("/shops/{shop_id}/folders/{folder_id}/fabric-slots/{slot_id}")
def delete_folder_fabric_slot(shop_id: str, folder_id: str, slot_id: str):
    supabase = get_supabase_admin_client()

    result = (
        supabase.table("garment_fabric_slots")
        .delete()
        .eq("id", slot_id)
        .eq("shop_id", shop_id)
        .eq("folder_id", folder_id)
        .execute()
    )
    if not getattr(result, "data", None):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Fabric slot not found",
        )
    return {"deleted": True}


def _extract_signed_url(signed_payload: object) -> Optional[str]:
    if isinstance(signed_payload, dict):
        data = signed_payload.get("data")
        nested = data if isinstance(data, dict) else {}
        return (
            signed_payload.get("signedURL")
            or signed_payload.get("signedUrl")
            or signed_payload.get("signed_url")
            or nested.get("signedURL")
            or nested.get("signedUrl")
            or nested.get("signed_url")
        )
    return None


def _create_hero_image_signed_url(supabase, storage_path: str) -> Optional[str]:
    try:
        cleaned_path = (storage_path or "").strip()
        if not cleaned_path:
            return None

        signed = supabase.storage.from_("hero-images").create_signed_url(
            cleaned_path,
            3600,
        )

        signed_url = _extract_signed_url(signed)
        if not signed_url:
            return None

        if signed_url.startswith("/"):
            signed_url = f"{get_settings().SUPABASE_URL}{signed_url}"

        return signed_url
    except Exception:
        return None


def _create_bucket_signed_url(supabase, bucket: str, storage_path: Optional[str]) -> Optional[str]:
    try:
        cleaned_path = (storage_path or "").strip()
        if not cleaned_path:
            return None

        signed = supabase.storage.from_(bucket).create_signed_url(cleaned_path, 3600)

        signed_url = _extract_signed_url(signed)
        if not signed_url:
            return None

        if signed_url.startswith("/"):
            signed_url = f"{get_settings().SUPABASE_URL}{signed_url}"

        return signed_url
    except Exception:
        return None


@router.get("/shops/{shop_id}/generations")
def list_shop_generations(
    shop_id: str,
    limit: int = Query(default=30, ge=1, le=100),
    garment_type_id: Optional[str] = Query(default=None),
):
    supabase = get_supabase_admin_client()

    query = (
        supabase.table("generations")
        .select(
            "id, status, generation_type, model_used, prompt_used, "
            "hero_image_id, fabric_image_id, folder_id, output_path, created_at, is_hero, "
            "barcode, mrp, description"
        )
        .eq("shop_id", shop_id)
        .order("created_at", desc=True)
        .limit(limit)
    )
    if garment_type_id and garment_type_id.strip():
        query = query.eq("folder_id", garment_type_id.strip())

    result = query.execute()
    rows = getattr(result, "data", None) or []

    folder_ids = sorted({row["folder_id"] for row in rows if row.get("folder_id")})
    folder_names: dict = {}
    if folder_ids:
        folder_result = (
            supabase.table("garment_types").select("id, name").in_("id", folder_ids).execute()
        )
        for folder_row in getattr(folder_result, "data", None) or []:
            folder_names[str(folder_row["id"])] = folder_row.get("name")

    hero_ids = sorted({row["hero_image_id"] for row in rows if row.get("hero_image_id")})
    hero_paths: dict = {}
    if hero_ids:
        hero_result = (
            supabase.table("hero_images").select("id, storage_path").in_("id", hero_ids).execute()
        )
        for hero_row in getattr(hero_result, "data", None) or []:
            hero_paths[str(hero_row["id"])] = hero_row.get("storage_path")

    fabric_ids = sorted({row["fabric_image_id"] for row in rows if row.get("fabric_image_id")})
    fabric_paths: dict = {}
    if fabric_ids:
        fabric_result = (
            supabase.table("fabric_images")
            .select("id, storage_path")
            .in_("id", fabric_ids)
            .execute()
        )
        for fabric_row in getattr(fabric_result, "data", None) or []:
            fabric_paths[str(fabric_row["id"])] = fabric_row.get("storage_path")

    for row in rows:
        folder_id = row.get("folder_id")
        row["garment_name"] = folder_names.get(str(folder_id)) if folder_id else None
        row["output_signed_url"] = _create_bucket_signed_url(
            supabase, "generated-outputs", row.get("output_path")
        )

        hero_id = row.get("hero_image_id")
        row["hero_signed_url"] = (
            _create_bucket_signed_url(supabase, "hero-images", hero_paths.get(str(hero_id)))
            if hero_id
            else None
        )

        fabric_id = row.get("fabric_image_id")
        row["fabric_signed_url"] = (
            _create_bucket_signed_url(supabase, "fabric-images", fabric_paths.get(str(fabric_id)))
            if fabric_id
            else None
        )

    return rows


@router.patch("/shops/{shop_id}/generations/{generation_id}/hero")
def set_generation_hero(shop_id: str, generation_id: str, body: SetGenerationHeroRequest):
    supabase = get_supabase_admin_client()

    result = (
        supabase.table("generations")
        .update({"is_hero": body.is_hero})
        .eq("id", generation_id)
        .eq("shop_id", shop_id)
        .execute()
    )
    rows = getattr(result, "data", None) or []
    if not rows:
        raise HTTPException(status_code=404, detail="Generation not found")

    return {"id": rows[0]["id"], "is_hero": rows[0]["is_hero"]}


@router.get("/shops/{shop_id}/hero-images")
def list_shop_hero_images(
    shop_id: str,
    folder_id: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    supabase = get_supabase_admin_client()

    query = (
        supabase.table("hero_images")
        .select("*")
        .eq("shop_id", shop_id)
        .order("created_at", desc=True)
    )

    if folder_id and folder_id.strip():
        query = query.eq("folder_id", folder_id.strip())

    query = query.range(offset, offset + limit - 1)

    result = query.execute()
    rows = getattr(result, "data", None) or []

    for row in rows:
        row["signed_url"] = _create_hero_image_signed_url(supabase, row.get("storage_path"))

    # Display thumbnails, when they exist (null otherwise; callers fall back to signed_url).
    thumb_path_by_row_id = {
        row["id"]: hero_thumbnail_path(row["storage_path"])
        for row in rows
        if row.get("id") and row.get("storage_path")
    }
    thumb_url_by_path = sign_existing_paths(
        "hero-images", sorted(set(thumb_path_by_row_id.values()))
    )

    for row in rows:
        row["thumb_signed_url"] = thumb_url_by_path.get(thumb_path_by_row_id.get(row.get("id"), ""))

    return rows


@router.post("/shops/{shop_id}/hero-images/upload")
async def upload_shop_hero_image(
    shop_id: str,
    folder_id: str = Form(...),
    file: UploadFile = File(...),
):
    supabase = get_supabase_admin_client()

    normalized_folder_id = _clean_text(folder_id, "folder_id")
    content_type = (file.content_type or "").strip().lower() or "image/jpeg"

    if not content_type.startswith("image/"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only image files are allowed",
        )

    folder_check = (
        supabase.table("garment_types")
        .select("id")
        .eq("id", normalized_folder_id)
        .eq("shop_id", shop_id)
        .limit(1)
        .execute()
    )
    folder_rows = getattr(folder_check, "data", None) or []
    if not folder_rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Folder not found for this shop",
        )

    data = await file.read()
    if not data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded image file is empty",
        )

    ext = _guess_extension(file.filename, content_type)
    filename = f"{int(datetime.now().timestamp())}-{uuid4().hex[:8]}.{ext}"
    storage_path = f"{shop_id}/{normalized_folder_id}/{filename}"

    _upload_bytes_to_bucket(
        supabase=supabase,
        bucket="hero-images",
        path=storage_path,
        data=data,
        content_type=content_type,
    )

    metadata_payload = {
        "shop_id": shop_id,
        "folder_id": normalized_folder_id,
        "storage_path": storage_path,
        "original_filename": file.filename,
        "mime_type": content_type,
        "file_size_bytes": len(data),
        "width": None,
        "height": None,
    }

    result = supabase.table("hero_images").insert(metadata_payload).execute()
    rows = getattr(result, "data", None) or []
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Hero image metadata created but no response returned",
        )

    # Display thumbnail in a separate file; the original above is left untouched.
    await run_in_threadpool(store_hero_thumbnail_best_effort, supabase, storage_path, data)

    return rows[0]


@router.get("/shops/{shop_id}/catalog-images")
def list_shop_catalog_images(
    shop_id: str,
    folder_id: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    supabase = get_supabase_admin_client()

    query = (
        supabase.table("catalog_images")
        .select("*")
        .eq("shop_id", shop_id)
        .order("sort_order", desc=False)
        .order("created_at", desc=False)
    )

    if folder_id and folder_id.strip():
        query = query.eq("folder_id", folder_id.strip())

    query = query.range(offset, offset + limit - 1)

    result = query.execute()
    return getattr(result, "data", None) or []


@router.post("/shops/{shop_id}/catalog-images/upload-bulk")
async def upload_shop_catalog_images_bulk(
    shop_id: str,
    folder_id: str = Form(...),
    files: list[UploadFile] = File(...),
):
    supabase = get_supabase_admin_client()

    normalized_folder_id = _clean_text(folder_id, "folder_id")

    folder_check = (
        supabase.table("garment_types")
        .select("id")
        .eq("id", normalized_folder_id)
        .eq("shop_id", shop_id)
        .limit(1)
        .execute()
    )
    folder_rows = getattr(folder_check, "data", None) or []
    if not folder_rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Folder not found for this shop",
        )

    active_files = [file for file in files if file and (file.filename or "").strip()]
    if not active_files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one image file is required",
        )

    start_sort_order = _get_folder_start_sort_order(
        supabase=supabase,
        shop_id=shop_id,
        folder_id=normalized_folder_id,
    )

    inserted_rows: list[dict[str, Any]] = []
    sort_order = start_sort_order

    for file in active_files:
        content_type = (file.content_type or "").strip().lower() or "image/jpeg"
        if not content_type.startswith("image/"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Only image files are allowed ({file.filename})",
            )

        data = await file.read()
        if not data:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Uploaded image file is empty ({file.filename})",
            )

        ext = _guess_extension(file.filename, content_type)
        filename = f"{int(datetime.now().timestamp())}-{uuid4().hex[:8]}.{ext}"
        storage_path = f"{shop_id}/{normalized_folder_id}/{filename}"

        _upload_bytes_to_bucket(
            supabase=supabase,
            bucket="catalog-images",
            path=storage_path,
            data=data,
            content_type=content_type,
        )

        metadata_payload = {
            "shop_id": shop_id,
            "folder_id": normalized_folder_id,
            "storage_path": storage_path,
            "original_filename": file.filename,
            "mime_type": content_type,
            "file_size_bytes": len(data),
            "width": None,
            "height": None,
            "sort_order": sort_order,
            "is_active": True,
        }

        result = supabase.table("catalog_images").insert(metadata_payload).execute()
        rows = getattr(result, "data", None) or []
        if not rows:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Catalog image metadata created but no response returned ({file.filename})",
            )

        inserted_rows.append(rows[0])
        sort_order += 1

    return {
        "shop_id": shop_id,
        "folder_id": normalized_folder_id,
        "uploaded_count": len(inserted_rows),
        "items": inserted_rows,
    }


_LOOK_UPLOAD_MAX_FILES = 15
_LOOK_UPLOAD_MAX_EDGE = 1600
_LOOK_UPLOAD_TARGET_BYTES = 400 * 1024
_LOOK_UPLOAD_QUALITIES = (85, 80, 75, 70)
_LOOK_BARCODE_MAX_LENGTH = 64
_COPY_SUFFIX_RE = re.compile(r"(\s*\(\d+\)|\s*-\s*copy)$", re.IGNORECASE)


def _barcode_from_filename(filename: Optional[str]) -> str:
    name = re.split(r"[\\/]", filename or "")[-1].strip()
    if "." in name:
        name = name.rsplit(".", 1)[0]
    name = name.strip()

    while True:
        stripped = _COPY_SUFFIX_RE.sub("", name).strip()
        if stripped == name:
            return name
        name = stripped


def _compress_look_image(data: bytes) -> bytes:
    from PIL import Image, ImageOps

    image = Image.open(io.BytesIO(data))
    image.load()
    image = ImageOps.exif_transpose(image)

    if image.mode in ("RGBA", "LA", "P"):
        # Flatten transparency onto white; a plain convert("RGB") would turn it black.
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        image = background
    else:
        image = image.convert("RGB")

    image.thumbnail((_LOOK_UPLOAD_MAX_EDGE, _LOOK_UPLOAD_MAX_EDGE), Image.Resampling.LANCZOS)

    output = b""
    for quality in _LOOK_UPLOAD_QUALITIES:
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=quality, optimize=True)
        output = buf.getvalue()
        if len(output) <= _LOOK_UPLOAD_TARGET_BYTES:
            break
    return output


def _store_uploaded_look(
    supabase, *, shop_id: str, folder_id: str, barcode: str, data: bytes
) -> dict[str, Any]:
    try:
        jpeg_bytes = _compress_look_image(data)
    except Exception as exc:
        raise ValueError("not a valid image") from exc

    generation_id = str(uuid4())
    output_path = f"{shop_id}/{generation_id}/output_v{int(time.time())}.jpg"
    thumb_path = look_thumbnail_path(output_path)

    _upload_generated_output(
        supabase,
        bucket="generated-outputs",
        path=output_path,
        data=jpeg_bytes,
        content_type="image/jpeg",
        cache_control=IMMUTABLE_CACHE_SECONDS,
    )

    stored_paths = [output_path]
    try:
        _upload_generated_output(
            supabase,
            bucket="generated-outputs",
            path=thumb_path,
            data=build_thumbnail_jpeg_bytes(jpeg_bytes),
            content_type="image/jpeg",
            cache_control=IMMUTABLE_CACHE_SECONDS,
        )
        stored_paths.append(thumb_path)
    except Exception as exc:
        print(f"[admin_api] WARNING: failed to generate/upload thumbnail for {output_path}: {exc}")

    # Usually None: these uploads are already light JPEGs. Best effort: never fails the upload.
    view_path = store_look_view_copy_best_effort(
        supabase, output_path, jpeg_bytes, log_prefix="[admin_api]"
    )
    if view_path:
        stored_paths.append(view_path)

    now_iso = _utc_now_iso()
    try:
        supabase.table("generations").insert(
            {
                "id": generation_id,
                "shop_id": shop_id,
                "folder_id": folder_id,
                "hero_image_id": None,
                "fabric_image_id": None,
                "generation_type": "look",
                "status": "done",
                "output_path": output_path,
                "credits_used": 0,
                "show_on_screen": True,
                "is_hero": False,
                "prompt_used": "admin bulk upload",
                "barcode": barcode,
                "created_at": now_iso,
                "started_at": now_iso,
                "completed_at": now_iso,
            }
        ).execute()
    except Exception:
        try:
            supabase.storage.from_("generated-outputs").remove(stored_paths)
        except Exception as cleanup_exc:
            print(f"[admin_api] WARNING: failed to clean up {stored_paths}: {cleanup_exc}")
        raise

    return {"generation_id": generation_id, "size_kb": round(len(jpeg_bytes) / 1024, 1)}


def _process_look_uploads(
    supabase, *, shop_id: str, folder_id: str, uploads: list[tuple[str, bytes]]
) -> list[dict[str, Any]]:
    barcodes = [_barcode_from_filename(filename) for filename, _ in uploads]

    seen_barcodes: set[str] = set()
    candidate_barcodes = sorted({b for b in barcodes if b})
    if candidate_barcodes:
        existing_result = (
            supabase.table("generations")
            .select("barcode")
            .eq("shop_id", shop_id)
            .eq("folder_id", folder_id)
            .eq("generation_type", "look")
            .in_("barcode", candidate_barcodes)
            .execute()
        )
        for row in getattr(existing_result, "data", None) or []:
            if row.get("barcode"):
                seen_barcodes.add(row["barcode"])

    items: list[dict[str, Any]] = []
    for (filename, data), barcode in zip(uploads, barcodes):
        item: dict[str, Any] = {"filename": filename, "barcode": barcode or None}
        try:
            if not barcode:
                raise ValueError("no barcode in filename")
            if len(barcode) > _LOOK_BARCODE_MAX_LENGTH:
                raise ValueError(f"barcode longer than {_LOOK_BARCODE_MAX_LENGTH} characters")

            if barcode in seen_barcodes:
                item["status"] = "duplicate"
            else:
                if not data:
                    raise ValueError("file is empty")
                item.update(
                    _store_uploaded_look(
                        supabase,
                        shop_id=shop_id,
                        folder_id=folder_id,
                        barcode=barcode,
                        data=data,
                    )
                )
                item["status"] = "uploaded"
                seen_barcodes.add(barcode)
        except Exception as exc:
            item["status"] = "failed"
            item["error"] = str(exc)[:300] or exc.__class__.__name__
        items.append(item)

    return items


@router.post("/shops/{shop_id}/looks/upload-bulk")
async def upload_shop_looks_bulk(
    shop_id: str,
    folder_id: str = Form(...),
    files: list[UploadFile] = File(...),
):
    supabase = get_supabase_admin_client()

    normalized_folder_id = _clean_text(folder_id, "folder_id")

    folder_check = (
        supabase.table("garment_types")
        .select("id, is_active")
        .eq("id", normalized_folder_id)
        .eq("shop_id", shop_id)
        .limit(1)
        .execute()
    )
    folder_rows = getattr(folder_check, "data", None) or []
    if not folder_rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Garment type not found for this shop",
        )
    if folder_rows[0].get("is_active") is False:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Garment type is archived",
        )

    active_files = [file for file in files if file and (file.filename or "").strip()]
    if not active_files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one image file is required",
        )
    if len(active_files) > _LOOK_UPLOAD_MAX_FILES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"At most {_LOOK_UPLOAD_MAX_FILES} files are allowed per request",
        )

    uploads = [(file.filename or "", await file.read()) for file in active_files]

    items = await run_in_threadpool(
        _process_look_uploads,
        supabase,
        shop_id=shop_id,
        folder_id=normalized_folder_id,
        uploads=uploads,
    )

    return {
        "shop_id": shop_id,
        "folder_id": normalized_folder_id,
        "uploaded": sum(1 for item in items if item["status"] == "uploaded"),
        "duplicates": sum(1 for item in items if item["status"] == "duplicate"),
        "failed": sum(1 for item in items if item["status"] == "failed"),
        "items": items,
    }


# ---------------------------------------------------------------- Operations: generation logs

_ATTEMPT_LIST_COLUMNS = (
    "id, request_id, created_at, started_at, finished_at, duration_ms, shop_id, user_email, "
    "user_label, attempt_type, garment_type_name, fabric_mode, status, failed_step, "
    "credits_charged, credits_refunded, output_path, tryon_result_path, backfilled, device_label, model_id, "
    "ai_cost_inr"
)
_AI_COST_PAGE_ROWS = 1000  # PostgREST's default max rows per request
_AI_COST_MAX_PAGES = 100
# Until sql/2026-11-02_shop_image_model.sql has run, the list works without this column.
_ATTEMPT_OPTIONAL_LIST_COLUMNS = ", image_size, result_copy_path"
_ATTEMPT_OPTIONAL_LIST_COLUMN_NAMES = ("image_size", "result_copy_path")
_ATTEMPT_STATUS_FILTERS = {"succeeded", "failed", "running"}


def _parse_attempt_time(value: Optional[str], name: str) -> Optional[str]:
    if not value or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{name} must be an ISO date-time")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _stuck_before_iso() -> str:
    # Quoted inside PostgREST or() filters, so keep it free of '+'.
    return (datetime.now(timezone.utc) - attempt_log.STUCK_AFTER).strftime("%Y-%m-%dT%H:%M:%SZ")


def _apply_attempt_filters(query, *, shop_id, attempt_type, from_iso, to_iso, status_filter):
    if shop_id:
        query = query.eq("shop_id", shop_id)
    if attempt_type:
        query = query.eq("attempt_type", attempt_type)
    if from_iso:
        query = query.gte("created_at", from_iso)
    if to_iso:
        query = query.lt("created_at", to_iso)

    stuck_before = _stuck_before_iso()
    if status_filter == "succeeded":
        query = query.eq("status", "succeeded")
    elif status_filter == "failed":
        # Failed, timed out, or still open after 5 minutes (shown as timed out before the sweep).
        query = query.or_(
            f'status.in.(failed,timed_out),and(status.in.(started,running),started_at.lt."{stuck_before}")'
        )
    elif status_filter == "running":
        query = query.in_("status", list(attempt_log.OPEN_STATUSES)).gte("started_at", stuck_before)
    return query


def _count_attempts(supabase, **filters) -> int:
    query = supabase.table(attempt_log.TABLE).select("id", count="exact").limit(1)
    result = _apply_attempt_filters(query, **filters).execute()
    return int(getattr(result, "count", None) or 0)


def _ai_cost_summary(supabase, **filters) -> dict:
    """Sum of the stored ai_cost_inr (an estimate at Google list prices) for these filters, and
    that sum divided by the succeeded attempts that have a cost. Never breaks the list."""
    empty = {"ai_cost_inr": None, "ai_cost_succeeded_with_cost": 0, "ai_cost_avg_per_image_inr": None}
    try:
        total = 0.0
        with_cost = 0
        succeeded_with_cost = 0
        for page_no in range(_AI_COST_MAX_PAGES):
            start = page_no * _AI_COST_PAGE_ROWS
            query = (
                supabase.table(attempt_log.TABLE)
                .select("id, status, ai_cost_inr")
                .gt("ai_cost_inr", 0)
                .order("id", desc=False)
                .range(start, start + _AI_COST_PAGE_ROWS - 1)
            )
            rows = getattr(_apply_attempt_filters(query, **filters).execute(), "data", None) or []
            for row in rows:
                try:
                    cost = float(row.get("ai_cost_inr"))
                except (TypeError, ValueError):
                    continue
                total += cost
                with_cost += 1
                if row.get("status") == "succeeded":
                    succeeded_with_cost += 1
            if len(rows) < _AI_COST_PAGE_ROWS:
                break
        else:
            print(f"[admin_api] WARNING: AI cost tile capped at {_AI_COST_MAX_PAGES * _AI_COST_PAGE_ROWS} rows")
        return {
            "ai_cost_inr": round(total, 2) if with_cost else 0.0,
            "ai_cost_succeeded_with_cost": succeeded_with_cost,
            "ai_cost_avg_per_image_inr": round(total / succeeded_with_cost, 2) if succeeded_with_cost else None,
        }
    except Exception as exc:
        print(f"[admin_api] WARNING: AI cost tile not computed: {attempt_log.scrub(str(exc), 300)}")
        return empty


def _shop_names(supabase, shop_ids: list[str]) -> dict[str, str]:
    if not shop_ids:
        return {}
    result = supabase.table("shops").select("id, name").in_("id", shop_ids).execute()
    return {str(row["id"]): row.get("name") for row in (getattr(result, "data", None) or [])}


@router.get("/shop-names")
def list_shop_names():
    """Lightweight id + name list (for filters)."""
    supabase = get_supabase_admin_client()
    result = supabase.table("shops").select("id, name").order("name", desc=False).limit(1000).execute()
    return [{"id": row["id"], "name": row.get("name")} for row in (getattr(result, "data", None) or [])]


@router.get("/attempts")
def list_generation_attempts(
    shop_id: Optional[str] = Query(default=None),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    attempt_type: Optional[str] = Query(default=None),
    from_: Optional[str] = Query(default=None, alias="from"),
    to: Optional[str] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=15, ge=1, le=50),
):
    supabase = get_supabase_admin_client()

    status_filter = (status_filter or "").strip().lower() or None
    if status_filter == "all":
        status_filter = None
    if status_filter and status_filter not in _ATTEMPT_STATUS_FILTERS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid status filter")
    attempt_type = (attempt_type or "").strip() or None
    if attempt_type == "all":
        attempt_type = None
    if attempt_type and attempt_type not in attempt_log.ATTEMPT_TYPES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid attempt type")
    shop_id = (shop_id or "").strip() or None
    if shop_id == "all":
        shop_id = None
    if shop_id and not attempt_log.valid_uuid(shop_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid shop_id")

    base_filters = {
        "shop_id": shop_id,
        "attempt_type": attempt_type,
        "from_iso": _parse_attempt_time(from_, "from"),
        "to_iso": _parse_attempt_time(to, "to"),
    }

    offset = (page - 1) * page_size
    try:
        def _fetch_page(columns: str):
            query = (
                supabase.table(attempt_log.TABLE)
                .select(columns, count="exact")
                .order("created_at", desc=True)
                .range(offset, offset + page_size - 1)
            )
            return _apply_attempt_filters(query, status_filter=status_filter, **base_filters).execute()

        try:
            result = _fetch_page(_ATTEMPT_LIST_COLUMNS + _ATTEMPT_OPTIONAL_LIST_COLUMNS)
        except Exception as exc:
            if not any(name in str(exc) for name in _ATTEMPT_OPTIONAL_LIST_COLUMN_NAMES):
                raise
            print(f"[admin_api] WARNING: generation_attempts columns missing: {attempt_log.scrub(str(exc), 300)}")
            result = _fetch_page(_ATTEMPT_LIST_COLUMNS)

        # Tiles: same shop / type / dates, every status.
        all_count = _count_attempts(supabase, status_filter=None, **base_filters)
        succeeded_count = _count_attempts(supabase, status_filter="succeeded", **base_filters)
        failed_count = _count_attempts(supabase, status_filter="failed", **base_filters)
        ai_cost = _ai_cost_summary(supabase, status_filter=None, **base_filters)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to fetch generation logs: {attempt_log.scrub(str(exc), 300)}",
        ) from exc

    rows = getattr(result, "data", None) or []
    total = int(getattr(result, "count", None) or 0)
    names = _shop_names(supabase, sorted({str(row["shop_id"]) for row in rows if row.get("shop_id")}))

    result_paths = [row.get("output_path") or row.get("tryon_result_path") for row in rows]
    sign_paths: list[str] = []
    for path in result_paths:
        if path:
            sign_paths.extend([look_thumbnail_path(path), path])
    signed = sign_existing_paths("generated-outputs", sorted(set(sign_paths)), expires_in=3600) if sign_paths else {}
    # Try-on rows without a stored result: the admin-only small copy, while it is kept.
    copy_paths = [
        None if path else (row.get("result_copy_path") if tryon_results.is_copy_path(row.get("result_copy_path")) else None)
        for row, path in zip(rows, result_paths)
    ]
    wanted_copies = sorted({path for path in copy_paths if path})
    signed_copies = (
        sign_existing_paths(tryon_results.BUCKET, wanted_copies, expires_in=tryon_results.SIGNED_URL_SECONDS)
        if wanted_copies
        else {}
    )

    now = datetime.now(timezone.utc)
    items = []
    for row, path, copy_path in zip(rows, result_paths, copy_paths):
        thumb_url = None
        if path:
            thumb_url = signed.get(look_thumbnail_path(path)) or signed.get(path)
        elif copy_path:
            thumb_url = signed_copies.get(copy_path)
        items.append(
            {
                **{
                    key: value
                    for key, value in row.items()
                    if key not in ("output_path", "tryon_result_path", "result_copy_path")
                },
                "raw_status": row.get("status"),
                "status": attempt_log.effective_status(row, now),
                "shop_name": names.get(str(row.get("shop_id") or "")),
                "has_result": bool(path or copy_path),
                "thumb_url": thumb_url,
            }
        )

    finished = succeeded_count + failed_count
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "summary": {
            "attempts": all_count,
            "succeeded": succeeded_count,
            "failed": failed_count,
            "running": max(0, all_count - finished),
            "success_rate": round(succeeded_count * 100.0 / finished, 1) if finished else None,
            **ai_cost,
        },
    }


@router.get("/attempts/{attempt_id}")
def get_generation_attempt(attempt_id: str):
    if not attempt_log.valid_uuid(attempt_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attempt not found")
    supabase = get_supabase_admin_client()

    result = supabase.table(attempt_log.TABLE).select("*").eq("id", attempt_id).limit(1).execute()
    rows = getattr(result, "data", None) or []
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attempt not found")
    row = rows[0]

    # Look try-on's input is a generated look; every other hero is a shop hero image.
    hero_bucket = "generated-outputs" if row.get("attempt_type") == "look_tryon" else "hero-images"
    hero_path = row.get("hero_path")
    fabric_inputs = row.get("fabric_inputs") if isinstance(row.get("fabric_inputs"), list) else []
    fabric_paths = [str(item.get("storage_path")) for item in fabric_inputs if isinstance(item, dict) and item.get("storage_path")]
    output_paths = [path for path in (row.get("output_path"), row.get("tryon_result_path")) if path]

    signed_hero = sign_existing_paths(hero_bucket, [hero_path]) if hero_path else {}
    signed_fabrics = sign_existing_paths("fabric-images", sorted(set(fabric_paths))) if fabric_paths else {}
    signed_outputs = sign_existing_paths("generated-outputs", output_paths) if output_paths else {}
    copy_path = row.get("result_copy_path") if tryon_results.is_copy_path(row.get("result_copy_path")) else None
    signed_copy = (
        sign_existing_paths(tryon_results.BUCKET, [copy_path], expires_in=tryon_results.SIGNED_URL_SECONDS)
        if copy_path
        else {}
    )

    shop_name = None
    if row.get("shop_id"):
        shop_name = _shop_names(supabase, [str(row["shop_id"])]).get(str(row["shop_id"]))

    return {
        **row,
        "raw_status": row.get("status"),
        "status": attempt_log.effective_status(row),
        "shop_name": shop_name,
        "hero_url": signed_hero.get(hero_path) if hero_path else None,
        "fabric_inputs": [
            {**item, "url": signed_fabrics.get(str(item.get("storage_path"))) if item.get("storage_path") else None}
            for item in fabric_inputs
            if isinstance(item, dict)
        ],
        "output_url": signed_outputs.get(row["output_path"]) if row.get("output_path") else None,
        "tryon_result_url": signed_outputs.get(row["tryon_result_path"]) if row.get("tryon_result_path") else None,
        # Admin-only small copy of a try-on result (deleted automatically after the retention period).
        "result_copy_url": signed_copy.get(copy_path) if copy_path else None,
        "result_retention_days": get_settings().TRYON_RESULT_RETENTION_DAYS,
        # Tokens and INR per token type ("split"), or "old" for rows priced before the split.
        "ai_cost_breakdown": attempt_log.ai_cost_breakdown(row),
    }
