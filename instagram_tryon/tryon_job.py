"""The customer try-on itself, run in the BACKEND process (a FastAPI background task started by
POST /ig-tryon/session/{code}/submit), never in the worker.

selfie + the post's jewellery picture -> Nano Banana 2.1 (1K) -> WhatsApp template
(send_tryon_result) -> session 'sent'. On any failure after the charge: one refund (same charge
key = the session id) and session 'failed' with a short error code.

SELFIE RULES: the selfie and the generated image live only in memory, in this job's own
variables. They are never written to disk, storage, the database or a log line, and every
reference is dropped when the job ends, success or failure. Phone numbers are only logged masked.

Must not import whatsapp_state or whatsapp_watcher (the retired bot).
"""
from __future__ import annotations

import base64
import io
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

import attempt_log
import tryon_credits
from instagram_tryon import prompts
from instagram_tryon import sessions
from instagram_tryon.whatsapp import mask_phone, send_tryon_result
from supabase_client import get_supabase_admin_client, retry_once

LOG = "[ig_tryon]"
ATTEMPT_TYPE = "ig_tryon"
ENDPOINT = "ig_tryon_page"
MODEL_ID = "gemini-nano-banana-2.1"
IMAGE_SIZE = "1K"
POSTS_BUCKET = "instagram-posts"

# A session still 'generating' this long after its lead was created was lost (e.g. the backend
# restarted mid-job): it is failed and refunded. Far above the slowest real job (~6 minutes).
STUCK_AFTER = timedelta(minutes=15)
SWEEP_EVERY_SECONDS = 300

# Short error codes saved on ig_tryon_sessions.error and shown to the page (GET .../status).
NO_CREDITS = "no credits"
NOT_ON_WHATSAPP = "not_on_whatsapp"
WHATSAPP_FAILED = "whatsapp_failed"
PIECE_UNAVAILABLE = "piece_unavailable"
AI_FAILED = "ai_failed"
TIMEOUT = "timeout"
CHARGE_FAILED = "charge_failed"
INTERNAL = "internal"
AI_CODES = ("ai_busy", "ai_blocked", "ai_no_image")
PUBLIC_ERROR_CODES = frozenset(
    {NO_CREDITS, NOT_ON_WHATSAPP, WHATSAPP_FAILED, PIECE_UNAVAILABLE, AI_FAILED, TIMEOUT, CHARGE_FAILED, INTERNAL, *AI_CODES}
)

# Meta Cloud API error 131026 "Message undeliverable": the number is not on WhatsApp.
_NOT_ON_WHATSAPP_CODES = ("131026",)

# Session ids whose job runs in THIS process right now (the stuck sweep never touches them).
_running: set[str] = set()
_running_lock = threading.Lock()


@dataclass
class TryonJob:
    session_id: str
    shop_id: str
    shop_name: str
    lead_id: str
    phone: str  # normalised 91XXXXXXXXXX
    source_frame_path: str
    prompt: str
    credits_charged: int
    attempt: Any
    selfie: Optional[bytes]  # in memory only; set to None as soon as it is no longer needed
    selfie_mime: str = "image/jpeg"


def tryon_prompt(piece_type: Optional[str]) -> str:
    placement = prompts.TRYON_PLACEMENT.get(str(piece_type or "").strip().lower()) or prompts.TRYON_PLACEMENT["other"]
    return f"{prompts.TRYON_IMAGE_ORDER} {prompts.TRYON_BASE} {placement}"


def public_error(code: Any) -> Optional[str]:
    """Only known short codes leave the backend; anything else (e.g. a DM error text) is hidden."""
    if not code:
        return None
    return code if code in PUBLIC_ERROR_CODES else INTERNAL


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _rows(result: Any) -> list[dict]:
    data = getattr(result, "data", None)
    return data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])


def _ai_fields(ai_info: dict) -> dict:
    return {key: value for key, value in ai_info.items() if key != "no_image_step"}


def whatsapp_error_code(exc: BaseException) -> str:
    text = str(exc)
    if any(f"code={code}" in text or f'"code":{code}' in text or f'"code": {code}' in text for code in _NOT_ON_WHATSAPP_CODES):
        return NOT_ON_WHATSAPP
    return WHATSAPP_FAILED


def _to_jpeg(data: bytes, mime: str) -> tuple[bytes, str]:
    """Smaller upload to WhatsApp. In memory only; the original is used if conversion fails."""
    if (mime or "").lower() in ("image/jpeg", "image/jpg"):
        return data, "image/jpeg"
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as image:
            buf = io.BytesIO()
            image.convert("RGB").save(buf, format="JPEG", quality=90)
            return buf.getvalue(), "image/jpeg"
    except Exception:
        return data, mime or "image/png"


def _generate(prompt: str, images: list[tuple[bytes, str]], ai_info: dict) -> tuple[bytes, str]:
    """The existing web try-on Gemini helper (one retry for a busy service, never after a
    timeout), with this feature's fixed model and size."""
    import tryon_api

    response = tryon_api._call_gemini_tryon(prompt, images, model_id=MODEL_ID, ai_info=ai_info, image_size=IMAGE_SIZE)
    return base64.b64decode(response.result_b64), response.result_mime


def _mark(client: Any, session_id: str, payload: dict) -> Optional[list[dict]]:
    """Final status, only while the session is still 'generating'. None if the update failed."""
    try:
        return _rows(
            retry_once(
                lambda: client.table(sessions.TABLE)
                .update(payload)
                .eq("id", session_id)
                .eq("status", "generating")
                .execute()
            )
        )
    except Exception as exc:
        print(f"{LOG} session={session_id}: status update failed ({type(exc).__name__})", flush=True)
        return None


def fail_and_refund(
    client: Any, *, session_id: str, shop_id: str, error: str, credits_charged: Optional[int]
) -> Optional[int]:
    """Session 'failed' + ONE refund. If someone else already finished the session (the stuck
    sweep, or the job itself), nothing is refunded here. The refund RPC is keyed by the session id
    and refunds at most once in the database too. credits_charged None = not known here (the RPC
    refunds only what was really charged). Returns what to log as credits_refunded."""
    marked = _mark(client, session_id, {"status": "failed", "error": error, "completed_at": _utc_now().isoformat()})
    if marked is not None and not marked:
        print(f"{LOG} session={session_id}: already finished elsewhere, no refund here", flush=True)
        return None
    if credits_charged == 0:
        return 0  # nothing was charged (the credit SQL was not run yet)
    return tryon_credits.refund(client, shop_id=shop_id, charge_key=session_id)


def run(
    job: TryonJob,
    *,
    client_factory: Optional[Callable[[], Any]] = None,
    generate: Optional[Callable[[str, list[tuple[bytes, str]], dict], tuple[bytes, str]]] = None,
    send: Optional[Callable[..., str]] = None,
) -> str:
    """Never raises. Returns the session's final status ('sent' or 'failed')."""
    client_factory = client_factory or get_supabase_admin_client
    generate = generate or _generate
    send = send or send_tryon_result
    with _running_lock:
        _running.add(job.session_id)
    attempt = job.attempt or attempt_log.NULL_ATTEMPT
    ai_info: dict[str, Any] = {}
    reference: Optional[bytes] = None
    result: Optional[bytes] = None
    step, error = "upload", PIECE_UNAVAILABLE
    client = None
    try:
        client = client_factory()
        attempt.running()
        try:
            data = retry_once(lambda: client.storage.from_(POSTS_BUCKET).download(job.source_frame_path))
            if not isinstance(data, (bytes, bytearray)) or not data:
                raise RuntimeError("empty reference picture")
            reference = bytes(data)
            data = None

            step, error = "ai_call", AI_FAILED
            result, mime = generate(job.prompt, [(job.selfie, job.selfie_mime), (reference, "image/jpeg")], ai_info)
            job.selfie = None  # the selfie is not needed any more
            reference = None
            result, mime = _to_jpeg(result, mime)

            step, error = "whatsapp", WHATSAPP_FAILED
            message_id = send(job.phone, result, mime, job.shop_name, job.lead_id)
        except Exception as exc:
            if step == "ai_call":
                code = getattr(exc, "error_code", None)
                error = code if code in AI_CODES else (ai_info.get("no_image_step") or AI_FAILED)
                if error not in AI_CODES:
                    error = AI_FAILED
                failed_step = error if error in ("ai_blocked", "ai_no_image") else "ai_call"
            elif step == "whatsapp":
                error = whatsapp_error_code(exc)
                failed_step = "unknown"
            else:
                failed_step = "upload"
            refunded = fail_and_refund(
                client, session_id=job.session_id, shop_id=job.shop_id, error=error, credits_charged=job.credits_charged
            )
            attempt.fail(
                failed_step,
                user_message=f"Instagram try-on failed: {error}",
                error=exc,
                credits_refunded=refunded,
                **_ai_fields(ai_info),
            )
            print(f"{LOG} session={job.session_id} failed: {error} (refunded {refunded})", flush=True)
            return "failed"

        # The message went out: from here on nothing is refunded.
        marked = _mark(client, job.session_id, {"status": "sent", "error": None, "completed_at": _utc_now().isoformat()})
        if marked is not None and not marked:
            print(f"{LOG} session={job.session_id}: sent, but the session was already finished elsewhere", flush=True)
        attempt.succeed(user_message=f"Sent on WhatsApp (message {message_id or '?'})", **_ai_fields(ai_info))
        print(f"{LOG} session={job.session_id} sent to={mask_phone(job.phone)}", flush=True)
        return "sent"
    except Exception as exc:  # pragma: no cover - last resort (e.g. no database client at all)
        print(f"{LOG} session={job.session_id} crashed ({type(exc).__name__})", flush=True)
        if client is not None:
            fail_and_refund(
                client, session_id=job.session_id, shop_id=job.shop_id, error=INTERNAL, credits_charged=job.credits_charged
            )
        attempt.fail("unknown", error=exc)
        return "failed"
    finally:
        job.selfie = None
        reference = None
        result = None
        with _running_lock:
            _running.discard(job.session_id)


# ---------------------------------------------------------------- lost jobs

def _parse_time(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def expire_if_stuck(client: Any, session: dict, now: Optional[datetime] = None) -> bool:
    """A 'generating' session whose job is gone (not running here, lead older than STUCK_AFTER):
    failed 'timeout' + one refund. Returns True if it did that. Never raises."""
    session_id = str(session.get("id") or "")
    if session.get("status") != "generating" or not session_id:
        return False
    with _running_lock:
        if session_id in _running:
            return False
    try:
        rows = _rows(
            retry_once(
                lambda: client.table("tryon_leads").select("id, consented_at").eq("session_id", session_id).limit(1).execute()
            )
        )
        started = _parse_time(rows[0].get("consented_at")) if rows else None
        if started is None or (now or _utc_now()) - started < STUCK_AFTER:
            return False
        refunded = fail_and_refund(
            client,
            session_id=session_id,
            shop_id=str(session.get("shop_id") or ""),
            error=TIMEOUT,
            credits_charged=None,
        )
        print(f"{LOG} session={session_id} was stuck generating: failed + refunded ({refunded})", flush=True)
        return True
    except Exception as exc:
        print(f"{LOG} session={session_id}: stuck check failed ({type(exc).__name__})", flush=True)
        return False


def sweep_stuck(client: Any, now: Optional[datetime] = None) -> int:
    rows = _rows(
        retry_once(
            lambda: client.table(sessions.TABLE).select("id, shop_id, status").eq("status", "generating").limit(50).execute()
        )
    )
    return sum(1 for row in rows if expire_if_stuck(client, row, now))


_RENDER_ENV_NAMES = ("RENDER", "RENDER_SERVICE_ID", "RENDER_INSTANCE_ID")


def start_stuck_sweeper(env: Optional[dict] = None) -> Optional[threading.Thread]:
    """Every 5 minutes, on Render only: a local backend (live database!) never sweeps real shops'
    sessions. Never raises."""
    env = os.environ if env is None else env
    if not any(str(env.get(name) or "").strip() for name in _RENDER_ENV_NAMES):
        print(f"{LOG} stuck try-on sweep: off (not on Render)", flush=True)
        return None

    def _loop() -> None:
        while True:
            time.sleep(SWEEP_EVERY_SECONDS)
            try:
                count = sweep_stuck(get_supabase_admin_client())
                if count:
                    print(f"{LOG} stuck try-on sweep: {count} session(s) failed + refunded", flush=True)
            except Exception as exc:
                print(f"{LOG} stuck try-on sweep failed ({type(exc).__name__})", flush=True)

    try:
        thread = threading.Thread(target=_loop, name="ig-tryon-stuck-sweep", daemon=True)
        thread.start()
        print(f"{LOG} stuck try-on sweep: on (every {SWEEP_EVERY_SECONDS // 60} min)", flush=True)
        return thread
    except Exception as exc:
        print(f"{LOG} stuck try-on sweep not started ({type(exc).__name__})", flush=True)
        return None
