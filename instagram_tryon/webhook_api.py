"""Instagram webhook (Meta "Instagram API with Instagram Login").

- GET  /webhook/instagram: Meta's verification (hub.mode / hub.verify_token / hub.challenge).
- POST /webhook/instagram: X-Hub-Signature-256 (HMAC-SHA256 of the raw body with
  INSTAGRAM_APP_SECRET) is checked first; a wrong or missing one gets 403. Then 200 at once,
  and the events are handled in a background task (instagram_tryon.comments).

Must not import whatsapp_state or whatsapp_watcher (the retired bot).
"""
from __future__ import annotations

import hashlib
import hmac
import json

from fastapi import APIRouter, BackgroundTasks, Query, Request
from fastapi.responses import PlainTextResponse

from config import get_settings
from instagram_tryon import comments

router = APIRouter(tags=["Instagram"])
LOG = comments.LOG


def signature_ok(raw_body: bytes, header: str | None, secret: str | None) -> bool:
    secret = str(secret or "").strip()
    header = str(header or "").strip()
    if not secret or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[len("sha256="):].strip().lower())


@router.get("/webhook/instagram")
def verify_instagram_webhook(
    hub_mode: str = Query(default="", alias="hub.mode"),
    hub_verify_token: str = Query(default="", alias="hub.verify_token"),
    hub_challenge: str = Query(default="", alias="hub.challenge"),
):
    configured = str(get_settings().INSTAGRAM_VERIFY_TOKEN or "").strip()
    if not configured:
        print(f"{LOG} WARNING: verification refused: INSTAGRAM_VERIFY_TOKEN is not set", flush=True)
    elif hub_mode == "subscribe" and hmac.compare_digest(hub_verify_token.encode(), configured.encode()):
        print(f"{LOG} webhook verified by Meta", flush=True)
        return PlainTextResponse(hub_challenge)
    return PlainTextResponse(content="Forbidden", status_code=403)


@router.post("/webhook/instagram")
async def receive_instagram_webhook(request: Request, background_tasks: BackgroundTasks):
    raw = await request.body()
    secret = get_settings().INSTAGRAM_APP_SECRET
    if not signature_ok(raw, request.headers.get("x-hub-signature-256"), secret):
        reason = "INSTAGRAM_APP_SECRET not set" if not str(secret or "").strip() else "bad or missing signature"
        print(f"{LOG} rejected POST: {reason}", flush=True)
        return PlainTextResponse(content="Forbidden", status_code=403)
    try:
        body = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        print(f"{LOG} signed body is not JSON: ignored", flush=True)
        return {"status": "ok"}
    background_tasks.add_task(comments.handle_webhook_body, body)
    return {"status": "ok"}
