"""Admin panel "Instagram" tab: settings validation (incl. switching on without a connection),
funnel counts in India time, posts paging + signed URLs + per-post counts, per-post update
validation, swap image, the worker's path for swapped (overridden) posts, leads list and CSV.
Fakes only: Supabase in memory, image generation faked. No network, no real database, no real AI."""
from tests import fakes  # noqa: F401  (fake settings first)

import csv
import io
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image

import attempt_log
from config import get_settings
from instagram_tryon import post_prep, posts_admin_api
from instagram_tryon import shop_admin_api as api

SHOP = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
POST_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
POST_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
POST_X = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"  # another shop's
# 2026-12-11 01:30 in India: already "tomorrow" there.
NOW = datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc)


def image_bytes(width=200, height=150, fmt="JPEG", color=(200, 180, 40), mode="RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, (width, height), color).save(buf, format=fmt)
    return buf.getvalue()


def shop_row(shop_id=SHOP, **extra):
    row = {
        "id": shop_id, "name": "Shree Jewels", "ig_enabled": False, "ig_keywords": ["try", "price"],
        "ig_allowed_cities": ["Ahmedabad"], "ig_voucher_text": None, "ig_voucher_valid_days": 7,
        "ig_daily_tryon_limit": 30, "store_address": None, "store_maps_url": None,
    }
    row.update(extra)
    return row


def post_row(post_id=POST_A, shop_id=SHOP, status="ready", created="2026-12-10T10:00:00+00:00", **extra):
    row = {
        "id": post_id, "shop_id": shop_id, "ig_media_id": f"media-{post_id[:4]}", "status": status,
        "permalink": f"https://www.instagram.com/p/{post_id[:4]}/", "caption": "Kundan set " * 30,
        "media_type": "IMAGE", "piece_type": "necklace", "error": None, "is_overridden": False,
        "voucher_text": None, "voucher_valid_days": None, "prepared_at": None,
        "source_frame_path": None, "model_image_path": None, "created_at": created, "updated_at": created,
    }
    row.update(extra)
    return row


def connect(db, shop_id=SHOP, disconnected_at=None):
    db.tables.setdefault("instagram_accounts", []).append(
        {"id": f"acc-{shop_id[:4]}", "shop_id": shop_id, "ig_user_id": "1784", "access_token": "IGAAfake",
         "disconnected_at": disconnected_at}
    )


class Base(unittest.TestCase):
    def setUp(self):
        self.db = fakes.FakeSupabase()
        self.db.tables["shops"] = [shop_row(), shop_row(OTHER, name="Other Shop")]
        attempt_log.configure(client_factory=lambda: self.db, sync=True)

    def shop(self, shop_id=SHOP):
        return next(row for row in self.db.tables["shops"] if row["id"] == shop_id)

    def post(self, post_id):
        return next(row for row in self.db.tables[api.POSTS] if row["id"] == post_id)

    def assert_400(self, fn, *args, contains=""):
        with self.assertRaises(HTTPException) as ctx:
            fn(*args)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn(contains, ctx.exception.detail)
        return ctx.exception.detail


# ---------------------------------------------------------------- settings


class SettingsValidationTests(Base):
    def test_good_values_are_cleaned(self):
        cleaned = api.validate_settings({
            "ig_enabled": False,
            "ig_keywords": ["  Try ", "PRICE", "try", "", "kitna  bhav"],
            "ig_allowed_cities": [" Ahmedabad ", "ahmedabad", "Gandhinagar"],
            "ig_voucher_text": "  10% off making charges ",
            "ig_voucher_valid_days": "14",
            "ig_daily_tryon_limit": 0,
            "store_address": "  CG Road, Ahmedabad ",
            "store_maps_url": " https://maps.app.goo.gl/abc ",
        })
        self.assertEqual(cleaned["ig_keywords"], ["try", "price", "kitna bhav"])
        self.assertEqual(cleaned["ig_allowed_cities"], ["Ahmedabad", "Gandhinagar"])
        self.assertEqual(cleaned["ig_voucher_text"], "10% off making charges")
        self.assertEqual((cleaned["ig_voucher_valid_days"], cleaned["ig_daily_tryon_limit"]), (14, 0))
        self.assertEqual(cleaned["store_address"], "CG Road, Ahmedabad")
        self.assertEqual(cleaned["store_maps_url"], "https://maps.app.goo.gl/abc")

    def test_empty_optional_values_become_null(self):
        cleaned = api.validate_settings({"ig_voucher_text": "", "store_address": " ", "store_maps_url": ""})
        self.assertEqual(cleaned, {"ig_voucher_text": None, "store_address": None, "store_maps_url": None})

    def test_bad_values(self):
        cases = [
            ({"ig_keywords": []}, "at least one keyword"),
            ({"ig_keywords": ["  "]}, "at least one keyword"),
            ({"ig_keywords": [f"k{i}" for i in range(31)]}, "max 30"),
            ({"ig_keywords": ["x" * 31]}, "too long"),
            ({"ig_allowed_cities": []}, "at least one city"),
            ({"ig_allowed_cities": [f"City {i}" for i in range(21)]}, "max 20"),
            ({"ig_allowed_cities": ["y" * 41]}, "max 40"),
            ({"ig_voucher_text": "a" * 81}, "max 80"),
            ({"ig_voucher_text": "line one\nline two"}, "single line"),
            ({"ig_voucher_valid_days": 0}, "1 to 60"),
            ({"ig_voucher_valid_days": 61}, "1 to 60"),
            ({"ig_voucher_valid_days": 2.5}, "1 to 60"),
            ({"ig_daily_tryon_limit": -1}, "0 to 500"),
            ({"ig_daily_tryon_limit": 501}, "0 to 500"),
            ({"ig_daily_tryon_limit": "lots"}, "0 to 500"),
            ({"store_address": "z" * 201}, "max 200"),
            ({"store_maps_url": "http://maps.google.com"}, "https://"),
            ({"store_maps_url": "maps.google.com"}, "https://"),
            ({}, "Nothing to save"),
        ]
        for body, expected in cases:
            with self.subTest(body=str(body)[:60]):
                self.assert_400(api.validate_settings, body, contains=expected)

    def test_every_wrong_field_is_reported(self):
        detail = self.assert_400(api.validate_settings, {"ig_voucher_valid_days": 0, "ig_daily_tryon_limit": 900})
        self.assertIn("Voucher valid days", detail)
        self.assertIn("Daily try-on limit", detail)

    def test_switching_on_needs_a_connected_account(self):
        with self.assertRaises(HTTPException) as ctx:
            api.save_settings(self.db, SHOP, {"ig_enabled": True})
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("Connect this shop's Instagram account first", ctx.exception.detail)
        self.assertFalse(self.shop()["ig_enabled"])

        connect(self.db, disconnected_at="2026-12-01T00:00:00+00:00")  # an old, disconnected one
        with self.assertRaises(HTTPException):
            api.save_settings(self.db, SHOP, {"ig_enabled": True})

        connect(self.db, OTHER)  # another shop's connection does not count
        with self.assertRaises(HTTPException):
            api.save_settings(self.db, SHOP, {"ig_enabled": True})

    def test_save_with_connection_writes_only_this_shop(self):
        connect(self.db)
        result = api.save_settings(
            self.db, SHOP, {"ig_enabled": True, "ig_keywords": ["Rate"], "ig_daily_tryon_limit": 50}
        )
        self.assertTrue(result["ig_enabled"])
        self.assertTrue(result["instagram_connected"])
        self.assertEqual((result["ig_keywords"], result["ig_daily_tryon_limit"]), (["rate"], 50))
        self.assertEqual(self.shop()["ig_allowed_cities"], ["Ahmedabad"])  # untouched (partial save)
        self.assertEqual(self.shop(OTHER)["ig_keywords"], ["try", "price"])
        self.assertFalse(self.shop(OTHER)["ig_enabled"])

    def test_switching_off_never_needs_a_connection(self):
        self.shop()["ig_enabled"] = True
        self.assertFalse(api.save_settings(self.db, SHOP, {"ig_enabled": False})["ig_enabled"])


class EndpointTests(Base):
    def setUp(self):
        super().setUp()
        app = FastAPI()
        app.include_router(api.router)
        self.client = TestClient(app)
        patcher = mock.patch.object(api, "get_supabase_admin_client", return_value=self.db)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.headers = {"X-Admin-Secret": get_settings().ADMIN_PANEL_SECRET}
        self.base = f"/admin/shops/{SHOP}/instagram"

    def test_admin_secret_required_everywhere(self):
        for method, path in [
            ("get", "/settings"), ("put", "/settings"), ("get", "/funnel"), ("get", "/posts"),
            ("put", f"/posts/{POST_A}"), ("post", f"/posts/{POST_A}/image"), ("get", "/leads"), ("get", "/leads.csv"),
        ]:
            with self.subTest(path=path):
                response = getattr(self.client, method)(self.base + path)
                self.assertEqual(response.status_code, 401)

    def test_settings_round_trip(self):
        response = self.client.get(self.base + "/settings", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["ig_keywords"], ["try", "price"])
        self.assertFalse(response.json()["instagram_connected"])

        bad = self.client.put(self.base + "/settings", json={"ig_voucher_valid_days": 99}, headers=self.headers)
        self.assertEqual(bad.status_code, 400)
        self.assertIn("1 to 60", bad.json()["detail"])

        on = self.client.put(self.base + "/settings", json={"ig_enabled": True}, headers=self.headers)
        self.assertEqual(on.status_code, 409)

        ok = self.client.put(self.base + "/settings", json={"ig_voucher_text": "Free cleaning"}, headers=self.headers)
        self.assertEqual((ok.status_code, ok.json()["ig_voucher_text"]), (200, "Free cleaning"))

    def test_unknown_shop_and_bad_ids(self):
        missing = "33333333-3333-4333-8333-333333333333"
        self.assertEqual(self.client.get(f"/admin/shops/{missing}/instagram/settings", headers=self.headers).status_code, 404)
        self.assertEqual(self.client.get("/admin/shops/nope/instagram/settings", headers=self.headers).status_code, 400)
        self.assertEqual(self.client.get(self.base + "/posts?page=0", headers=self.headers).status_code, 400)

    def test_swap_image_upload_endpoint(self):
        self.db.tables[api.POSTS] = [post_row(POST_A, status="failed", error="no clear jewellery image")]
        response = self.client.post(
            f"{self.base}/posts/{POST_A}/image",
            files={"file": ("ring.png", image_bytes(400, 300, "PNG"), "image/png")},
            data={"piece_type": "ring"},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        # IG_MODEL_IMAGE_ENABLED off (default): ready at once, no model image to wait for.
        self.assertEqual((body["status"], body["is_overridden"], body["piece_type"]), ("ready", True, "ring"))
        self.assertTrue(body["source_frame_url"].startswith(get_settings().SUPABASE_URL))

        wrong = self.client.post(
            f"{self.base}/posts/{POST_A}/image",
            files={"file": ("notes.txt", b"hello", "text/plain")},
            headers=self.headers,
        )
        self.assertEqual(wrong.status_code, 400)

    def test_leads_csv_download(self):
        self.db.tables[api.LEADS] = [
            {"id": "l1", "shop_id": SHOP, "created_at": "2026-12-09T06:00:00+00:00", "phone_number": "919876543210",
             "city": "Ahmedabad", "post_id": None, "voucher_code": None, "voucher_expires_at": None,
             "whatsapp_status": "sent", "opted_out_at": None},
        ]
        with mock.patch.object(api, "_utc_now", return_value=NOW):
            response = self.client.get(self.base + "/leads.csv", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response.headers["content-type"])
        self.assertIn('filename="instagram-leads-shree-jewels-2026-12-11.csv"', response.headers["content-disposition"])
        self.assertIn("919876543210", response.text)


# ---------------------------------------------------------------- funnel


class FunnelTests(Base):
    def session(self, created, status, shop_id=SHOP, opened_at=None):
        self.db.tables.setdefault(api.SESSIONS, []).append(
            {"id": f"s{len(self.db.tables.get(api.SESSIONS, []))}", "shop_id": shop_id, "status": status,
             "created_at": created, "opened_at": opened_at}
        )

    def lead(self, created, opted_out_at=None, shop_id=SHOP):
        self.db.tables.setdefault(api.LEADS, []).append(
            {"id": f"l{len(self.db.tables.get(api.LEADS, []))}", "shop_id": shop_id, "created_at": created,
             "opted_out_at": opted_out_at}
        )

    def test_window_starts_at_india_midnight(self):
        # NOW is 2026-12-11 01:30 in India -> the 7 days are 5 Dec .. 11 Dec (India dates).
        self.assertEqual(api.window_start(7, NOW).isoformat(), "2026-12-05T00:00:00+05:30")
        self.assertEqual(api.window_start(30, NOW).isoformat(), "2026-11-12T00:00:00+05:30")
        self.assertEqual(api.window_start(1, NOW).isoformat(), "2026-12-11T00:00:00+05:30")

    def test_counts_by_status_in_india_time(self):
        # 2026-12-04 18:29 UTC = 4 Dec 23:59 India: outside 7 days, inside 30.
        self.session("2026-12-04T18:29:00+00:00", "sent", opened_at="2026-12-04T18:30:00+00:00")
        # 2026-12-04 18:31 UTC = 5 Dec 00:01 India: inside 7 days.
        self.session("2026-12-04T18:31:00+00:00", "dm_sent")
        self.session("2026-12-09T10:00:00+00:00", "opened", opened_at="2026-12-09T10:01:00+00:00")
        self.session("2026-12-09T11:00:00+00:00", "outside_city", opened_at="2026-12-09T11:01:00+00:00")
        self.session("2026-12-10T19:00:00+00:00", "sent", opened_at="2026-12-10T19:01:00+00:00")
        self.session("2026-12-10T19:10:00+00:00", "failed", opened_at="2026-12-10T19:11:00+00:00")
        self.session("2026-12-10T19:20:00+00:00", "limit_reached")
        self.session("2026-11-11T18:29:00+00:00", "sent")  # 11 Nov 23:59 India: outside 30 days
        self.session("2026-12-10T19:00:00+00:00", "sent", shop_id=OTHER)  # another shop
        self.lead("2026-12-04T18:29:00+00:00", opted_out_at="2026-12-06T00:00:00+00:00")
        self.lead("2026-12-10T19:05:00+00:00")
        self.lead("2026-12-10T19:05:00+00:00", shop_id=OTHER)

        result = api.funnel_for(self.db, SHOP, NOW)
        week, month = result["last_7_days"], result["last_30_days"]

        self.assertEqual(week["total_sessions"], 6)
        self.assertEqual(week["by_status"], {
            "dm_sent": 1, "opened": 1, "outside_city": 1, "selfie_taken": 0, "number_given": 0,
            "generating": 0, "sent": 1, "failed": 1, "limit_reached": 1,
        })
        self.assertEqual(
            (week["comments"], week["dms_sent"], week["opened"], week["tryons_sent"], week["leads"], week["opted_out"]),
            (6, 5, 4, 1, 1, 0),
        )
        self.assertEqual(month["total_sessions"], 7)
        self.assertEqual(month["by_status"]["sent"], 2)
        self.assertEqual((month["total_leads"], month["opted_out_leads"]), (2, 1))
        self.assertEqual(result["timezone"], "Asia/Kolkata")


# ---------------------------------------------------------------- posts


class PostsTests(Base):
    def setUp(self):
        super().setUp()
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        self.db.tables[api.POSTS] = [
            post_row(f"{i:08d}-0000-4000-8000-000000000000", created=(start + timedelta(hours=i)).isoformat())
            for i in range(25)
        ]
        self.db.tables[api.POSTS].append(post_row(POST_X, shop_id=OTHER, created="2026-12-31T00:00:00+00:00"))

    def test_paging_newest_first_twenty_a_page(self):
        first = api.list_posts(self.db, SHOP, 1)
        self.assertEqual((first["total"], first["page_size"], first["has_more"]), (25, 20, True))
        self.assertEqual(len(first["posts"]), 20)
        self.assertEqual(first["posts"][0]["id"], "00000024-0000-4000-8000-000000000000")
        self.assertNotIn(POST_X, [post["id"] for post in first["posts"]])
        second = api.list_posts(self.db, SHOP, 2)
        self.assertEqual((len(second["posts"]), second["has_more"]), (5, False))
        self.assertEqual(second["posts"][-1]["id"], "00000000-0000-4000-8000-000000000000")

    def test_signed_urls_caption_and_counts(self):
        newest = "00000024-0000-4000-8000-000000000000"
        self.post(newest).update(
            source_frame_path=f"{SHOP}/{newest}/frame.jpg", model_image_path=f"{SHOP}/{newest}/model.jpg"
        )
        self.db.tables[api.SESSIONS] = [
            {"id": "s1", "shop_id": SHOP, "post_id": newest, "status": "sent"},
            {"id": "s2", "shop_id": SHOP, "post_id": newest, "status": "opened"},
            {"id": "s3", "shop_id": SHOP, "post_id": newest, "status": "sent"},
            {"id": "s4", "shop_id": OTHER, "post_id": newest, "status": "sent"},
        ]
        post = api.list_posts(self.db, SHOP, 1)["posts"][0]
        self.assertEqual(len(post["caption"]), 120)
        self.assertEqual((post["sessions_count"], post["tryons_sent_count"]), (3, 2))
        base = get_settings().SUPABASE_URL.rstrip("/")
        self.assertTrue(post["source_frame_url"].startswith(f"{base}/storage/v1/object/sign/instagram-posts/"))
        self.assertIn("frame.jpg", post["source_frame_url"])
        self.assertIn("model.jpg", post["model_image_url"])
        self.assertEqual(
            sorted(self.db.signed),
            [("instagram-posts", f"{SHOP}/{newest}/frame.jpg", 900), ("instagram-posts", f"{SHOP}/{newest}/model.jpg", 900)],
        )
        other = api.list_posts(self.db, SHOP, 1)["posts"][1]
        self.assertEqual((other["source_frame_url"], other["model_image_url"], other["sessions_count"]), (None, None, 0))
        for key in ("id", "ig_media_id", "permalink", "media_type", "piece_type", "status", "error", "is_overridden",
                    "voucher_text", "voucher_valid_days", "prepared_at"):
            self.assertIn(key, post)
        self.assertNotIn("source_frame_path", post)


class PostUpdateTests(Base):
    def setUp(self):
        super().setUp()
        self.db.tables[api.POSTS] = [post_row(POST_A), post_row(POST_X, shop_id=OTHER)]

    def test_good_update(self):
        result = api.update_post(
            self.db, SHOP, POST_A, {"piece_type": "Earrings", "voucher_text": " 5% off ", "voucher_valid_days": "10"}
        )
        self.assertEqual((result["piece_type"], result["voucher_text"], result["voucher_valid_days"]), ("earrings", "5% off", 10))

    def test_empty_means_shop_default(self):
        self.post(POST_A).update(voucher_text="old", voucher_valid_days=5)
        result = api.update_post(self.db, SHOP, POST_A, {"voucher_text": "", "voucher_valid_days": ""})
        self.assertEqual((result["voucher_text"], result["voucher_valid_days"]), (None, None))

    def test_bad_values(self):
        for body, expected in [
            ({"piece_type": "unknown"}, "Piece type"),
            ({"piece_type": "watch"}, "Piece type"),
            ({"voucher_text": "x" * 81}, "max 80"),
            ({"voucher_text": "a\r\nb"}, "single line"),
            ({"voucher_valid_days": 0}, "1 to 60"),
            ({"voucher_valid_days": 61}, "1 to 60"),
            ({}, "Nothing to save"),
        ]:
            with self.subTest(body=body):
                self.assert_400(api.update_post, self.db, SHOP, POST_A, body, contains=expected)
        self.assertEqual(self.post(POST_A)["piece_type"], "necklace")

    def test_another_shops_post_is_not_found(self):
        with self.assertRaises(HTTPException) as ctx:
            api.update_post(self.db, SHOP, POST_X, {"piece_type": "ring"})
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(self.post(POST_X)["piece_type"], "necklace")


# ---------------------------------------------------------------- swap image


class SwapImageTests(Base):
    def setUp(self):
        super().setUp()
        self.db.tables[api.POSTS] = [
            post_row(POST_A, status="ready", source_frame_path=f"{SHOP}/{POST_A}/frame.jpg",
                     model_image_path=f"{SHOP}/{POST_A}/model.jpg", error=None),
            post_row(POST_B, status="preparing"),
            post_row(POST_X, shop_id=OTHER),
        ]

    @mock.patch.object(get_settings(), "IG_MODEL_IMAGE_ENABLED", True)
    @mock.patch.object(get_settings(), "IG_AUTO_PREP_ENABLED", True)
    def test_swap_sets_override_pending_and_stores_under_the_post(self):
        when = datetime(2026, 12, 10, 9, 30, 15, 123456, tzinfo=timezone.utc)
        result = api.swap_post_image(
            self.db, SHOP, POST_A, image_bytes(3000, 1000, "PNG"), "image/png", piece_type="bangle", now=when
        )
        path = f"{SHOP}/{POST_A}/frame_custom_20261210093015123456.jpg"
        row = self.post(POST_A)
        self.assertEqual(row["source_frame_path"], path)
        self.assertEqual(
            (row["is_overridden"], row["status"], row["model_image_path"], row["error"], row["piece_type"]),
            (True, "pending", None, None, "bangle"),
        )
        stored = self.db.files[("instagram-posts", path)]
        picture = Image.open(io.BytesIO(stored))
        self.assertEqual((picture.format, picture.size), ("JPEG", (1536, 512)))
        self.assertEqual((result["status"], result["model_image_url"]), ("pending", None))
        self.assertEqual(list(self.db.files), [("instagram-posts", path)])  # only the new file written

    def test_swap_with_model_image_off_is_ready_at_once(self):
        self.assertFalse(get_settings().IG_MODEL_IMAGE_ENABLED)
        when = datetime(2026, 12, 10, 9, 30, 15, 123456, tzinfo=timezone.utc)
        result = api.swap_post_image(
            self.db, SHOP, POST_A, image_bytes(800, 600), "image/jpeg", piece_type="ring", now=when
        )
        path = f"{SHOP}/{POST_A}/frame_custom_20261210093015123456.jpg"
        row = self.post(POST_A)
        self.assertEqual(
            (row["source_frame_path"], row["is_overridden"], row["status"], row["model_image_path"], row["error"],
             row["piece_type"]),
            (path, True, "ready", None, None, "ring"),
        )
        self.assertEqual(row["prepared_at"], when.isoformat())
        self.assertEqual((result["status"], result["model_image_url"]), ("ready", None))
        self.assertIn(path, result["source_frame_url"])
        self.assertEqual(list(self.db.files), [("instagram-posts", path)])
        self.assertIsNone(post_prep.claim_next(self.db))  # nothing left for the worker

    def test_piece_type_is_optional_and_webp_with_alpha_works(self):
        api.swap_post_image(self.db, SHOP, POST_A, image_bytes(300, 300, "WEBP", (0, 0, 0, 0), "RGBA"), "image/webp")
        self.assertEqual(self.post(POST_A)["piece_type"], "necklace")
        self.assertTrue(self.post(POST_A)["is_overridden"])

    def test_refusals(self):
        self.assert_400(api.swap_post_image, self.db, SHOP, POST_A, b"not a picture", "image/jpeg", contains="could not be read")
        self.assert_400(api.swap_post_image, self.db, SHOP, POST_A, image_bytes(fmt="GIF"), "image/gif", contains="JPEG, PNG or WebP")
        self.assert_400(api.swap_post_image, self.db, SHOP, POST_A, b"", "image/jpeg", contains="empty")
        self.assert_400(
            api.swap_post_image, self.db, SHOP, POST_A, b"x" * (10 * 1024 * 1024 + 1), "image/jpeg", contains="10 MB"
        )
        self.assert_400(api.swap_post_image, self.db, SHOP, POST_A, image_bytes(), "image/jpeg", "watch", contains="Piece type")
        with self.assertRaises(HTTPException) as busy:
            api.swap_post_image(self.db, SHOP, POST_B, image_bytes(), "image/jpeg")
        self.assertEqual(busy.exception.status_code, 409)
        with self.assertRaises(HTTPException) as other:
            api.swap_post_image(self.db, SHOP, POST_X, image_bytes(), "image/jpeg")
        self.assertEqual(other.exception.status_code, 404)
        self.assertFalse(self.post(POST_A)["is_overridden"])
        self.assertEqual(self.db.files, {})


# ---------------------------------------------------------------- worker: swapped posts


class FakeGenerate:
    def __init__(self):
        self.calls = []

    def __call__(self, client, model_id, image_size, prompt, hero_bytes, hero_mime, fabric_inputs, ai_info=None):
        self.calls.append({"model_id": model_id, "image_size": image_size, "prompt": prompt, "hero": hero_bytes})
        if ai_info is not None:
            ai_info.update(model_id=model_id, image_size=image_size, ai_input_tokens=1500, ai_output_tokens=1290,
                           ai_cost_inr=3.44)
        buf = io.BytesIO()
        Image.new("RGB", (768, 1024), (90, 60, 50)).save(buf, format="PNG")
        return buf.getvalue(), "image/png", "fake-response-id"


class WorkerOverriddenTests(Base):
    def setUp(self):
        super().setUp()
        self.db.tables[api.POSTS] = [post_row(POST_A, status="failed", error="no clear jewellery image")]
        connect(self.db)
        self.generate = FakeGenerate()
        self.read_media = mock.Mock(side_effect=AssertionError("must not read Instagram"))
        self.candidates_for = mock.Mock(side_effect=AssertionError("must not build candidates"))
        self.gemini = fakes.FakeGemini(AssertionError("must not run the picture pick"))

    def runner(self):
        return post_prep.PostPrep(
            client_factory=lambda: self.db, gemini=self.gemini, generate_image=self.generate,
            read_media=self.read_media, candidates_for=self.candidates_for,
        )

    @mock.patch.object(get_settings(), "IG_MODEL_IMAGE_ENABLED", True)
    @mock.patch.object(get_settings(), "IG_AUTO_PREP_ENABLED", True)
    def test_swapped_post_goes_straight_to_the_model_image(self):
        api.swap_post_image(self.db, SHOP, POST_A, image_bytes(800, 600), "image/jpeg", piece_type="earrings")
        frame_path = self.post(POST_A)["source_frame_path"]
        stored = self.db.files[("instagram-posts", frame_path)]

        claimed = post_prep.claim_next(self.db)
        self.assertEqual(claimed["id"], POST_A)
        with mock.patch.object(post_prep, "download_bytes", side_effect=AssertionError("no download")):
            self.assertEqual(self.runner().process(claimed), "ready")

        row = self.post(POST_A)
        self.assertEqual(row["source_frame_path"], frame_path)  # never replaced
        self.assertEqual((row["status"], row["piece_type"], row["error"]), ("ready", "earrings", None))
        self.assertEqual(row["model_image_path"], f"{SHOP}/{POST_A}/model.jpg")
        self.assertIsNotNone(row["prepared_at"])
        self.read_media.assert_not_called()
        self.candidates_for.assert_not_called()
        self.assertEqual(self.gemini.calls, 0)
        self.assertEqual(len(self.generate.calls), 1)
        call = self.generate.calls[0]
        self.assertEqual((call["model_id"], call["image_size"]), ("gemini-nano-banana-2.1", "1K"))
        self.assertEqual(Image.open(io.BytesIO(call["hero"])).size, Image.open(io.BytesIO(stored)).size)
        self.assertEqual(call["prompt"], post_prep.model_image_prompt("earrings"))
        attempt = self.db.only_attempt()
        self.assertEqual((attempt["attempt_type"], attempt["status"], attempt["credits_charged"]),
                         ("ig_model_image", "succeeded", 0))
        self.assertFalse(any(table == "credit_ledger" for table, _op, _p in self.db.log))

    @mock.patch.object(get_settings(), "IG_MODEL_IMAGE_ENABLED", True)
    @mock.patch.object(get_settings(), "IG_AUTO_PREP_ENABLED", True)
    def test_requeue_of_a_swapped_post_redraws_the_model_image_only(self):
        api.swap_post_image(self.db, SHOP, POST_A, image_bytes(), "image/jpeg")
        frame_path = self.post(POST_A)["source_frame_path"]
        self.post(POST_A).update(status="failed", error="model image AI call failed (RuntimeError)")

        result = posts_admin_api.requeue_post_row(self.db, POST_A)
        self.assertEqual((result["status"], result["model_image_only"]), ("pending", True))
        self.assertEqual(self.runner().process(post_prep.claim_next(self.db)), "ready")
        self.assertEqual(self.post(POST_A)["source_frame_path"], frame_path)
        self.assertEqual(len(self.generate.calls), 1)

    @mock.patch.object(get_settings(), "IG_AUTO_PREP_ENABLED", True)
    def test_requeue_of_a_swapped_post_with_model_image_off_only_checks_the_picture(self):
        api.swap_post_image(self.db, SHOP, POST_A, image_bytes(), "image/jpeg", piece_type="earrings")
        frame_path = self.post(POST_A)["source_frame_path"]
        self.post(POST_A).update(status="failed", error="something went wrong")

        result = posts_admin_api.requeue_post_row(self.db, POST_A)
        self.assertEqual((result["status"], result["model_image_only"]), ("pending", True))
        self.assertEqual(self.runner().process(post_prep.claim_next(self.db)), "ready")
        row = self.post(POST_A)
        self.assertEqual((row["status"], row["source_frame_path"], row["piece_type"], row["error"]),
                         ("ready", frame_path, "earrings", None))
        self.assertIsNone(row["model_image_path"])
        self.assertEqual(self.generate.calls, [])
        self.assertEqual(self.gemini.calls, 0)
        self.read_media.assert_not_called()
        self.assertEqual(self.db.attempts(), [])

    def test_missing_swapped_picture_fails_cleanly(self):
        self.post(POST_A).update(status="pending", is_overridden=True, source_frame_path=f"{SHOP}/{POST_A}/gone.jpg")
        self.db.storage_fail[("instagram-posts", "download")] = "Object not found"
        self.assertEqual(self.runner().process(post_prep.claim_next(self.db)), "failed")
        row = self.post(POST_A)
        self.assertEqual(row["status"], "failed")
        self.assertIn("swapped picture could not be read", row["error"])
        self.assertEqual(row["source_frame_path"], f"{SHOP}/{POST_A}/gone.jpg")
        self.assertEqual(self.generate.calls, [])


# ---------------------------------------------------------------- leads


class LeadsTests(Base):
    def setUp(self):
        super().setUp()
        self.db.tables[api.POSTS] = [post_row(POST_A), post_row(POST_X, shop_id=OTHER)]
        self.db.tables[api.LEADS] = [
            {"id": "l1", "shop_id": SHOP, "created_at": "2026-12-10T19:00:00+00:00", "phone_number": "919876543210",
             "city": "Ahmedabad", "post_id": POST_A, "voucher_code": "SJ-0042",
             "voucher_expires_at": "2026-12-18T18:29:59+00:00", "whatsapp_status": "delivered", "opted_out_at": None},
            {"id": "l2", "shop_id": SHOP, "created_at": "2026-11-20T05:00:00+00:00", "phone_number": "919800000001",
             "city": "=HYPERLINK(\"x\")", "post_id": None, "voucher_code": None, "voucher_expires_at": None,
             "whatsapp_status": "failed", "opted_out_at": "2026-11-21T04:30:00+00:00"},
            {"id": "l3", "shop_id": SHOP, "created_at": "2026-10-01T05:00:00+00:00", "phone_number": "919800000002",
             "city": "Gandhinagar", "post_id": None, "voucher_code": None, "voucher_expires_at": None,
             "whatsapp_status": "sent", "opted_out_at": None},
            {"id": "lx", "shop_id": OTHER, "created_at": "2026-12-10T19:00:00+00:00", "phone_number": "919811111111",
             "city": "Surat", "post_id": POST_X, "voucher_code": None, "voucher_expires_at": None,
             "whatsapp_status": "sent", "opted_out_at": None},
        ]

    def test_list_newest_first_with_permalink(self):
        result = api.list_leads(self.db, SHOP, 1)
        self.assertEqual([lead["id"] for lead in result["leads"]], ["l1", "l2", "l3"])
        self.assertEqual((result["total"], result["page_size"], result["has_more"]), (3, 50, False))
        first = result["leads"][0]
        self.assertEqual(first["phone_number"], "919876543210")  # full number in the admin panel
        self.assertEqual(first["post_permalink"], f"https://www.instagram.com/p/{POST_A[:4]}/")
        self.assertEqual(
            set(first), {"id", "created_at", "phone_number", "city", "post_permalink", "voucher_code",
                         "voucher_expires_at", "whatsapp_status", "opted_out_at"},
        )

    def test_list_pages_fifty_at_a_time(self):
        self.db.tables[api.LEADS] = [
            {"id": f"m{i:03d}", "shop_id": SHOP, "created_at": f"2026-12-01T00:{i // 60:02d}:{i % 60:02d}+00:00",
             "phone_number": f"9198{i:08d}", "post_id": None}
            for i in range(60)
        ]
        first, second = api.list_leads(self.db, SHOP, 1), api.list_leads(self.db, SHOP, 2)
        self.assertEqual((len(first["leads"]), first["has_more"]), (50, True))
        self.assertEqual((len(second["leads"]), second["has_more"]), (10, False))
        self.assertEqual(first["leads"][0]["id"], "m059")

    def test_csv_columns_range_and_safety(self):
        filename, text = api.leads_csv(self.db, SHOP, now=NOW)  # default: last 30 days (12 Nov .. 11 Dec India)
        self.assertEqual(filename, "instagram-leads-shree-jewels-2026-12-11.csv")
        rows = list(csv.reader(io.StringIO(text)))
        self.assertEqual(tuple(rows[0]), (
            "created_at", "phone_number", "city", "post_permalink", "voucher_code", "voucher_expires_at",
            "whatsapp_status", "opted_out_at",
        ))
        self.assertEqual(len(rows), 3)  # l1 and l2; l3 is older, lx is another shop's
        self.assertEqual(rows[1], [
            "2026-12-11 00:30", "919876543210", "Ahmedabad", f"https://www.instagram.com/p/{POST_A[:4]}/", "SJ-0042",
            "2026-12-18 23:59", "delivered", "",
        ])
        self.assertEqual(rows[2][2], "'=HYPERLINK(\"x\")")  # never runs as a formula
        self.assertEqual(rows[2][7], "2026-11-21 10:00")

    def test_csv_date_range(self):
        _name, text = api.leads_csv(self.db, SHOP, "2026-10-01", "2026-10-01", now=NOW)
        rows = list(csv.reader(io.StringIO(text)))
        self.assertEqual([row[1] for row in rows[1:]], ["919800000002"])
        self.assert_400(api.leads_csv, self.db, SHOP, "2026-12-10", "2026-12-01", contains="after the end date")
        self.assert_400(api.leads_csv, self.db, SHOP, "10/12/2026", None, contains="date like")


if __name__ == "__main__":
    unittest.main()
