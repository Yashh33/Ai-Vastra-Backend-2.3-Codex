import os
import threading

from cachetools import TTLCache
from dotenv import dotenv_values
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse

from admin_api import router as admin_router
import attempt_log
from attempt_log import AttemptLogMiddleware
from attempt_log import flush as flush_attempt_log
from attempt_logs_api import router as attempt_logs_router
from auth_deps import CurrentShopContext, get_current_shop_context
from config import get_settings
import credit_balance
from folders_api import router as folders_router
from garment_types_api import router as garment_types_router
from generations_api import router as generations_router
from images_api import router as images_router
from instagram_tryon.connect_api import admin_router as instagram_admin_router
from instagram_tryon.connect_api import public_router as instagram_public_router
from instagram_tryon.connect_api import install_access_log_redaction as install_instagram_access_log_redaction
from instagram_tryon.webhook_api import router as instagram_webhook_router
from instagram_tryon.posts_admin_api import router as instagram_posts_admin_router
from instagram_tryon.shop_admin_api import router as instagram_shop_admin_router
from instagram_tryon.public_api import router as instagram_tryon_public_router
from instagram_tryon.shop_api import router as instagram_shop_router
from instagram_tryon import tryon_job as instagram_tryon_job
from payments_api import router as payments_router
from prompt_library_api import router as prompt_library_router
import queue_health
from segment_api import router as segment_router
from supabase_client import (
    CONNECTION_PROBLEM_DETAIL,
    TRANSIENT_ERROR_TYPES,
    caused_by_connection_problem,
    get_supabase_admin_client,
)
from tryon_api import router as tryon_router
from whatsapp_api import router as whatsapp_router
from whatsapp_watcher import start_completion_watcher

app = FastAPI(title="Ai Vastra Backend")

# Added first so it sits innermost (inside GZip): it must see the uncompressed JSON.
app.add_middleware(AttemptLogMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=1000)

_CORS_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://192.168.1.9:5173",
    "http://192.168.1.7:5173",
    "https://ai-vastra-reactjs-demo-2-2-codex.onrender.com",
    "https://screen.mytryonai.in",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
]


def extra_cors_origins(value: str | None) -> list[str]:
    """EXTRA_CORS_ORIGINS: comma-separated origins (e.g. the public web app serving /t/<code>)."""
    origins = []
    for item in str(value or "").split(","):
        origin = item.strip().rstrip("/")
        if origin and origin != "*" and origin not in origins:
            origins.append(origin)
    return origins


app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS
    + [o for o in extra_cors_origins(get_settings().EXTRA_CORS_ORIGINS) if o not in _CORS_ORIGINS],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-Id", "Content-Disposition"],
)


def _connection_problem_response(request: Request, exc: BaseException) -> JSONResponse:
    # Logged on the attempt row (for generation requests) with the real cause.
    attempt_log.from_request(request).note_error(exc)
    print(f"[main] connection problem on {request.url.path}: {type(exc).__name__}")
    return JSONResponse(status_code=503, content={"detail": CONNECTION_PROBLEM_DETAIL})


@app.exception_handler(HTTPException)
async def _http_exception(request: Request, exc: HTTPException):
    # AI failures (tryon_api.AiFailure): the plain-string "detail" plus "error_code" beside it.
    # Never turned into the connection-problem text: that is only for our database / storage.
    error_code = getattr(exc, "error_code", None)
    if error_code:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail, "error_code": error_code},
            headers=getattr(exc, "headers", None),
        )
    # "Failed to fetch ..." (500) raised from a dropped connection: 503, so the app can say "try again".
    if exc.status_code >= 500 and exc.status_code != 503 and caused_by_connection_problem(exc):
        return _connection_problem_response(request, exc)
    return await http_exception_handler(request, exc)


async def _transient_error(request: Request, exc: Exception):
    # A dropped database / storage connection nothing caught: 503, not 500.
    return _connection_problem_response(request, exc)


for _error_type in TRANSIENT_ERROR_TYPES:
    app.add_exception_handler(_error_type, _transient_error)


app.include_router(folders_router)
app.include_router(garment_types_router)
app.include_router(images_router)
app.include_router(generations_router)
app.include_router(tryon_router)
app.include_router(admin_router)
app.include_router(prompt_library_router)
app.include_router(whatsapp_router)
app.include_router(payments_router)
app.include_router(segment_router)
app.include_router(attempt_logs_router)
app.include_router(instagram_admin_router)
app.include_router(instagram_public_router)
app.include_router(instagram_webhook_router)
app.include_router(instagram_posts_admin_router)
app.include_router(instagram_shop_admin_router)  # admin panel "Instagram" tab
app.include_router(instagram_tryon_public_router)  # public /ig-tryon/* for the /t/<code> page
app.include_router(instagram_shop_router)  # the shop app's own Instagram tab (/shop/instagram/*)
install_instagram_access_log_redaction()  # the callback's one-time code never reaches the access log


@app.on_event("shutdown")
def _flush_attempt_log() -> None:
    # Don't lose queued attempt-log writes on a deploy/restart.
    flush_attempt_log(timeout=5.0)


@app.on_event("startup")
def _start_ig_tryon_stuck_sweep() -> None:
    # On Render only: fails + refunds Instagram try-ons left 'generating' by a restart.
    instagram_tryon_job.start_stuck_sweeper()


@app.on_event("startup")
async def _start_whatsapp_completion_watcher() -> None:
    # The old bot's completion watcher runs only if the old bot is switched back on
    # (WHATSAPP_OLD_BOT_ENABLED=true) AND the watcher is not switched off.
    settings = get_settings()
    watcher_off = (settings.WHATSAPP_WATCHER_ENABLED or "").strip().lower() == "false"
    old_bot_on = (settings.WHATSAPP_OLD_BOT_ENABLED or "").strip().lower() == "true"
    mode = (
        "OLD bot (WHATSAPP_OLD_BOT_ENABLED=true)"
        if old_bot_on
        else "Instagram try-on (old bot retired, watcher not started)"
    )
    if watcher_off:
        print(f"WhatsApp mode: {mode}; WhatsApp watcher disabled (WHATSAPP_WATCHER_ENABLED=false)")
    elif old_bot_on:
        print(f"WhatsApp mode: {mode}; starting the old completion watcher")
        start_completion_watcher()
    else:
        print(f"WhatsApp mode: {mode}")


@app.get("/health")
def health():
    settings = get_settings()

    return {
        "status": "ok",
        "app_env": settings.APP_ENV,
        "credits_per_generation": settings.CREDITS_PER_IMAGE,
        "supabase_configured": bool(
            settings.SUPABASE_URL and settings.SUPABASE_SERVICE_ROLE_KEY
        ),
        "gemini_api_configured": bool(settings.GEMINI_API_KEY),
        "gemini_image_model_id": settings.GEMINI_IMAGE_MODEL_ID,
        "whatsapp_configured": bool(
            settings.WHATSAPP_ACCESS_TOKEN and settings.WHATSAPP_PHONE_NUMBER_ID
        ),
    }


# Environment variables the live service needs. Variables with safe defaults
# (APP_ENV, GEMINI_IMAGE_MODEL_ID, CREDITS_PER_IMAGE, WHATSAPP_FREE_IMAGES,
# WORKER_POLL_INTERVAL_SECONDS, WHATSAPP_GRAPH_VERSION) are deliberately not listed.
_HEALTHZ_REQUIRED_ENV = (
    "SUPABASE_URL",
    "SUPABASE_SERVICE_ROLE_KEY",
    "GEMINI_API_KEY",
    "ADMIN_PANEL_SECRET",
    "WHATSAPP_ACCESS_TOKEN",
    "WHATSAPP_PHONE_NUMBER_ID",
    "WHATSAPP_VERIFY_TOKEN",
    "MASTER_SHOP_ID",
    "RAZORPAY_KEY_ID",
    "RAZORPAY_KEY_SECRET",
    "RAZORPAY_WEBHOOK_SECRET",
    "FAL_KEY",
)


@app.get("/healthz", include_in_schema=False)
def healthz():
    """Render health check: no auth, no database access. Reports only the NAMES
    of missing environment variables, never their values."""
    # Same sources Settings uses: the process environment, then a local .env file.
    dotenv_file = dotenv_values(".env") if os.path.exists(".env") else {}
    missing = [
        name
        for name in _HEALTHZ_REQUIRED_ENV
        if not (os.environ.get(name) or dotenv_file.get(name) or "").strip()
    ]
    if missing:
        return JSONResponse(status_code=500, content={"ok": False, "missing": missing})
    return {"ok": True}


@app.get("/healthz/queue", include_in_schema=False)
def healthz_queue():
    """Alarm link for the uptime monitor only (NEVER Render's Health Check Path): 200 {"ok": true}
    or 503 {"ok": false, "reasons": [...]}. No auth; counts and reason words only. Cached 60 s."""
    status_code, body = queue_health.cached_result(get_supabase_admin_client)
    return JSONResponse(status_code=status_code, content=body)


_me_shop_summary_cache: TTLCache = TTLCache(maxsize=1000, ttl=60)
_me_shop_summary_lock = threading.Lock()


def _get_shop_summary(shop_id: str) -> dict:
    """Shop name, header text and module switches (cached 60 s). The balance is never cached: see
    _get_credits_balance."""
    with _me_shop_summary_lock:
        cached = _me_shop_summary_cache.get(shop_id)
        if cached is not None:
            return cached

    shop_name = None
    header_display_text = None
    fabrics_enabled = True
    ig_enabled = False

    try:
        supabase = get_supabase_admin_client()

        # "*": works before and after sql/2026-12-11_instagram_shop_self_serve.sql (fabrics_enabled).
        shop_result = (
            supabase.table("shops")
            .select("*")
            .eq("id", shop_id)
            .execute()
        )
        shop_rows = getattr(shop_result, "data", None) or []
        if shop_rows:
            shop_name = shop_rows[0].get("name")
            header_display_text = shop_rows[0].get("header_display_text")
            fabrics_enabled = shop_rows[0].get("fabrics_enabled") is not False
            ig_enabled = shop_rows[0].get("ig_enabled") is True
    except Exception:
        shop_name = None
        header_display_text = None

    summary = {
        "shop_name": shop_name,
        "header_display_text": header_display_text,
        "fabrics_enabled": fabrics_enabled,
        "ig_enabled": ig_enabled,
    }

    with _me_shop_summary_lock:
        _me_shop_summary_cache[shop_id] = summary

    return summary


def _get_credits_balance(shop_id: str) -> int:
    """The ledger total (get_shop_credit_balance), read fresh on every call. If the RPC fails:
    the newest ledger row's balance_after, as before; if that fails too, 0, as before."""
    try:
        supabase = get_supabase_admin_client()
        value = credit_balance.rpc_balance(supabase, shop_id)
        return value if value is not None else credit_balance.latest_ledger_balance(supabase, shop_id)
    except Exception:
        return 0


@app.get("/me")
def me(current: CurrentShopContext = Depends(get_current_shop_context)):
    summary = _get_shop_summary(current.shop_id)

    return {
        "auth_user_id": current.auth_user_id,
        "email": current.email,
        "shop_id": current.shop_id,
        "role": current.role,
        "shop_name": summary["shop_name"],
        "header_display_text": summary["header_display_text"],
        # Module switches: the app shows the Fabrics / Instagram tabs only when on.
        "fabrics_enabled": summary["fabrics_enabled"],
        "ig_enabled": summary["ig_enabled"],
        "credits_balance": _get_credits_balance(current.shop_id),
    }
