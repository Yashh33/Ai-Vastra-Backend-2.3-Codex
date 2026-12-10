"""Admin only: re-queue one Instagram post so the worker prepares it again.

- POST /admin/instagram/posts/{post_id}/requeue  -> {"id", "status": "pending", "previous_status"}
  Sets status 'pending' and clears error. Refused (409) while the post is 'preparing' (a worker
  is on it; a stuck one is put back automatically after 15 minutes) or when is_overridden is set.

Same protection as admin_api.py (X-Admin-Secret). Touches only that one instagram_posts row.
Must not import whatsapp_state or whatsapp_watcher (the retired bot).
"""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status

from admin_deps import verify_admin_secret
from supabase_client import get_supabase_admin_client

TABLE = "instagram_posts"

router = APIRouter(
    prefix="/admin/instagram/posts",
    tags=["Admin", "Instagram"],
    dependencies=[Depends(verify_admin_secret)],
)


def _rows(result: Any) -> list[dict]:
    data = getattr(result, "data", None)
    return data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])


def requeue_post_row(client: Any, post_id: str) -> dict:
    try:
        post_id = str(uuid.UUID(str(post_id)))
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid post id") from None

    rows = _rows(client.table(TABLE).select("id, status, is_overridden").eq("id", post_id).limit(1).execute())
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Post not found")
    row = rows[0]
    previous = str(row.get("status") or "")
    if previous == "preparing":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This post is being prepared right now. Try again in a few minutes.",
        )
    if row.get("is_overridden"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This post is overridden, so it is not prepared automatically.",
        )

    # Only if nothing changed in between (a worker could have claimed it a moment ago).
    changed = _rows(
        client.table(TABLE)
        .update({"status": "pending", "error": None})
        .eq("id", post_id)
        .eq("status", previous)
        .execute()
    )
    if not changed:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The post changed just now. Try again.")
    return {"id": post_id, "status": "pending", "previous_status": previous}


@router.post("/{post_id}/requeue")
def requeue_post(post_id: str) -> dict:
    return requeue_post_row(get_supabase_admin_client(), post_id)
