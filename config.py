from functools import lru_cache
from typing import NamedTuple

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    APP_ENV: str = "development"

    SUPABASE_URL: str
    SUPABASE_SERVICE_ROLE_KEY: str

    GEMINI_API_KEY: str
    GEMINI_IMAGE_MODEL_ID: str = "gemini-3.1-flash-image-preview"
    # Output size of every generated image (looks and try-ons), for every model.
    GEMINI_IMAGE_SIZE: str = "1K"
    # Time limit for one Gemini call (looks and try-ons). Optional; the default is fine.
    GEMINI_TIMEOUT_SECONDS: float = Field(default=150, gt=0)
    # Days a small copy of each web try-on result is kept for the admin (then deleted by the worker).
    TRYON_RESULT_RETENTION_DAYS: int = Field(default=7, ge=1)
    # Hours every finished web try-on is kept for the shop (GET /tryon/recent), then deleted by the worker.
    TRYON_SHOP_RESULT_HOURS: int = Field(default=24, ge=1)

    # Single source of truth for the credit/image ratio. A future ratio
    # change (e.g. perception pricing) is a one-line edit here.
    CREDITS_PER_IMAGE: int = Field(default=50, gt=0)
    # WhatsApp shadow-shop opening trial, expressed in images (not credits).
    WHATSAPP_FREE_IMAGES: int = Field(default=3, ge=0)
    WORKER_POLL_INTERVAL_SECONDS: float = Field(default=3, gt=0)
    # Worker only: "false" switches off the background fill-in of thumbnails / view copies for
    # existing pictures. Unset or anything else = on.
    PICTURE_BACKFILL_ENABLED: str = Field(default="true")
    # Worker only: the backfill does no work while the worker uses more memory than this (MB).
    # Blank or unreadable = 320.
    PICTURE_BACKFILL_MAX_MEMORY_MB: str = Field(default="320")

    # Used by /admin endpoints. Keep this long and private.
    ADMIN_PANEL_SECRET: str = Field(default="")

    # WhatsApp Cloud API (Meta Graph API)
    WHATSAPP_ACCESS_TOKEN: str = Field(default="")
    WHATSAPP_PHONE_NUMBER_ID: str = Field(default="")
    WHATSAPP_VERIFY_TOKEN: str = Field(default="")
    WHATSAPP_GRAPH_VERSION: str = Field(default="v25.0")
    # "false" turns the WhatsApp completion watcher off (always do this locally:
    # the local database is the live one). Unset or anything else = on.
    WHATSAPP_WATCHER_ENABLED: str = Field(default="true")
    # The old WhatsApp bot (menu flow + completion watcher) is retired. Only "true" turns it
    # back on; unset or anything else = the number serves Instagram try-on (instagram_tryon/).
    WHATSAPP_OLD_BOT_ENABLED: str = Field(default="false")
    # Approved WhatsApp template that carries a try-on result (image header, shop name in the
    # body, quick replies "Show details" and "Try another piece").
    WHATSAPP_TRYON_TEMPLATE_NAME: str = Field(default="tryon_result")
    WHATSAPP_TRYON_TEMPLATE_LANG: str = Field(default="en")

    # Shop that holds the fixed-garment-menu master templates (one
    # hero_folders row + one hero_images row per garment type).
    MASTER_SHOP_ID: str = Field(default="")

    # Razorpay (shared by React checkout and WhatsApp payment links)
    RAZORPAY_KEY_ID: str = Field(default="")
    RAZORPAY_KEY_SECRET: str = Field(default="")
    RAZORPAY_WEBHOOK_SECRET: str = Field(default="")

    # fal.ai (SAM 3 segmentation). Never log or return this.
    FAL_KEY: str = Field(default="")

    # Instagram try-on: Meta "Instagram API with Instagram Login" (graph.instagram.com).
    # Empty = the admin "Connect Instagram" flow answers with a clear "not configured" message.
    INSTAGRAM_APP_ID: str = Field(default="")
    # Secret: never log it, never return it. Also signs the connect "state" value.
    INSTAGRAM_APP_SECRET: str = Field(default="")
    # https://<live backend URL>/instagram/connect/callback (must match the Meta app exactly)
    INSTAGRAM_REDIRECT_URI: str = Field(default="")
    INSTAGRAM_GRAPH_VERSION: str = Field(default="v25.0")
    # Where the owner's browser goes back to after connecting (the admin panel's base URL).
    ADMIN_PANEL_URL: str = Field(default="")
    # The word Meta sends when verifying GET /webhook/instagram. Empty = no comment DMs are sent.
    INSTAGRAM_VERIFY_TOKEN: str = Field(default="")
    # Public web app address; the comment DM links to TRYON_PUBLIC_BASE_URL + "/t/" + code.
    # Empty = no comment DMs are sent (logged).
    TRYON_PUBLIC_BASE_URL: str = Field(default="")
    # "false" turns off the public "Check your DM" reply under the comment. Anything else = on.
    IG_PUBLIC_COMMENT_REPLY: str = Field(default="true")
    # Worker only: cheap Gemini text+vision model that picks the best picture of an Instagram post.
    IG_FRAME_PICK_MODEL_ID: str = Field(default="gemini-3.1-flash-lite")
    # Worker only: "false" switches off preparing Instagram posts. Unset or anything else = on.
    IG_POST_PREP_ENABLED: str = Field(default="true")
    # Worker only: no new post is started while the worker uses more memory than this (MB).
    # Blank = the same limit as PICTURE_BACKFILL_MAX_MEMORY_MB.
    IG_POST_PREP_MAX_MEMORY_MB: str = Field(default="")
    # Backend + worker: true = also draw an AI "model image" (the piece worn by a model) for each
    # Instagram post. Off by default (cost): a post is ready once its picture is picked. The
    # customer try-on only ever uses the picked picture, so it works either way.
    IG_MODEL_IMAGE_ENABLED: bool = Field(default=False)
    # Worker: true = the worker prepares new Instagram posts itself (downloads the post, cuts video
    # frames, AI picks the picture). Off by default: the shop uploads one photo of the piece per
    # post from the shop app's Instagram tab instead.
    IG_AUTO_PREP_ENABLED: bool = Field(default=False)
    # Backend only: extra browser origins allowed by CORS, comma-separated (e.g. the public web
    # app that serves /t/<code>: "https://try.example.com"). Added to the built-in list in main.py.
    EXTRA_CORS_ORIGINS: str = Field(default="")
    # Backend only: comma-separated phone numbers (e.g. +919099282473, the owner's own number for
    # testing) that skip the per-phone daily try-on limit on /t/<code>. Credits are still charged
    # and the shop's own daily limit still applies. Never logged in full.
    TRYON_LIMIT_EXEMPT_PHONES: str = Field(default="")

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator("IG_MODEL_IMAGE_ENABLED", "IG_AUTO_PREP_ENABLED", mode="before")
    @classmethod
    def _blank_is_false(cls, value):
        # "IG_MODEL_IMAGE_ENABLED=" (blank, as in .env.example) means off, never a startup error.
        # Same for IG_AUTO_PREP_ENABLED.
        if value is None or (isinstance(value, str) and not value.strip()):
            return False
        return value

    @property
    def SUPABASE_JWKS_URL(self) -> str:
        return self.SUPABASE_URL.rstrip("/") + "/auth/v1/.well-known/jwks.json"


# The only models a shop can be set to: id -> (label, short label).
# The admin panel keeps the same labels in src/lib/imageModels.ts.
IMAGE_MODELS: dict[str, tuple[str, str]] = {
    "gemini-nano-banana-2.1": ("Nano Banana 2.1", "NB 2.1"),
    "gemini-3.1-flash-image-preview": ("Nano Banana 2", "NB 2"),
}


class GeminiPrice(NamedTuple):
    """USD per 1M tokens."""

    input: float
    image_output: float
    text_output: float  # text and "thinking" output


# AI cost for the Operations log: USD per 1M tokens, from Google's Gemini API pricing page
# (standard paid tier, Nov 2026). A model not listed here gets ai_cost_inr = null; never a guess.
# Update these numbers when Google changes prices; the logic does not need to change.
GEMINI_PRICES_USD_PER_1M: dict[str, GeminiPrice] = {
    "gemini-nano-banana-2.1": GeminiPrice(input=1.50, image_output=30.00, text_output=7.50),
    "gemini-3.1-flash-image-preview": GeminiPrice(input=0.50, image_output=60.00, text_output=3.00),
    "gemini-3.1-flash-image": GeminiPrice(input=0.50, image_output=60.00, text_output=3.00),
    # Text-only model (Instagram picture pick): any output is text, so both output rates match.
    "gemini-3.1-flash-lite": GeminiPrice(input=0.25, image_output=1.50, text_output=1.50),
}
USD_TO_INR = 84.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
