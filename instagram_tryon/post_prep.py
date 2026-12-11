"""Prepare Instagram posts for try-on (worker only, on its own background thread).

IG_AUTO_PREP_ENABLED (default false) switches all of this off: the shop uploads one photo of the
piece per post from the shop app instead (shop_api.py), and the worker then claims no post at all
(no download, no frames, no pick or model-image call). Only the stuck-post sweep keeps running.
When a post this worker prepares becomes 'ready', comments held on it are released
(comments.release_held_comments).

For each instagram_posts row in status 'pending' (inserted by the comment webhook):
1. claim it: 'pending' -> 'preparing' in ONE conditional update, so two workers can never take
   the same post. A row with is_overridden = true (the admin swapped in a shop photo) is claimed
   only when source_frame_path is set, and goes straight to step 5 from that saved picture: no
   Instagram read, no download, no pick, and source_frame_path is never replaced;
2. read the post from Instagram with the shop's own token (never logged): save permalink,
   caption and media_type on the row;
3. build candidate pictures (max 10): IMAGE -> the picture; CAROUSEL_ALBUM -> each child picture
   (a child video gives its cover); VIDEO / REELS -> the cover plus 8 evenly spaced frames, cut
   with FFmpeg (imageio-ffmpeg's own binary) from the video downloaded to a temp folder
   (max 150 MB, 60 s) that is always deleted afterwards;
4. ONE call to a cheap Gemini text+vision model (IG_FRAME_PICK_MODEL_ID) picks the best picture,
   the piece type and an optional crop; confidence < 0.4 or nothing usable -> 'failed'
   "no clear jewellery image". The chosen picture (cropped with 10% padding, never smaller than
   256 px) is saved as instagram-posts/<shop_id>/<post_id>/frame.jpg;
5. only when IG_MODEL_IMAGE_ENABLED is true: Nano Banana 2.1 (1K) draws the piece worn by a
   model, with that frame as the only reference image, saved as
   instagram-posts/<shop_id>/<post_id>/model.jpg. Status 'ready'. When it is false (the
   default) the post is 'ready' right after step 4 with model_image_path empty: no image model
   call, no 'ig_model_image' attempt. A swapped post then just checks its saved picture.

Customer photos are never involved. The shop is never charged credits; the AI cost of each call
is logged in generation_attempts (attempt types 'ig_frame_pick' and 'ig_model_image').

A post stuck in 'preparing' for over 15 minutes (a crashed run) goes back to 'pending' once; the
error column carries a "stuck once" note so that a second stuck run sets 'failed'. Any error ->
'failed' with a short error text (never a token, never a URL).

Never delays or breaks look generation: its own thread, its own database client, one post at a
time, nothing started while the worker is at its job limit or above the memory limit.
Must not import whatsapp_state or whatsapp_watcher (the retired bot).
"""
from __future__ import annotations

import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

import ai_call
import attempt_log
import process_memory
from config import get_settings
from instagram_tryon import instagram_oauth as ig
from instagram_tryon import prompts

LOG = "[ig_post_prep]"
TABLE = "instagram_posts"
BUCKET = "instagram-posts"
ENDPOINT = "worker:ig_post_prep"

MODEL_IMAGE_MODEL_ID = "gemini-nano-banana-2.1"
MODEL_IMAGE_SIZE = "1K"
ATTEMPT_PICK = "ig_frame_pick"
ATTEMPT_MODEL_IMAGE = "ig_model_image"

STUCK_AFTER = timedelta(minutes=15)
STUCK_MARK = "stuck once"
SWEEP_EVERY_SECONDS = 120
POLL_SECONDS = 15.0
MEMORY_WAIT_SECONDS = 30.0
BUSY_WAIT_SECONDS = 5.0
AFTER_POST_SECONDS = 1.0
AUTO_PREP_OFF_WAIT_SECONDS = 60.0
CLAIM_LOOKAHEAD = 5

MAX_CANDIDATES = 10
VIDEO_FRAMES = 8
MAX_VIDEO_BYTES = 150 * 1024 * 1024
VIDEO_TIMEOUT_SECONDS = 60.0
MAX_IMAGE_BYTES = 8 * 1024 * 1024
IMAGE_TIMEOUT_SECONDS = 30.0
FFMPEG_TIMEOUT_SECONDS = 30.0
MAX_PIXELS = 40_000_000

PICK_MAX_EDGE = 1024  # what the pick model sees
WORK_MAX_EDGE = 1536  # the kept copy, the saved frame and the generation reference
MIN_CROP_PX = 256
CROP_PADDING = 0.10
MIN_CONFIDENCE = 0.4

NO_CLEAR_IMAGE = "no clear jewellery image"
UNREADABLE_PICK = "the picture pick answer could not be read"
ERROR_MAX = 300
DEFAULT_MAX_MEMORY_MB = 320.0


class PrepError(Exception):
    """A failure whose message is already safe to store on the row (no token, no URL)."""


@dataclass
class Candidate:
    label: str  # e.g. "image", "child 2", "cover", "frame 3"
    work: bytes  # JPEG, long side <= WORK_MAX_EDGE
    small: bytes  # JPEG, long side <= PICK_MAX_EDGE


@dataclass
class Pick:
    best_index: int
    piece_type: str
    confidence: float
    crop: Optional[tuple[float, float, float, float]]
    reason: str


# ---------------------------------------------------------------- settings


def enabled(value: Optional[str]) -> bool:
    """IG_POST_PREP_ENABLED: "false" (any case) switches it off; unset or anything else = on."""
    return str(value if value is not None else "true").strip().lower() != "false"


def auto_prep_enabled() -> bool:
    """IG_AUTO_PREP_ENABLED (default false): the worker prepares new posts itself."""
    return bool(get_settings().IG_AUTO_PREP_ENABLED)


def model_image_enabled() -> bool:
    """IG_MODEL_IMAGE_ENABLED (default false): also draw the AI model image for each post."""
    return bool(get_settings().IG_MODEL_IMAGE_ENABLED)


def max_memory_mb(value: Any, fallback: Any = None) -> float:
    """IG_POST_PREP_MAX_MEMORY_MB; blank or unreadable -> fallback (the backfill limit) -> 320."""
    for candidate in (value, fallback):
        try:
            parsed = float(str(candidate).strip())
        except (TypeError, ValueError):
            continue
        if parsed > 0:
            return parsed
    return DEFAULT_MAX_MEMORY_MB


# ---------------------------------------------------------------- small helpers


def _rows(result: Any) -> list[dict]:
    data = getattr(result, "data", None)
    return data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


_URL = re.compile(r"(?i)\b(?:https?|ftp)://\S+")


def safe_error(text: Any, *secrets: Optional[str]) -> str:
    """Short error text for the row: secrets, tokens and every URL removed."""
    cleaned = _URL.sub("[url]", str(text or "").strip() or "error")
    cleaned = ig.scrub(cleaned, *secrets, limit=1000)
    return (attempt_log.scrub(cleaned, ERROR_MAX) or "error").strip()


def _upload_options() -> dict:
    # Fresh dict per call: storage3 pops keys from the dict it gets. Retries overwrite the file.
    return {"content-type": "image/jpeg", "upsert": "true"}


# ---------------------------------------------------------------- 1. claim / stuck reset


_CLAIM_COLUMNS = "id, shop_id, ig_media_id, is_overridden, source_frame_path, piece_type"


def claim_next(client: Any) -> Optional[dict]:
    """Oldest pending post, moved to 'preparing' by one conditional update (WHERE id = .. AND
    status = 'pending' AND is_overridden = <as read>): only one worker can win it. Swapped-image
    posts (is_overridden, with a source_frame_path) come first: an admin is waiting for them.
    Overridden posts without a source_frame_path are never claimed. None if nothing to do."""
    for overridden in (True, False):
        query = client.table(TABLE).select(_CLAIM_COLUMNS).eq("status", "pending").eq("is_overridden", overridden)
        if overridden:
            query = query.not_.is_("source_frame_path", "null")
        candidates = _rows(query.order("created_at", desc=False).limit(CLAIM_LOOKAHEAD).execute())
        for row in candidates:
            won = _rows(
                client.table(TABLE)
                .update({"status": "preparing"})
                .eq("id", row["id"])
                .eq("status", "pending")
                .eq("is_overridden", overridden)
                .execute()
            )
            if won:
                return {**row, **won[0]}
    return None


def reset_stuck(client: Any, now: Optional[datetime] = None) -> tuple[int, int]:
    """Posts 'preparing' for over 15 minutes: back to 'pending' the first time (error gets the
    "stuck once" note), 'failed' the second time. Returns (requeued, failed)."""
    cutoff = ((now or _utc_now()) - STUCK_AFTER).isoformat()
    stuck = _rows(
        client.table(TABLE)
        .select("id, error")
        .eq("status", "preparing")
        .lt("updated_at", cutoff)
        .execute()
    )
    requeued = failed = 0
    for row in stuck:
        second = str(row.get("error") or "").startswith(STUCK_MARK)
        payload = (
            {"status": "failed", "error": "preparing got stuck twice (over 15 minutes each)"}
            if second
            else {"status": "pending", "error": f"{STUCK_MARK}: preparing took over 15 minutes, tried again"}
        )
        changed = _rows(
            client.table(TABLE)
            .update(payload)
            .eq("id", row["id"])
            .eq("status", "preparing")
            .lt("updated_at", cutoff)
            .execute()
        )
        if changed:
            failed += 1 if second else 0
            requeued += 0 if second else 1
    return requeued, failed


# ---------------------------------------------------------------- 2. downloads (never log a URL)


def _check_url(url: Any) -> str:
    url = str(url or "").strip()
    if not url.lower().startswith("https://"):
        raise PrepError("Instagram gave no usable link")
    return url


def download_bytes(url: str, *, max_bytes: int = MAX_IMAGE_BYTES, timeout: float = IMAGE_TIMEOUT_SECONDS) -> bytes:
    """One picture into memory, streaming; stops past max_bytes or after timeout seconds."""
    buf = bytearray()
    _stream(url, max_bytes=max_bytes, timeout=timeout, what="picture", write=buf.extend)
    return bytes(buf)


def download_to_file(url: str, path: str, *, max_bytes: int = MAX_VIDEO_BYTES, timeout: float = VIDEO_TIMEOUT_SECONDS) -> int:
    """A video onto disk, streaming; stops past max_bytes or after timeout seconds. Returns the size."""
    with open(path, "wb") as handle:
        return _stream(url, max_bytes=max_bytes, timeout=timeout, what="video", write=handle.write)


def _stream(url: str, *, max_bytes: int, timeout: float, what: str, write: Callable[[bytes], Any]) -> int:
    import httpx

    url = _check_url(url)
    deadline = time.monotonic() + timeout
    size = 0
    try:
        with httpx.stream("GET", url, timeout=min(timeout, 20.0), follow_redirects=True) as response:
            if response.status_code >= 400:
                raise PrepError(f"{what} download failed (HTTP {response.status_code})")
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise PrepError(f"{what} is over {max_bytes // (1024 * 1024)} MB")
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise PrepError(f"{what} is over {max_bytes // (1024 * 1024)} MB")
                if time.monotonic() > deadline:
                    raise PrepError(f"{what} download took over {timeout:g} s")
                write(chunk)
    except PrepError:
        raise
    except Exception as exc:  # httpx errors carry the URL: never pass them on
        raise PrepError(f"{what} download failed ({type(exc).__name__})") from None
    return size


# ---------------------------------------------------------------- 3. pictures


def _open_bounded(data: bytes, max_edge: int):
    """Decoded, upright RGB picture, JPEGs decoded in draft mode near max_edge. Raises for a
    picture that is not readable or is over MAX_PIXELS."""
    from PIL import Image, ImageOps

    image = Image.open(io.BytesIO(data))
    if image.width * image.height > MAX_PIXELS:
        raise PrepError("picture is too large")
    try:
        image.draft("RGB", (max_edge, max_edge))
    except Exception:
        pass
    image = ImageOps.exif_transpose(image)
    return image.convert("RGB")


def _fit_jpeg(image, max_edge: int, quality: int = 90) -> bytes:
    from PIL import Image

    if max(image.size) > max_edge:
        image = image.copy()
        image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def prepare_candidate(data: bytes, label: str) -> Optional[Candidate]:
    """Kept copy (<= 1536 px) and the copy the pick model sees (<= 1024 px). None if unreadable."""
    try:
        image = _open_bounded(data, WORK_MAX_EDGE)
        work = _fit_jpeg(image, WORK_MAX_EDGE, quality=92)
        small = _fit_jpeg(image, PICK_MAX_EDGE, quality=85)
        return Candidate(label=label, work=work, small=small)
    except Exception as exc:
        print(f"{LOG} skipped {label}: not a readable picture ({type(exc).__name__})", flush=True)
        return None


def _children(media: dict) -> list[dict]:
    children = media.get("children")
    if isinstance(children, dict):
        children = children.get("data")
    return [child for child in children if isinstance(child, dict)] if isinstance(children, list) else []


def candidate_sources(media: dict) -> tuple[list[tuple[str, str]], Optional[str]]:
    """([(label, picture link)], video link or None) for one post, before any download."""
    media_type = str(media.get("media_type") or "").upper()
    pictures: list[tuple[str, str]] = []
    video: Optional[str] = None
    if media_type == "IMAGE":
        if media.get("media_url"):
            pictures.append(("image", str(media["media_url"])))
    elif media_type == "CAROUSEL_ALBUM":
        for index, child in enumerate(_children(media), start=1):
            child_type = str(child.get("media_type") or "").upper()
            url = child.get("thumbnail_url") if child_type == "VIDEO" else child.get("media_url")
            if url:
                pictures.append((f"child {index}", str(url)))
    elif media_type in ("VIDEO", "REELS"):
        if media.get("thumbnail_url"):
            pictures.append(("cover", str(media["thumbnail_url"])))
        video = str(media["media_url"]) if media.get("media_url") else None
    return pictures[:MAX_CANDIDATES], video


def build_candidates(
    media: dict,
    *,
    download_image: Callable[[str], bytes] = download_bytes,
    extract_frames: Optional[Callable[[str, int], list[bytes]]] = None,
    prepare: Callable[[bytes, str], Optional[Candidate]] = prepare_candidate,
) -> list[Candidate]:
    """Max 10 usable candidates. A picture or a video that cannot be read is skipped (logged,
    never its link); the post fails later only if nothing usable is left."""
    extract_frames = extract_frames or extract_video_frames
    pictures, video = candidate_sources(media)
    out: list[Candidate] = []
    for label, url in pictures:
        try:
            candidate = prepare(download_image(url), label)
        except PrepError as exc:
            print(f"{LOG} skipped {label}: {exc}", flush=True)
            continue
        if candidate is not None:
            out.append(candidate)
    room = MAX_CANDIDATES - len(out)
    if video and room > 0:
        try:
            frames = extract_frames(video, min(VIDEO_FRAMES, room))
        except PrepError as exc:
            print(f"{LOG} video frames skipped: {exc}", flush=True)
            frames = []
        except Exception as exc:
            print(f"{LOG} video frames skipped: {type(exc).__name__}", flush=True)
            frames = []
        for index, data in enumerate(frames[:room], start=1):
            candidate = prepare(data, f"frame {index}")
            if candidate is not None:
                out.append(candidate)
    return out[:MAX_CANDIDATES]


# ---------------------------------------------------------------- video frames (FFmpeg)

_DURATION = re.compile(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")


def ffmpeg_exe() -> str:
    """imageio-ffmpeg ships its own FFmpeg binary: nothing to install on Render."""
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def parse_duration(ffmpeg_stderr: Any) -> Optional[float]:
    text = ffmpeg_stderr.decode("utf-8", "replace") if isinstance(ffmpeg_stderr, bytes) else str(ffmpeg_stderr or "")
    match = _DURATION.search(text)
    if not match:
        return None
    hours, minutes, seconds = match.groups()
    total = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    return total if total > 0 else None


def frame_times(duration: Optional[float], count: int) -> list[float]:
    """count evenly spaced moments, each in the middle of its slice (never the very first or last
    frame, which are often black). Unknown duration: the first frame only."""
    if not duration or duration <= 0 or count <= 0:
        return [0.0]
    return [round(duration * (index + 0.5) / count, 3) for index in range(count)]


def extract_video_frames(
    video_url: str,
    count: int = VIDEO_FRAMES,
    *,
    download: Callable[..., int] = download_to_file,
    run: Callable[..., Any] = subprocess.run,
    exe: Optional[Callable[[], str]] = None,
) -> list[bytes]:
    """Download the video to a temp folder (max 150 MB, 60 s), cut count frames, return them as
    JPEG bytes. The temp folder is always deleted, whatever happens."""
    folder = tempfile.mkdtemp(prefix="ig_prep_")
    try:
        video_path = os.path.join(folder, "video.mp4")
        download(video_url, video_path)
        binary = (exe or ffmpeg_exe)()
        probe = run(
            [binary, "-hide_banner", "-nostdin", "-i", video_path],
            capture_output=True,
            timeout=FFMPEG_TIMEOUT_SECONDS,
            check=False,
        )
        times = frame_times(parse_duration(getattr(probe, "stderr", b"")), count)
        frames: list[bytes] = []
        for index, moment in enumerate(times):
            out_path = os.path.join(folder, f"frame_{index}.jpg")
            try:
                run(
                    [
                        binary, "-hide_banner", "-loglevel", "error", "-nostdin", "-threads", "1",
                        "-ss", f"{moment:.3f}", "-i", video_path, "-frames:v", "1", "-q:v", "2", "-y", out_path,
                    ],
                    capture_output=True,
                    timeout=FFMPEG_TIMEOUT_SECONDS,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                print(f"{LOG} frame {index + 1}: FFmpeg took over {FFMPEG_TIMEOUT_SECONDS:g} s, skipped", flush=True)
                continue
            if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                with open(out_path, "rb") as handle:
                    frames.append(handle.read())
        return frames
    finally:
        shutil.rmtree(folder, ignore_errors=True)


# ---------------------------------------------------------------- 4. the pick


_PIECE_ALIASES = {"earring": "earrings", "necklaces": "necklace", "rings": "ring", "bangles": "bangle", "sets": "set"}


def _strip_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _clean_crop(value: Any) -> Optional[tuple[float, float, float, float]]:
    """[x1, y1, x2, y2] as 0-1 fractions with x1 < x2 and y1 < y2, else None (no crop).
    Values outside 0-1 (e.g. pixels or a 0-1000 scale) are refused, never guessed."""
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        numbers = [float(item) for item in value]
    except (TypeError, ValueError):
        return None
    if any(math.isnan(n) or n < 0 or n > 1 for n in numbers):
        return None
    x1, y1, x2, y2 = numbers
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1, y1, x2, y2)


def parse_pick(text: Any, count: int) -> Pick:
    """The pick model's JSON answer. Raises PrepError(UNREADABLE_PICK) for anything that is not
    an object with a valid best_index. A missing or unreadable confidence counts as 0."""
    try:
        data = json.loads(_strip_fences(str(text or "")))
    except (TypeError, ValueError):
        raise PrepError(UNREADABLE_PICK) from None
    if isinstance(data, list) and len(data) == 1:
        data = data[0]
    if not isinstance(data, dict):
        raise PrepError(UNREADABLE_PICK)
    index = data.get("best_index")
    if isinstance(index, bool) or not isinstance(index, (int, float)) or int(index) != index:
        raise PrepError(UNREADABLE_PICK)
    index = int(index)
    if not 0 <= index < count:
        raise PrepError(UNREADABLE_PICK)
    piece = str(data.get("piece_type") or "").strip().lower()
    piece = _PIECE_ALIASES.get(piece, piece)
    if piece not in prompts.PIECE_TYPES:
        piece = "other"
    try:
        confidence = float(data.get("confidence"))
        if math.isnan(confidence):
            confidence = 0.0
    except (TypeError, ValueError):
        confidence = 0.0
    return Pick(
        best_index=index,
        piece_type=piece,
        confidence=min(1.0, max(0.0, confidence)),
        crop=_clean_crop(data.get("crop")),
        reason=str(data.get("reason") or "").strip()[:200],
    )


def _grow(low: float, high: float, need: float, limit: int) -> tuple[float, float]:
    """Widen [low, high] around its centre to at least need, then shift it inside [0, limit]."""
    if high - low < need:
        centre = (low + high) / 2
        low, high = centre - need / 2, centre + need / 2
    if low < 0:
        high, low = high - low, 0.0
    if high > limit:
        low, high = low - (high - limit), float(limit)
    return max(0.0, low), min(float(limit), high)


def crop_box(width: int, height: int, crop: tuple[float, float, float, float]) -> tuple[int, int, int, int]:
    """Pixel box (left, top, right, bottom) for a 0-1 crop: 10% of the box's own size added on
    every side, at least 256 px wide and high (or the whole side if the picture is smaller),
    always inside the picture."""
    x1, y1, x2, y2 = crop
    left, right = x1 * width, x2 * width
    top, bottom = y1 * height, y2 * height
    pad_x, pad_y = (right - left) * CROP_PADDING, (bottom - top) * CROP_PADDING
    left, right = _grow(left - pad_x, right + pad_x, min(MIN_CROP_PX, width), width)
    top, bottom = _grow(top - pad_y, bottom + pad_y, min(MIN_CROP_PX, height), height)
    box = [math.floor(left), math.floor(top), math.ceil(right), math.ceil(bottom)]
    box[0], box[1] = max(0, box[0]), max(0, box[1])
    box[2], box[3] = min(width, box[2]), min(height, box[3])
    return box[0], box[1], box[2], box[3]


def make_frame_jpeg(data: bytes, crop: Optional[tuple[float, float, float, float]]) -> bytes:
    """The saved frame: the chosen picture, cropped if a crop was given, as JPEG."""
    image = _open_bounded(data, WORK_MAX_EDGE)
    if crop:
        image = image.crop(crop_box(image.width, image.height, crop))
    return _fit_jpeg(image, WORK_MAX_EDGE, quality=92)


def model_image_prompt(piece_type: Optional[str]) -> str:
    piece = piece_type if piece_type in prompts.MODEL_IMAGE_FRAMING else "other"
    return f"{prompts.MODEL_IMAGE_BASE}\n\n{prompts.MODEL_IMAGE_FRAMING[piece]}\n\n{prompts.MODEL_IMAGE_ALWAYS}"


def pick_prompt(count: int) -> str:
    return prompts.FRAME_PICK_PROMPT.format(count=count, last_index=max(0, count - 1))


def response_text(response: Any) -> str:
    try:
        text = getattr(response, "text", None)
        if text:
            return str(text)
    except Exception:
        pass
    pieces = []
    for candidate in getattr(response, "candidates", None) or []:
        for part in getattr(getattr(candidate, "content", None), "parts", None) or []:
            if getattr(part, "text", None):
                pieces.append(str(part.text))
    return "".join(pieces)


def to_jpeg(data: bytes) -> bytes:
    from PIL import Image

    image = Image.open(io.BytesIO(data))
    image.load()
    buf = io.BytesIO()
    image.convert("RGB").save(buf, format="JPEG", quality=90)
    return buf.getvalue()


# ---------------------------------------------------------------- the runner


class PostPrep:
    """One post at a time. Dependencies are passed in, so tests use fakes for all of them:
    client_factory -> Supabase client of the calling thread; with_retry(fn) runs a DB call with
    the worker's one transport retry; generate_image is worker.call_gemini_image_generation."""

    def __init__(
        self,
        *,
        client_factory: Callable[[], Any],
        gemini: Any,
        generate_image: Callable[..., tuple],
        with_retry: Optional[Callable[[Callable[[], Any]], Any]] = None,
        jobs_in_flight: Callable[[], int] = lambda: 0,
        busy_at: int = 3,
        max_memory: float = DEFAULT_MAX_MEMORY_MB,
        memory_mb: Callable[[], Optional[float]] = process_memory.rss_mb,
        read_media: Callable[..., dict] = ig.read_media,
        candidates_for: Callable[[dict], list[Candidate]] = build_candidates,
        sleep: Callable[[float], Any] = time.sleep,
        release_held: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.client_factory = client_factory
        self.gemini = gemini
        self.generate_image = generate_image
        self.with_retry = with_retry or (lambda fn: fn())
        self.jobs_in_flight = jobs_in_flight
        self.busy_at = busy_at
        self.max_memory = max_memory
        self.memory_mb = memory_mb
        self.read_media = read_media
        self.candidates_for = candidates_for
        self.sleep = sleep
        self.release_held = release_held
        self._last_sweep = float("-inf")
        self._auto_prep_off_logged = False
        self._memory_paused = False

    # ------------------------------------------------------------ db helpers
    def _db(self, fn: Callable[[Any], Any]) -> Any:
        return self.with_retry(lambda: fn(self.client_factory()))

    def _update(self, post_id: str, payload: dict) -> list[dict]:
        """Only while the row is still ours ('preparing'): a re-queue or reset is never overwritten."""
        return _rows(
            self._db(
                lambda client: client.table(TABLE).update(payload).eq("id", post_id).eq("status", "preparing").execute()
            )
        )

    def _upload(self, path: str, data: bytes) -> None:
        self._db(lambda client: client.storage.from_(BUCKET).upload(path, data, _upload_options()))

    def _token(self, shop_id: str) -> str:
        rows = _rows(
            self._db(
                lambda client: client.table("instagram_accounts")
                .select("access_token")
                .eq("shop_id", shop_id)
                .is_("disconnected_at", "null")
                .limit(1)
                .execute()
            )
        )
        token = str(rows[0].get("access_token") or "").strip() if rows else ""
        if not token:
            raise PrepError("Instagram account not connected")
        return token

    # ------------------------------------------------------------ one post
    def process(self, post: dict) -> str:
        """Prepare one claimed post. Never raises: ends 'ready' or 'failed'. Returns the status."""
        if post.get("is_overridden"):
            return self.process_overridden(post)
        post_id, shop_id = str(post["id"]), str(post["shop_id"])
        token: Optional[str] = None
        candidates: list[Candidate] = []
        try:
            token = self._token(shop_id)
            try:
                media = self.read_media(str(post.get("ig_media_id") or ""), token)
            except ig.InstagramApiError as exc:
                raise PrepError(f"Instagram post could not be read: {exc}") from None
            self._update(
                post_id,
                {
                    "permalink": media.get("permalink"),
                    "caption": media.get("caption"),
                    "media_type": media.get("media_type"),
                },
            )

            candidates = self.candidates_for(media)
            if not candidates:
                raise PrepError(NO_CLEAR_IMAGE)
            print(f"{LOG} post={post_id}: {len(candidates)} candidate picture(s)", flush=True)

            pick = self._pick(shop_id, candidates)
            if pick.confidence < MIN_CONFIDENCE:
                raise PrepError(NO_CLEAR_IMAGE)

            frame = make_frame_jpeg(candidates[pick.best_index].work, pick.crop)
            candidates = []  # free the other pictures before the image generation
            frame_path = f"{shop_id}/{post_id}/frame.jpg"
            self._upload(frame_path, frame)
            self._update(post_id, {"source_frame_path": frame_path, "piece_type": pick.piece_type})

            model_path = self._model_image(shop_id, post_id, frame, pick.piece_type)
            return self._mark_ready(shop_id, post_id, model_path, pick.piece_type)
        except Exception as exc:
            message = str(exc) if isinstance(exc, PrepError) else f"{type(exc).__name__}: {exc}"
            error = safe_error(message, token)
            print(f"{LOG} post={post_id} failed: {error}", flush=True)
            try:
                self._update(post_id, {"status": "failed", "error": error})
            except Exception as mark_exc:
                print(f"{LOG} post={post_id}: could not mark failed: {safe_error(mark_exc, token)}", flush=True)
            return "failed"
        finally:
            candidates = []  # noqa: F841
            token = None

    def process_overridden(self, post: dict) -> str:
        """A post whose picture the admin swapped: check the saved source_frame_path and, only
        when IG_MODEL_IMAGE_ENABLED, draw the model image from it (same prompt, same cost logging,
        no credits). No Instagram read, no download, no pick; source_frame_path and piece_type
        are never changed here."""
        post_id, shop_id = str(post["id"]), str(post["shop_id"])
        try:
            frame_path = str(post.get("source_frame_path") or "").strip()
            if not frame_path:
                raise PrepError("swapped picture is missing")
            try:
                saved = self._db(lambda client: client.storage.from_(BUCKET).download(frame_path))
            except Exception as exc:
                raise PrepError(f"swapped picture could not be read ({type(exc).__name__})") from None
            try:
                frame = make_frame_jpeg(saved, None)
            except Exception:
                raise PrepError("swapped picture is not a readable picture") from None
            piece_type = str(post.get("piece_type") or "other")
            print(f"{LOG} post={post_id}: swapped picture, no picture pick ({piece_type})", flush=True)

            model_path = self._model_image(shop_id, post_id, frame, piece_type)
            return self._mark_ready(shop_id, post_id, model_path, f"swapped picture, {piece_type}")
        except Exception as exc:
            message = str(exc) if isinstance(exc, PrepError) else f"{type(exc).__name__}: {exc}"
            error = safe_error(message)
            print(f"{LOG} post={post_id} failed: {error}", flush=True)
            try:
                self._update(post_id, {"status": "failed", "error": error})
            except Exception as mark_exc:
                print(f"{LOG} post={post_id}: could not mark failed: {safe_error(mark_exc)}", flush=True)
            return "failed"

    def _pick(self, shop_id: str, candidates: list[Candidate]) -> Pick:
        from google.genai import types

        model_id = get_settings().IG_FRAME_PICK_MODEL_ID
        prompt = pick_prompt(len(candidates))
        contents: list[Any] = [prompt]
        for index, candidate in enumerate(candidates):
            contents.append(f"Image {index}")
            contents.append(types.Part.from_bytes(data=candidate.small, mime_type="image/jpeg"))

        attempt = attempt_log.begin(ATTEMPT_PICK, ENDPOINT, shop_id=shop_id, model_id=model_id, prompt_text=prompt, credits_charged=0)
        started = attempt_log.utc_now()
        attempt.running(ai_started_at=started)
        try:
            response = ai_call.call_with_retry(
                lambda: self.gemini.models.generate_content(
                    model=model_id,
                    contents=contents,
                    config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0),
                ),
                retry_on_timeout=True,
                label="ig_post_prep",
            )
        except Exception as exc:
            attempt.fail("ai_call", error=exc, ai_finished_at=attempt_log.utc_now())
            raise PrepError(f"picture pick AI call failed ({type(exc).__name__})") from None
        fields = attempt_log.ai_response_fields(response, model_id)
        fields["ai_finished_at"] = attempt_log.utc_now()
        try:
            pick = parse_pick(response_text(response), len(candidates))
        except PrepError:
            attempt.fail("ai_call", user_message=UNREADABLE_PICK, **fields)
            raise
        attempt.succeed(
            user_message=(
                f"picture {pick.best_index + 1} of {len(candidates)} ({candidates[pick.best_index].label}), "
                f"{pick.piece_type}, confidence {pick.confidence:.2f}: {pick.reason}"
            )[:500],
            **fields,
        )
        return pick

    def _model_image(self, shop_id: str, post_id: str, frame: bytes, piece_type: str) -> Optional[str]:
        """The saved model image's path, or None when IG_MODEL_IMAGE_ENABLED is off (then no
        image model call and no 'ig_model_image' attempt)."""
        if not model_image_enabled():
            return None
        model_path = f"{shop_id}/{post_id}/model.jpg"
        self._generate_model_image(shop_id, frame, piece_type, model_path)
        return model_path

    def _mark_ready(self, shop_id: str, post_id: str, model_path: Optional[str], note: str) -> str:
        # model_path None also clears a model image left over from an earlier run (it would show
        # an older picture than the one just picked).
        done = self._update(
            post_id,
            {
                "model_image_path": model_path,
                "status": "ready",
                "prepared_at": _utc_now().isoformat(),
                "error": None,
            },
        )
        if not done:
            print(f"{LOG} post={post_id} changed while preparing (re-queued or reset): result not marked ready", flush=True)
            return "changed"
        suffix = "" if model_path else ", no model image"
        print(f"{LOG} post={post_id} ready ({note}{suffix})", flush=True)
        self._release_held(shop_id, post_id)
        return "ready"

    def _release_held(self, shop_id: str, post_id: str) -> None:
        """The post is live now: DM the comments held on it. Never raises."""
        try:
            if self.release_held is not None:
                self.release_held(shop_id, post_id)
            else:
                from instagram_tryon import comments

                comments.release_held_comments(shop_id, post_id, client=self.client_factory())
        except Exception as exc:
            print(f"{LOG} post={post_id}: held comments not released: {safe_error(exc)}", flush=True)

    def _generate_model_image(self, shop_id: str, frame: bytes, piece_type: str, model_path: str) -> None:
        prompt = model_image_prompt(piece_type)
        attempt = attempt_log.begin(
            ATTEMPT_MODEL_IMAGE, ENDPOINT, shop_id=shop_id, model_id=MODEL_IMAGE_MODEL_ID, prompt_text=prompt, credits_charged=0
        )
        ai_info: dict[str, Any] = {}
        attempt.running(ai_started_at=attempt_log.utc_now())
        step = "ai_call"
        try:
            output, _mime, _request_id = self.generate_image(
                self.gemini, MODEL_IMAGE_MODEL_ID, MODEL_IMAGE_SIZE, prompt, frame, "image/jpeg", [], ai_info=ai_info
            )
            step = "storage_save"
            self._upload(model_path, to_jpeg(output))
        except Exception as exc:
            failed_step = ai_info.get("no_image_step") or step
            attempt.fail(failed_step, error=exc, **_ai_fields(ai_info))
            if failed_step in (ai_call.AI_BLOCKED, ai_call.AI_NO_IMAGE):
                raise PrepError(f"model image: the AI returned no image ({failed_step})") from None
            if step == "storage_save":
                raise PrepError(f"model image could not be saved ({type(exc).__name__})") from None
            raise PrepError(f"model image AI call failed ({type(exc).__name__})") from None
        attempt.succeed(**_ai_fields(ai_info))

    # ------------------------------------------------------------ the loop
    def tick(self) -> float:
        """One round: the stuck sweep (every 2 min), then at most one post. Returns how long to
        wait before the next round."""
        now = time.monotonic()
        if now - self._last_sweep >= SWEEP_EVERY_SECONDS:
            self._last_sweep = now
            try:
                requeued, failed = self._db(reset_stuck)
                if requeued or failed:
                    print(f"{LOG} stuck posts: {requeued} put back to pending, {failed} marked failed", flush=True)
            except Exception as exc:
                print(f"{LOG} stuck-post sweep failed: {safe_error(exc)}", flush=True)

        if not auto_prep_enabled():
            if not self._auto_prep_off_logged:
                self._auto_prep_off_logged = True
                print(f"{LOG} IG_AUTO_PREP_ENABLED=false: no post is prepared here (shops upload the piece photo)", flush=True)
            return AUTO_PREP_OFF_WAIT_SECONDS
        self._auto_prep_off_logged = False

        if self.jobs_in_flight() >= self.busy_at:
            return BUSY_WAIT_SECONDS
        rss = self._memory_now()
        if rss is not None and rss > self.max_memory:
            if not self._memory_paused:
                self._memory_paused = True
                print(
                    f"{LOG} memory {rss:.0f} MB is above the limit ({self.max_memory:.0f} MB): "
                    "no new post until it drops",
                    flush=True,
                )
            process_memory.release(True)
            return MEMORY_WAIT_SECONDS
        self._memory_paused = False

        post = self._db(claim_next)
        if not post:
            return POLL_SECONDS
        print(f"{LOG} claimed post={post['id']} shop={post['shop_id']} (memory {process_memory.describe()})", flush=True)
        self.process(post)
        process_memory.release(True)
        print(f"[worker] memory: {process_memory.describe()} (instagram post done)", flush=True)
        return AFTER_POST_SECONDS

    def _memory_now(self) -> Optional[float]:
        try:
            return self.memory_mb()
        except Exception:
            return None

    def run_forever(self) -> None:
        while True:
            try:
                wait = self.tick()
            except Exception as exc:
                print(f"{LOG} round failed: {safe_error(exc)}", flush=True)
                wait = POLL_SECONDS
            self.sleep(wait)


def _ai_fields(ai_info: dict) -> dict:
    return {key: value for key, value in ai_info.items() if key != "no_image_step"}


def start_in_background(**kwargs: Any) -> Optional[threading.Thread]:
    """Start the runner on a daemon thread. Never raises (a failure here never stops the worker)."""
    try:
        runner = PostPrep(**kwargs)
        thread = threading.Thread(target=runner.run_forever, name="ig-post-prep", daemon=True)
        thread.start()
        print(
            f"{LOG} started (pick model {get_settings().IG_FRAME_PICK_MODEL_ID}, image model "
            f"{MODEL_IMAGE_MODEL_ID}, memory limit {runner.max_memory:.0f} MB)",
            flush=True,
        )
        return thread
    except Exception as exc:
        print(f"{LOG} not started: {safe_error(exc)}", flush=True)
        return None
