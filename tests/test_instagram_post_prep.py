"""Instagram post preparation (worker): claiming (no double claim, overridden skipped), stuck
reset, candidates for IMAGE / CAROUSEL / VIDEO (FFmpeg mocked), the pick answer (bad JSON, low
confidence), crop maths, prompt per piece type, the whole post end to end, the memory guard and
the admin re-queue endpoint.
Fakes only: Supabase in memory, Gemini / image generation / Instagram / FFmpeg / downloads
faked. No network, no real database, no real AI."""
from tests import fakes  # noqa: F401  (fake settings first)

import io
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

import attempt_log
from config import get_settings
from instagram_tryon import instagram_oauth as ig
from instagram_tryon import post_prep, posts_admin_api, prompts

SHOP = "11111111-1111-4111-8111-111111111111"
POST_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
POST_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
TOKEN = "IGAAshopFAKEtoken0123456789abcdefghijklmn"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def jpeg(width=200, height=150, color=(200, 180, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="JPEG")
    return buf.getvalue()


def size_of(data: bytes) -> tuple[int, int]:
    return Image.open(io.BytesIO(data)).size


def post_row(post_id=POST_A, status="pending", created="2026-12-10T10:00:00+00:00", **extra):
    row = {
        "id": post_id, "shop_id": SHOP, "ig_media_id": "17900000000000001", "status": status,
        "is_overridden": False, "error": None, "piece_type": "unknown", "created_at": created,
        "updated_at": created,
    }
    row.update(extra)
    return row


def pick_response(payload) -> SimpleNamespace:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(
        text=text,
        candidates=[SimpleNamespace(finish_reason="STOP", safety_ratings=[], content=None)],
        usage_metadata=SimpleNamespace(prompt_token_count=3000, candidates_token_count=40, thoughts_token_count=0),
        prompt_feedback=None,
    )


class FakeGenerate:
    """Stands in for worker.call_gemini_image_generation."""

    def __init__(self, outcome=None):
        self.outcome = outcome
        self.calls = []

    def __call__(self, client, model_id, image_size, prompt, hero_bytes, hero_mime, fabric_inputs, ai_info=None):
        self.calls.append(
            {"model_id": model_id, "image_size": image_size, "prompt": prompt, "hero": hero_bytes, "fabrics": fabric_inputs}
        )
        if ai_info is not None:
            ai_info.update(
                model_id=model_id, image_size=image_size, ai_input_tokens=1500, ai_output_tokens=1290,
                ai_image_output_tokens=1290, ai_text_output_tokens=0, ai_cost_inr=3.44,
            )
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        buf = io.BytesIO()
        Image.new("RGB", (768, 1024), (90, 60, 50)).save(buf, format="PNG")
        return buf.getvalue(), "image/png", "fake-response-id"


class DBTestCase(unittest.TestCase):
    def setUp(self):
        self.db = fakes.FakeSupabase()
        attempt_log.configure(client_factory=lambda: self.db, sync=True)

    def posts(self):
        return {row["id"]: row for row in self.db.tables.get(post_prep.TABLE, [])}


# ---------------------------------------------------------------- claiming


class RacingDB(fakes.FakeSupabase):
    """Another worker claims the post between this worker's select and its update."""

    def __init__(self):
        super().__init__()
        self.armed = True
        self.raced = None

    def table(self, name):
        query = super().table(name)
        if name != post_prep.TABLE or not self.armed:
            return query
        original = query.execute

        def execute():
            result = original()
            if query.op == "select" and self.armed:
                self.armed = False
                self.raced = post_prep.claim_next(self)
            return result

        query.execute = execute
        return query


class ClaimTests(DBTestCase):
    def test_claims_oldest_pending_once(self):
        self.db.tables[post_prep.TABLE] = [
            post_row(POST_B, created="2026-12-10T11:00:00+00:00"),
            post_row(POST_A, created="2026-12-10T10:00:00+00:00"),
        ]
        first = post_prep.claim_next(self.db)
        second = post_prep.claim_next(self.db)
        third = post_prep.claim_next(self.db)
        self.assertEqual((first["id"], second["id"], third), (POST_A, POST_B, None))
        self.assertTrue(all(row["status"] == "preparing" for row in self.posts().values()))

    def test_no_double_claim_when_two_workers_race(self):
        db = RacingDB()
        db.tables[post_prep.TABLE] = [post_row(POST_A)]
        mine = post_prep.claim_next(db)
        self.assertEqual(db.raced["id"], POST_A)  # the other worker won
        self.assertIsNone(mine)  # this one's conditional update found it no longer pending

    def test_overridden_posts_without_a_frame_are_skipped(self):
        self.db.tables[post_prep.TABLE] = [post_row(POST_A, is_overridden=True)]
        self.assertIsNone(post_prep.claim_next(self.db))
        self.assertEqual(self.posts()[POST_A]["status"], "pending")

    def test_overridden_posts_with_a_frame_are_claimed_first(self):
        self.db.tables[post_prep.TABLE] = [
            post_row(POST_A, created="2026-12-10T09:00:00+00:00"),
            post_row(POST_B, created="2026-12-10T11:00:00+00:00", is_overridden=True,
                     source_frame_path=f"{SHOP}/{POST_B}/frame_custom_1.jpg"),
        ]
        first = post_prep.claim_next(self.db)
        self.assertEqual((first["id"], first["is_overridden"]), (POST_B, True))
        self.assertEqual(first["source_frame_path"], f"{SHOP}/{POST_B}/frame_custom_1.jpg")
        self.assertEqual(post_prep.claim_next(self.db)["id"], POST_A)

    def test_only_pending_rows_are_claimed(self):
        self.db.tables[post_prep.TABLE] = [
            post_row(POST_A, status="failed"), post_row(POST_B, status="ready"),
        ]
        self.assertIsNone(post_prep.claim_next(self.db))


class StuckResetTests(DBTestCase):
    def old(self, minutes):
        return (NOW - timedelta(minutes=minutes)).isoformat()

    def test_first_stuck_run_goes_back_to_pending_second_fails(self):
        self.db.tables[post_prep.TABLE] = [post_row(POST_A, status="preparing", updated_at=self.old(20))]
        self.assertEqual(post_prep.reset_stuck(self.db, NOW), (1, 0))
        row = self.posts()[POST_A]
        self.assertEqual(row["status"], "pending")
        self.assertTrue(row["error"].startswith(post_prep.STUCK_MARK))

        # Claimed again (the claim keeps the note), and stuck again.
        self.assertEqual(post_prep.claim_next(self.db)["id"], POST_A)
        row["updated_at"] = self.old(16)
        self.assertEqual(post_prep.reset_stuck(self.db, NOW), (0, 1))
        self.assertEqual(self.posts()[POST_A]["status"], "failed")

    def test_recent_preparing_rows_are_left_alone_stuck_overridden_put_back(self):
        frame = f"{SHOP}/{POST_B}/frame_custom_1.jpg"
        self.db.tables[post_prep.TABLE] = [
            post_row(POST_A, status="preparing", updated_at=self.old(5)),
            post_row(POST_B, status="preparing", updated_at=self.old(60), is_overridden=True, source_frame_path=frame),
        ]
        self.assertEqual(post_prep.reset_stuck(self.db, NOW), (1, 0))
        self.assertEqual(self.posts()[POST_A]["status"], "preparing")
        self.assertEqual((self.posts()[POST_B]["status"], self.posts()[POST_B]["source_frame_path"]), ("pending", frame))

    @mock.patch.object(get_settings(), "IG_AUTO_PREP_ENABLED", True)
    def test_requeue_clears_the_stuck_note(self):
        self.db.tables[post_prep.TABLE] = [post_row(POST_A, status="failed", error=f"{post_prep.STUCK_MARK}: x")]
        posts_admin_api.requeue_post_row(self.db, POST_A)
        self.assertEqual((self.posts()[POST_A]["status"], self.posts()[POST_A]["error"]), ("pending", None))


# ---------------------------------------------------------------- candidates


class CandidateTests(unittest.TestCase):
    def downloads(self, mapping):
        calls = []

        def download(url):
            calls.append(url)
            if isinstance(mapping[url], BaseException):
                raise mapping[url]
            return mapping[url]

        return download, calls

    def test_image_post(self):
        download, calls = self.downloads({"https://cdn/img.jpg": jpeg(3000, 2000)})
        media = {"media_type": "IMAGE", "media_url": "https://cdn/img.jpg"}
        out = post_prep.build_candidates(media, download_image=download, extract_frames=mock.Mock())
        self.assertEqual([c.label for c in out], ["image"])
        self.assertEqual(size_of(out[0].small), (1024, 683))  # long side <= 1024 for the pick
        self.assertEqual(size_of(out[0].work), (1536, 1024))

    def test_carousel_uses_child_images_and_video_child_covers(self):
        mapping = {"https://cdn/c1.jpg": jpeg(), "https://cdn/c2-cover.jpg": jpeg(), "https://cdn/c3.jpg": jpeg()}
        download, calls = self.downloads(mapping)
        media = {
            "media_type": "CAROUSEL_ALBUM",
            "children": {"data": [
                {"media_type": "IMAGE", "media_url": "https://cdn/c1.jpg"},
                {"media_type": "VIDEO", "media_url": "https://cdn/c2.mp4", "thumbnail_url": "https://cdn/c2-cover.jpg"},
                {"media_type": "IMAGE", "media_url": "https://cdn/c3.jpg"},
            ]},
        }
        frames = mock.Mock()
        out = post_prep.build_candidates(media, download_image=download, extract_frames=frames)
        self.assertEqual([c.label for c in out], ["child 1", "child 2", "child 3"])
        self.assertNotIn("https://cdn/c2.mp4", calls)
        frames.assert_not_called()

    def test_carousel_capped_at_ten(self):
        children = [{"media_type": "IMAGE", "media_url": f"https://cdn/{i}.jpg"} for i in range(14)]
        download, calls = self.downloads({c["media_url"]: jpeg() for c in children})
        out = post_prep.build_candidates(
            {"media_type": "CAROUSEL_ALBUM", "children": {"data": children}}, download_image=download
        )
        self.assertEqual(len(out), 10)
        self.assertEqual(len(calls), 10)

    def test_video_gives_cover_plus_eight_frames(self):
        download, _ = self.downloads({"https://cdn/cover.jpg": jpeg()})
        frames = mock.Mock(return_value=[jpeg(1080, 1920) for _ in range(8)])
        for media_type in ("VIDEO", "REELS"):
            media = {"media_type": media_type, "media_url": "https://cdn/v.mp4", "thumbnail_url": "https://cdn/cover.jpg"}
            out = post_prep.build_candidates(media, download_image=download, extract_frames=frames)
            self.assertEqual([c.label for c in out], ["cover"] + [f"frame {i}" for i in range(1, 9)])
            self.assertEqual(size_of(out[1].small), (576, 1024))
        frames.assert_called_with("https://cdn/v.mp4", 8)

    def test_video_frames_failing_keeps_the_cover(self):
        download, _ = self.downloads({"https://cdn/cover.jpg": jpeg()})
        frames = mock.Mock(side_effect=post_prep.PrepError("video is over 150 MB"))
        media = {"media_type": "VIDEO", "media_url": "https://cdn/v.mp4", "thumbnail_url": "https://cdn/cover.jpg"}
        out = post_prep.build_candidates(media, download_image=download, extract_frames=frames)
        self.assertEqual([c.label for c in out], ["cover"])

    def test_unreadable_or_failed_pictures_are_skipped(self):
        download, _ = self.downloads({
            "https://cdn/a.jpg": b"not a picture",
            "https://cdn/b.jpg": post_prep.PrepError("picture download failed (HTTP 404)"),
        })
        media = {"media_type": "CAROUSEL_ALBUM", "children": {"data": [
            {"media_type": "IMAGE", "media_url": "https://cdn/a.jpg"},
            {"media_type": "IMAGE", "media_url": "https://cdn/b.jpg"},
        ]}}
        self.assertEqual(post_prep.build_candidates(media, download_image=download), [])


class VideoFrameTests(unittest.TestCase):
    def test_eight_evenly_spaced_frames_and_temp_folder_deleted(self):
        seen = {}

        def download(url, path):
            seen["folder"] = os.path.dirname(path)
            with open(path, "wb") as handle:
                handle.write(b"fake video")
            return 10

        commands = []

        def run(cmd, **kwargs):
            commands.append(cmd)
            self.assertIn("timeout", kwargs)
            if "-ss" not in cmd:
                return SimpleNamespace(returncode=1, stderr=b"  Duration: 00:00:16.00, start: 0.000000, bitrate: 900 kb/s")
            with open(cmd[-1], "wb") as handle:
                handle.write(jpeg())
            return SimpleNamespace(returncode=0, stderr=b"")

        frames = post_prep.extract_video_frames("https://cdn/v.mp4", 8, download=download, run=run, exe=lambda: "ffmpeg")
        self.assertEqual(len(frames), 8)
        moments = [float(cmd[cmd.index("-ss") + 1]) for cmd in commands if "-ss" in cmd]
        self.assertEqual(moments, [1.0, 3.0, 5.0, 7.0, 9.0, 11.0, 13.0, 15.0])
        self.assertFalse(os.path.exists(seen["folder"]))

    def test_temp_folder_deleted_when_the_download_fails(self):
        seen = {}

        def download(url, path):
            seen["folder"] = os.path.dirname(path)
            with open(path, "wb") as handle:
                handle.write(b"partial")
            raise post_prep.PrepError("video is over 150 MB")

        run = mock.Mock()
        with self.assertRaises(post_prep.PrepError):
            post_prep.extract_video_frames("https://cdn/v.mp4", download=download, run=run, exe=lambda: "ffmpeg")
        run.assert_not_called()
        self.assertFalse(os.path.exists(seen["folder"]))

    def test_duration_parsing_and_frame_times(self):
        self.assertEqual(post_prep.parse_duration(b"Duration: 00:01:02.50, start"), 62.5)
        self.assertIsNone(post_prep.parse_duration(b"no duration here"))
        self.assertEqual(post_prep.frame_times(None, 8), [0.0])
        self.assertEqual(post_prep.frame_times(8.0, 4), [1.0, 3.0, 5.0, 7.0])


# ---------------------------------------------------------------- pick answer and crop


class PickParseTests(unittest.TestCase):
    def test_valid_answer(self):
        pick = post_prep.parse_pick(
            '{"best_index": 2, "piece_type": "Necklace", "confidence": 0.86, "crop": [0.1, 0.2, 0.6, 0.9], "reason": "sharp"}', 3
        )
        self.assertEqual((pick.best_index, pick.piece_type, pick.confidence), (2, "necklace", 0.86))
        self.assertEqual(pick.crop, (0.1, 0.2, 0.6, 0.9))

    def test_code_fences_and_aliases(self):
        pick = post_prep.parse_pick('```json\n{"best_index": 0, "piece_type": "earring", "confidence": 1, "crop": null}\n```', 1)
        self.assertEqual((pick.piece_type, pick.crop), ("earrings", None))

    def test_bad_json_is_unreadable(self):
        for text in ("", "not json", "{best_index: 1}", "[1, 2]", '"text"', None):
            with self.subTest(text=text), self.assertRaises(post_prep.PrepError) as caught:
                post_prep.parse_pick(text, 3)
            self.assertEqual(str(caught.exception), post_prep.UNREADABLE_PICK)

    def test_bad_index_is_unreadable(self):
        for index in (3, -1, "1", 1.5, True, None):
            with self.subTest(index=index), self.assertRaises(post_prep.PrepError):
                post_prep.parse_pick(json.dumps({"best_index": index, "confidence": 0.9}), 3)

    def test_unknown_piece_missing_confidence_and_bad_crop(self):
        pick = post_prep.parse_pick('{"best_index": 0, "piece_type": "anklet", "crop": [0.5, 0.5, 0.2, 0.9]}', 1)
        self.assertEqual((pick.piece_type, pick.confidence, pick.crop), ("other", 0.0, None))
        for crop in ([0, 0, 500, 800], [0.1, 0.2, 0.3], "box", [0.1, 0.1, 0.1, 0.5]):
            with self.subTest(crop=crop):
                self.assertIsNone(post_prep.parse_pick(json.dumps({"best_index": 0, "crop": crop}), 1).crop)
        self.assertEqual(post_prep.parse_pick('{"best_index": 0, "confidence": 7}', 1).confidence, 1.0)


class CropTests(unittest.TestCase):
    def test_ten_percent_padding(self):
        self.assertEqual(post_prep.crop_box(1000, 1000, (0.1, 0.2, 0.5, 0.8)), (60, 140, 540, 860))

    def test_never_smaller_than_256(self):
        left, top, right, bottom = post_prep.crop_box(1000, 1000, (0.4, 0.4, 0.6, 0.6))
        self.assertEqual((left, top, right, bottom), (372, 372, 628, 628))

    def test_kept_inside_the_picture_at_the_edges(self):
        self.assertEqual(post_prep.crop_box(1000, 800, (0.0, 0.0, 0.1, 0.1)), (0, 0, 256, 256))
        self.assertEqual(post_prep.crop_box(1000, 800, (0.9, 0.9, 1.0, 1.0)), (744, 544, 1000, 800))

    def test_small_picture_uses_the_whole_side(self):
        self.assertEqual(post_prep.crop_box(200, 150, (0.4, 0.4, 0.6, 0.6)), (0, 0, 200, 150))

    def test_frame_jpeg_is_cropped(self):
        frame = post_prep.make_frame_jpeg(jpeg(1000, 1000), (0.1, 0.2, 0.5, 0.8))
        self.assertEqual(size_of(frame), (480, 720))
        self.assertEqual(size_of(post_prep.make_frame_jpeg(jpeg(1000, 800), None)), (1000, 800))


class PromptTests(unittest.TestCase):
    def test_prompt_per_piece_type(self):
        expected = {
            "earrings": "both ears clearly visible",
            "necklace": "collarbone clearly visible",
            "set": "collarbone clearly visible",
            "ring": "the ring on the ring finger",
            "bangle": "forearm visible",
            "other": "most natural way",
        }
        for piece, phrase in expected.items():
            with self.subTest(piece=piece):
                text = post_prep.model_image_prompt(piece)
                self.assertIn("Show EXACTLY this jewellery piece worn by an Indian woman model.", text)
                self.assertIn("Do not add any other jewellery.", text)
                self.assertIn(phrase.lower(), text.lower())
                self.assertIn("No text, no watermark, no logo.", text)

    def test_unknown_piece_uses_other(self):
        self.assertEqual(post_prep.model_image_prompt("unknown"), post_prep.model_image_prompt("other"))
        self.assertEqual(post_prep.model_image_prompt(None), post_prep.model_image_prompt("other"))

    def test_pick_prompt_counts(self):
        text = post_prep.pick_prompt(9)
        self.assertIn("9 pictures", text)
        self.assertIn("Image 0 to Image 8", text)
        self.assertIn('"best_index"', text)
        self.assertEqual(set(prompts.PIECE_TYPES), set(prompts.MODEL_IMAGE_FRAMING))


# ---------------------------------------------------------------- one post end to end


MEDIA = {
    "id": "17900000000000001", "media_type": "IMAGE", "media_url": "https://cdn/img.jpg?oh=abc",
    "permalink": "https://www.instagram.com/p/XYZ/", "caption": "New kundan set", "media_product_type": "FEED",
}


class ProcessTests(DBTestCase):
    def setUp(self):
        super().setUp()
        self.db.tables[post_prep.TABLE] = [post_row(POST_A)]
        self.db.tables["instagram_accounts"] = [
            {"shop_id": SHOP, "ig_user_id": "1784", "access_token": TOKEN, "disconnected_at": None}
        ]
        self.read_media = mock.Mock(return_value=dict(MEDIA))
        self.candidates = [post_prep.prepare_candidate(jpeg(1000, 1000), f"frame {i}") for i in range(3)]
        self.generate = FakeGenerate()

    def runner(self, pick, **kwargs):
        options = dict(
            client_factory=lambda: self.db,
            gemini=fakes.FakeGemini(pick),
            generate_image=self.generate,
            read_media=self.read_media,
            candidates_for=lambda media: list(self.candidates),
        )
        options.update(kwargs)
        return post_prep.PostPrep(**options)

    def run_post(self, pick, **kwargs):
        runner = self.runner(pick, **kwargs)
        claimed = post_prep.claim_next(self.db)
        return runner, runner.process(claimed)

    def assert_no_secret_anywhere(self):
        # Everything written or logged, except the token's own home (instagram_accounts).
        tables = {name: rows for name, rows in self.db.tables.items() if name != "instagram_accounts"}
        everything = json.dumps([tables, [str(entry) for entry in self.db.log]], default=str)
        self.assertNotIn(TOKEN, everything)

    @mock.patch.object(get_settings(), "IG_MODEL_IMAGE_ENABLED", True)
    def test_happy_path(self):
        runner, outcome = self.run_post(
            pick_response({"best_index": 1, "piece_type": "necklace", "confidence": 0.9,
                           "crop": [0.1, 0.2, 0.5, 0.8], "reason": "largest and sharp"})
        )
        self.assertEqual(outcome, "ready")
        row = self.posts()[POST_A]
        self.assertEqual(row["status"], "ready")
        self.assertEqual(row["piece_type"], "necklace")
        self.assertEqual(row["source_frame_path"], f"{SHOP}/{POST_A}/frame.jpg")
        self.assertEqual(row["model_image_path"], f"{SHOP}/{POST_A}/model.jpg")
        self.assertEqual((row["permalink"], row["caption"], row["media_type"]), (MEDIA["permalink"], "New kundan set", "IMAGE"))
        self.assertIsNone(row["error"])
        self.assertIsNotNone(row["prepared_at"])

        frame = self.db.files[("instagram-posts", f"{SHOP}/{POST_A}/frame.jpg")]
        self.assertEqual(size_of(frame), (480, 720))  # cropped with padding
        model = self.db.files[("instagram-posts", f"{SHOP}/{POST_A}/model.jpg")]
        self.assertEqual(Image.open(io.BytesIO(model)).format, "JPEG")

        # One pick call to the cheap model with every candidate; one image call with the frame only.
        request = runner.gemini.requests[0]
        self.assertEqual(request["model"], get_settings().IG_FRAME_PICK_MODEL_ID)
        self.assertEqual(sum(1 for part in request["contents"] if not isinstance(part, str)), 3)
        self.assertEqual(len(self.generate.calls), 1)
        call = self.generate.calls[0]
        self.assertEqual((call["model_id"], call["image_size"], call["fabrics"]), ("gemini-nano-banana-2.1", "1K", []))
        self.assertEqual(call["hero"], frame)
        self.assertIn("collarbone", call["prompt"])
        self.read_media.assert_called_once_with("17900000000000001", TOKEN)

        attempts = {row["attempt_type"]: row for row in self.db.attempts()}
        self.assertEqual(set(attempts), {"ig_frame_pick", "ig_model_image"})
        for attempt in attempts.values():
            self.assertEqual((attempt["status"], attempt["shop_id"], attempt["credits_charged"]), ("succeeded", SHOP, 0))
            self.assertIsNotNone(attempt["ai_cost_inr"])
        self.assertEqual(attempts["ig_model_image"]["model_id"], "gemini-nano-banana-2.1")
        self.assertFalse(any(table == "credit_ledger" or name.startswith(("debit", "refund"))
                             for table, name, _ in self.db.log))
        self.assert_no_secret_anywhere()

    def test_low_confidence_fails_without_generating(self):
        _, outcome = self.run_post(pick_response({"best_index": 0, "piece_type": "ring", "confidence": 0.3}))
        self.assertEqual(outcome, "failed")
        row = self.posts()[POST_A]
        self.assertEqual((row["status"], row["error"]), ("failed", post_prep.NO_CLEAR_IMAGE))
        self.assertEqual(self.generate.calls, [])
        self.assertNotIn(("instagram-posts", f"{SHOP}/{POST_A}/frame.jpg"), self.db.files)

    def test_bad_json_fails(self):
        _, outcome = self.run_post(pick_response("Sure! The best one is image 2."))
        self.assertEqual(outcome, "failed")
        self.assertEqual(self.posts()[POST_A]["error"], post_prep.UNREADABLE_PICK)
        self.assertEqual(self.generate.calls, [])
        self.assertEqual(self.db.only_attempt()["status"], "failed")

    def test_nothing_usable_fails(self):
        self.candidates = []
        gemini = fakes.FakeGemini(pick_response({"best_index": 0, "confidence": 1}))
        _, outcome = self.run_post(None, gemini=gemini)
        self.assertEqual((outcome, self.posts()[POST_A]["error"]), ("failed", post_prep.NO_CLEAR_IMAGE))
        self.assertEqual(gemini.calls, 0)

    def test_disconnected_account_fails(self):
        self.db.tables["instagram_accounts"][0]["disconnected_at"] = NOW.isoformat()
        _, outcome = self.run_post(None)
        self.assertEqual((outcome, self.posts()[POST_A]["error"]), ("failed", "Instagram account not connected"))
        self.read_media.assert_not_called()

    def test_errors_never_store_the_token_or_a_url(self):
        self.read_media.side_effect = ig.InstagramApiError("media read", 400, f"Invalid token {TOKEN}")
        _, outcome = self.run_post(None)
        self.assertEqual(outcome, "failed")
        self.assertNotIn(TOKEN, self.posts()[POST_A]["error"])
        self.assertIn("Instagram post could not be read", self.posts()[POST_A]["error"])

        self.db.tables[post_prep.TABLE] = [post_row(POST_B)]
        self.read_media.side_effect = RuntimeError(f"boom at https://cdn.example/x.mp4?token={TOKEN}")
        self.run_post(None)
        error = self.posts()[POST_B]["error"]
        self.assertNotIn(TOKEN, error)
        self.assertNotIn("https://", error)
        self.assertLessEqual(len(error), post_prep.ERROR_MAX)
        self.assert_no_secret_anywhere()

    @mock.patch.object(get_settings(), "IG_MODEL_IMAGE_ENABLED", True)
    def test_image_generation_failure_fails_the_post(self):
        self.generate = FakeGenerate(RuntimeError("Google said no"))
        _, outcome = self.run_post(pick_response({"best_index": 0, "piece_type": "bangle", "confidence": 0.8}))
        self.assertEqual(outcome, "failed")
        row = self.posts()[POST_A]
        self.assertIn("model image AI call failed", row["error"])
        self.assertEqual(row["piece_type"], "bangle")  # the frame was saved before
        attempts = {a["attempt_type"]: a for a in self.db.attempts()}
        self.assertEqual(attempts["ig_model_image"]["status"], "failed")
        self.assertEqual(attempts["ig_model_image"]["failed_step"], "ai_call")

    def test_model_image_off_by_default_frame_pick_only(self):
        self.assertFalse(get_settings().IG_MODEL_IMAGE_ENABLED)
        _, outcome = self.run_post(
            pick_response({"best_index": 2, "piece_type": "earrings", "confidence": 0.8, "reason": "clear"})
        )
        self.assertEqual(outcome, "ready")
        row = self.posts()[POST_A]
        self.assertEqual((row["status"], row["piece_type"], row["error"]), ("ready", "earrings", None))
        self.assertEqual(row["source_frame_path"], f"{SHOP}/{POST_A}/frame.jpg")
        self.assertIsNone(row["model_image_path"])
        self.assertIsNotNone(row["prepared_at"])
        self.assertIn(("instagram-posts", f"{SHOP}/{POST_A}/frame.jpg"), self.db.files)
        self.assertNotIn(("instagram-posts", f"{SHOP}/{POST_A}/model.jpg"), self.db.files)
        # No image model call and no ig_model_image attempt: only the picture pick is logged.
        self.assertEqual(self.generate.calls, [])
        self.assertEqual([a["attempt_type"] for a in self.db.attempts()], ["ig_frame_pick"])
        self.assert_no_secret_anywhere()

    def test_model_image_off_requeue_clears_an_old_model_image(self):
        # A post prepared earlier with a model image, re-queued: the new pick replaces the frame,
        # so the old model image (of the old frame) must not stay.
        self.posts()[POST_A].update(
            status="pending", source_frame_path=f"{SHOP}/{POST_A}/frame.jpg", model_image_path=f"{SHOP}/{POST_A}/model.jpg"
        )
        _, outcome = self.run_post(pick_response({"best_index": 0, "piece_type": "ring", "confidence": 0.9}))
        self.assertEqual(outcome, "ready")
        self.assertIsNone(self.posts()[POST_A]["model_image_path"])
        self.assertEqual(self.generate.calls, [])

    def test_requeued_while_preparing_is_not_overwritten(self):
        runner = self.runner(pick_response({"best_index": 0, "piece_type": "ring", "confidence": 0.9}))
        claimed = post_prep.claim_next(self.db)
        self.posts()[POST_A]["status"] = "pending"  # reset by a stuck sweep meanwhile
        self.assertEqual(runner.process(claimed), "changed")
        self.assertEqual(self.posts()[POST_A]["status"], "pending")


class ModelImageSettingTests(unittest.TestCase):
    def test_default_off_blank_off_and_true_on(self):
        from config import Settings

        base = {"SUPABASE_URL": "https://x.test", "SUPABASE_SERVICE_ROLE_KEY": "k", "GEMINI_API_KEY": "k"}
        for raw, expected in ((None, False), ("", False), ("  ", False), ("false", False), ("true", True), ("1", True)):
            with self.subTest(raw=raw):
                env = dict(base)
                if raw is not None:
                    env["IG_MODEL_IMAGE_ENABLED"] = raw
                with mock.patch.dict(os.environ, env, clear=False):
                    if raw is None:
                        os.environ.pop("IG_MODEL_IMAGE_ENABLED", None)
                    self.assertIs(Settings(_env_file=None).IG_MODEL_IMAGE_ENABLED, expected)


class TickTests(DBTestCase):
    """The worker's own preparation (IG_AUTO_PREP_ENABLED on)."""

    def setUp(self):
        super().setUp()
        self.db.tables[post_prep.TABLE] = [post_row(POST_A)]
        patch = mock.patch.object(get_settings(), "IG_AUTO_PREP_ENABLED", True)
        patch.start()
        self.addCleanup(patch.stop)

    def runner(self, **kwargs):
        options = dict(client_factory=lambda: self.db, gemini=None, generate_image=FakeGenerate())
        options.update(kwargs)
        return post_prep.PostPrep(**options)

    def test_waits_above_the_memory_limit(self):
        runner = self.runner(memory_mb=lambda: 400.0, max_memory=320.0)
        runner.process = mock.Mock()
        self.assertEqual(runner.tick(), post_prep.MEMORY_WAIT_SECONDS)
        runner.process.assert_not_called()
        self.assertEqual(self.posts()[POST_A]["status"], "pending")

    def test_waits_while_all_job_slots_are_busy(self):
        runner = self.runner(jobs_in_flight=lambda: 3, busy_at=3, memory_mb=lambda: 100.0)
        runner.process = mock.Mock()
        self.assertEqual(runner.tick(), post_prep.BUSY_WAIT_SECONDS)
        runner.process.assert_not_called()

    def test_claims_and_processes_one_post_under_the_limit(self):
        runner = self.runner(memory_mb=lambda: 200.0, max_memory=320.0)
        runner.process = mock.Mock(return_value="ready")
        self.assertEqual(runner.tick(), post_prep.AFTER_POST_SECONDS)
        runner.process.assert_called_once()
        self.assertEqual(runner.process.call_args[0][0]["id"], POST_A)
        self.assertEqual(runner.tick(), post_prep.POLL_SECONDS)  # nothing left

    def test_settings_helpers(self):
        self.assertTrue(post_prep.enabled(None))
        self.assertFalse(post_prep.enabled(" FALSE "))
        self.assertEqual(post_prep.max_memory_mb("", "320"), 320.0)
        self.assertEqual(post_prep.max_memory_mb("450", "320"), 450.0)
        self.assertEqual(post_prep.max_memory_mb("x", ""), post_prep.DEFAULT_MAX_MEMORY_MB)


# ---------------------------------------------------------------- admin re-queue


class RequeueEndpointTests(unittest.TestCase):
    """Re-queue is for the worker's own preparation (IG_AUTO_PREP_ENABLED on)."""

    def setUp(self):
        self.db = fakes.FakeSupabase()
        patch = mock.patch.object(get_settings(), "IG_AUTO_PREP_ENABLED", True)
        patch.start()
        self.addCleanup(patch.stop)
        app = FastAPI()
        app.include_router(posts_admin_api.router)
        self.client = TestClient(app)
        patcher = mock.patch.object(posts_admin_api, "get_supabase_admin_client", return_value=self.db)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.headers = {"X-Admin-Secret": get_settings().ADMIN_PANEL_SECRET}

    def post(self, post_id, headers=None):
        return self.client.post(f"/admin/instagram/posts/{post_id}/requeue", headers=self.headers if headers is None else headers)

    def test_failed_post_is_requeued(self):
        self.db.tables[post_prep.TABLE] = [post_row(POST_A, status="failed", error="no clear jewellery image")]
        response = self.post(POST_A)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {"id": POST_A, "status": "pending", "previous_status": "failed", "model_image_only": False}
        )
        row = self.db.tables[post_prep.TABLE][0]
        self.assertEqual((row["status"], row["error"]), ("pending", None))

    def test_admin_secret_required(self):
        self.db.tables[post_prep.TABLE] = [post_row(POST_A, status="failed")]
        self.assertEqual(self.post(POST_A, headers={}).status_code, 401)
        self.assertEqual(self.db.tables[post_prep.TABLE][0]["status"], "failed")

    def test_refusals(self):
        self.db.tables[post_prep.TABLE] = [
            post_row(POST_A, status="preparing"), post_row(POST_B, status="failed", is_overridden=True),
        ]
        self.assertEqual(self.post(POST_A).status_code, 409)
        self.assertEqual(self.post(POST_B).status_code, 409)
        self.assertEqual(self.post("cccccccc-cccc-4ccc-8ccc-cccccccccccc").status_code, 404)
        self.assertEqual(self.post("not-a-uuid").status_code, 400)


if __name__ == "__main__":
    unittest.main()
