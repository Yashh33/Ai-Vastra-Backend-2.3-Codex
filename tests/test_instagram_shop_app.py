"""Instagram try-on run by the shop itself (shop app "Instagram" tab): shop auth isolation, module
switches, connect from the shop app, refresh / list posts, post set-up (photo + offer), comments
held on posts that are not live and released on go-live, the shop's leads, and the worker's
IG_AUTO_PREP_ENABLED switch.
Fakes only: Supabase in memory, Instagram (Graph API) and storage mocked. No network, no real
database, no AI model, no real Instagram or WhatsApp message."""
from tests import fakes  # noqa: F401  (fake settings first)

import contextlib
import io
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
from PIL import Image

import main
from auth_deps import CurrentShopContext, get_current_shop_context
from config import get_settings
from instagram_tryon import comments, connect_api, post_prep, shop_api
from instagram_tryon import instagram_oauth as ig
from instagram_tryon import shop_admin_api

SHOP = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
POST_OFF = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
POST_LIVE = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
POST_COMMENT_ONLY = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
POST_OTHER = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
IG_USER = "17841400000000001"
OTHER_IG_USER = "17841400000000002"
TOKEN = "IGAAshopFAKEtoken0123456789abcdefghijklmn"
OTHER_TOKEN = "IGAAotherFAKEtoken0123456789abcdefghijklm"
APP_SECRET = "fake-instagram-app-secret-0123456789"
ADMIN_SECRET = "fake-admin-secret-0123456789"
BASE_URL = "https://screen.example.test"
NOW = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat()


def image_bytes(width=800, height=600, fmt="JPEG") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (200, 170, 40)).save(buf, format=fmt)
    return buf.getvalue()


def settings_patches(**overrides):
    values = {
        "INSTAGRAM_APP_ID": "1234567890",
        "INSTAGRAM_APP_SECRET": APP_SECRET,
        "INSTAGRAM_REDIRECT_URI": "https://backend.example.test/instagram/connect/callback",
        "INSTAGRAM_VERIFY_TOKEN": "fake-verify-word-0123456789",
        "INSTAGRAM_GRAPH_VERSION": "v25.0",
        "ADMIN_PANEL_URL": "https://admin.example.test/",
        "TRYON_PUBLIC_BASE_URL": BASE_URL + "/",
        "IG_PUBLIC_COMMENT_REPLY": "true",
    }
    values.update(overrides)
    return [mock.patch.object(get_settings(), key, value) for key, value in values.items()]


class FakeResponse:
    def __init__(self, status_code, body):
        self.status_code, self._body = status_code, body

    def json(self):
        return self._body


class FakeMeta:
    """Meta's HTTP API: records every call, answers DMs and public replies with success."""

    def __init__(self):
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if url.endswith("/messages"):
            return FakeResponse(200, {"recipient_id": "x", "message_id": "mid.1"})
        if url.endswith("/replies"):
            return FakeResponse(200, {"id": "reply-1"})
        return FakeResponse(404, {"error": {"message": "unknown url"}})

    def dm_comment_ids(self):
        return [kw["json"]["recipient"]["comment_id"] for _m, url, kw in self.calls if url.endswith("/messages")]


def post_row(post_id, shop_id=SHOP, **extra):
    row = {
        "id": post_id, "shop_id": shop_id, "ig_media_id": f"m-{post_id[:4]}", "media_type": "VIDEO",
        "permalink": f"https://www.instagram.com/reel/{post_id[:4]}/", "caption": "New set", "piece_type": "unknown",
        "status": "pending", "source_frame_path": None, "model_image_path": None, "is_overridden": False,
        "voucher_text": None, "voucher_valid_days": None, "posted_at": None, "display_url": None,
        "display_url_at": None, "created_at": iso(NOW - timedelta(days=3)), "error": None,
    }
    row.update(extra)
    return row


class Base(unittest.TestCase):
    def setUp(self):
        for patch in settings_patches():
            patch.start()
            self.addCleanup(patch.stop)
        ig.reset_used_states()
        self.db = fakes.FakeSupabase()
        self.db.unique["instagram_posts"] = ("ig_media_id",)
        self.db.unique["ig_tryon_sessions"] = ("code", "ig_comment_id")
        self.db.unique[comments.HELD_TABLE] = ("ig_comment_id",)
        self.db.tables["shops"] = [
            {"id": SHOP, "name": "Demo Jewels", "ig_enabled": True, "is_suspended": False, "fabrics_enabled": True,
             "ig_keywords": ["price", "try"], "ig_daily_tryon_limit": 30, "ig_voucher_text": "Shop-wide offer"},
            {"id": OTHER, "name": "Other Jewels", "ig_enabled": True, "is_suspended": False,
             "ig_keywords": ["price"], "ig_daily_tryon_limit": 30},
        ]
        self.db.tables["instagram_accounts"] = [
            {"id": "acc-1", "shop_id": SHOP, "ig_user_id": IG_USER, "ig_username": "demo_jewels",
             "access_token": TOKEN, "disconnected_at": None, "connected_at": iso(NOW - timedelta(days=1)),
             "token_expires_at": iso(NOW + timedelta(days=50))},
            {"id": "acc-2", "shop_id": OTHER, "ig_user_id": OTHER_IG_USER, "ig_username": "other_jewels",
             "access_token": OTHER_TOKEN, "disconnected_at": None},
        ]
        fresh = iso(NOW - timedelta(hours=1))
        self.db.tables["instagram_posts"] = [
            post_row(POST_OFF, posted_at=iso(NOW - timedelta(days=1)), display_url="https://cdn/off.jpg", display_url_at=fresh),
            post_row(POST_LIVE, media_type="IMAGE", status="ready", source_frame_path=f"{SHOP}/{POST_LIVE}/piece_1.jpg",
                     voucher_text="Free nose pin", voucher_valid_days=15, posted_at=iso(NOW - timedelta(days=5)),
                     display_url="https://cdn/live.jpg", display_url_at=fresh),
            # Known only from a comment: never read from Instagram yet.
            post_row(POST_COMMENT_ONLY, media_type="REELS", permalink=None, caption=None),
            post_row(POST_OTHER, shop_id=OTHER, status="ready", source_frame_path=f"{OTHER}/{POST_OTHER}/frame.jpg",
                     posted_at=iso(NOW), display_url="https://cdn/other.jpg", display_url_at=fresh),
        ]
        self.db.tables["ig_tryon_sessions"] = [
            {"id": "s1", "code": "AAAAAAA1", "shop_id": SHOP, "post_id": POST_LIVE, "ig_comment_id": "old-1",
             "status": "sent", "created_at": iso(NOW - timedelta(days=2))},
            {"id": "s2", "code": "AAAAAAA2", "shop_id": SHOP, "post_id": POST_LIVE, "ig_comment_id": "old-2",
             "status": "opened", "created_at": iso(NOW - timedelta(days=2))},
            {"id": "s3", "code": "AAAAAAA3", "shop_id": OTHER, "post_id": POST_OTHER, "ig_comment_id": "old-3",
             "status": "sent", "created_at": iso(NOW - timedelta(days=1))},
        ]
        self.db.tables["tryon_leads"] = [
            {"id": "l1", "shop_id": SHOP, "session_id": "s1", "post_id": POST_LIVE, "phone_number": "919876543210",
             "city": "Ahmedabad", "voucher_code": "DJ-AAAA", "voucher_expires_at": iso(NOW + timedelta(days=14)),
             "whatsapp_status": "delivered", "created_at": iso(NOW - timedelta(days=2))},
            {"id": "l0", "shop_id": SHOP, "session_id": "s0", "post_id": POST_LIVE, "phone_number": "919800000000",
             "city": "Gandhinagar", "voucher_code": None, "voucher_expires_at": None,
             "whatsapp_status": "read", "created_at": iso(NOW - timedelta(days=20))},
            {"id": "l3", "shop_id": OTHER, "session_id": "s3", "post_id": POST_OTHER, "phone_number": "919111111111",
             "city": "Surat", "voucher_code": "OJ-BBBB", "voucher_expires_at": None,
             "whatsapp_status": "sent", "created_at": iso(NOW - timedelta(days=1))},
        ]
        self.db.tables[comments.HELD_TABLE] = []
        self.out = io.StringIO()

    def post(self, post_id):
        return next(row for row in self.db.tables["instagram_posts"] if row["id"] == post_id)

    def held(self):
        return self.db.tables[comments.HELD_TABLE]


# ---------------------------------------------------------------- endpoints + auth isolation


class EndpointTests(Base):
    def setUp(self):
        super().setUp()
        self.as_shop(SHOP)
        for patch in (
            mock.patch.object(shop_api, "get_supabase_admin_client", lambda: self.db),
            mock.patch.object(ig, "read_media", side_effect=AssertionError("no Instagram read expected")),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(main.app.dependency_overrides.clear)
        self.client = TestClient(main.app, raise_server_exceptions=False)

    def as_shop(self, shop_id):
        main.app.dependency_overrides[get_current_shop_context] = lambda: CurrentShopContext(
            auth_user_id="user-1", email="demo@gmail.com", shop_id=shop_id, role="owner"
        )

    def setup_request(self, post_id, photo=None, **form):
        files = {"photo": ("piece.jpg", photo, "image/jpeg")} if photo is not None else None
        return self.client.post(f"/shop/instagram/posts/{post_id}/setup", data=form, files=files)

    def test_needs_a_shop_login(self):
        main.app.dependency_overrides.clear()
        for method, path in (("get", "/shop/instagram/posts"), ("get", "/shop/instagram/leads"),
                             ("post", f"/shop/instagram/posts/{POST_OFF}/setup"), ("get", "/shop/instagram/status")):
            with self.subTest(path=path):
                self.assertIn(getattr(self.client, method)(path).status_code, (401, 403))

    def test_list_shows_only_own_posts_newest_first(self):
        with mock.patch.object(shop_api, "_utc_now", return_value=NOW), \
                mock.patch.object(ig, "read_media", return_value={"id": "m-cccc", "media_type": "VIDEO",
                                                                  "thumbnail_url": "https://cdn/cover.jpg",
                                                                  "permalink": "https://www.instagram.com/reel/cc/",
                                                                  "timestamp": "2026-11-30T10:00:00+0000"}):
            body = self.client.get("/shop/instagram/posts").json()
        ids = [post["id"] for post in body["posts"]]
        self.assertEqual(ids, [POST_OFF, POST_LIVE, POST_COMMENT_ONLY])  # never the other shop's
        self.assertEqual(body["total"], 3)
        self.assertEqual(body["off_count"], 2)
        live = body["posts"][1]
        self.assertEqual((live["status"], live["media_type"], live["offer_text"], live["valid_days"]),
                         ("live", "Photo", "Free nose pin", 15))
        self.assertIn(f"{SHOP}/{POST_LIVE}/piece_1.jpg", live["piece_photo_url"])
        self.assertEqual((live["tryons_sent_count"], live["leads_count"]), (1, 2))
        off = body["posts"][0]
        self.assertEqual((off["status"], off["media_type"], off["piece_photo_url"], off["valid_days"]),
                         ("off", "Reel", None, 7))
        # The comment-only post was read from Instagram once: picture, type and date filled in.
        comment_only = body["posts"][2]
        self.assertEqual((comment_only["display_url"], comment_only["media_type"]), ("https://cdn/cover.jpg", "Reel"))
        self.assertEqual(self.post(POST_COMMENT_ONLY)["posted_at"], "2026-11-30T10:00:00+00:00")

    def test_setup_of_another_shops_post_is_not_found(self):
        response = self.setup_request(POST_OTHER, image_bytes(), offer_text="Mine now")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.post(POST_OTHER)["source_frame_path"], f"{OTHER}/{POST_OTHER}/frame.jpg")
        self.assertIsNone(self.post(POST_OTHER)["voucher_text"])
        self.assertEqual(self.db.files, {})

    def test_leads_only_own_with_counts(self):
        with mock.patch.object(shop_api, "_utc_now", return_value=NOW):
            body = self.client.get("/shop/instagram/leads").json()
        self.assertEqual([lead["id"] for lead in body["leads"]], ["l1", "l0"])
        first = body["leads"][0]
        self.assertEqual((first["phone_number"], first["city"], first["voucher_code"], first["whatsapp_status"]),
                         ("919876543210", "Ahmedabad", "DJ-AAAA", "delivered"))
        self.assertEqual(first["post_display_url"], "https://cdn/live.jpg")
        self.assertEqual((body["leads_last_7_days"], body["tryons_sent_last_7_days"]), (1, 1))
        self.assertNotIn("919111111111", str(body))

    def test_other_shop_sees_only_its_own(self):
        self.as_shop(OTHER)
        with mock.patch.object(shop_api, "_utc_now", return_value=NOW):
            posts = self.client.get("/shop/instagram/posts").json()["posts"]
            leads = self.client.get("/shop/instagram/leads").json()["leads"]
        self.assertEqual([p["id"] for p in posts], [POST_OTHER])
        self.assertEqual([lead["id"] for lead in leads], ["l3"])
        self.assertEqual(self.setup_request(POST_LIVE, offer_text="x").status_code, 404)

    def test_module_off_is_refused(self):
        self.db.tables["shops"][0]["ig_enabled"] = False
        for method, path in (("get", "/shop/instagram/status"), ("post", "/shop/instagram/connect-url"),
                             ("post", "/shop/instagram/disconnect"), ("post", "/shop/instagram/posts/refresh"),
                             ("get", "/shop/instagram/posts"), ("get", "/shop/instagram/leads")):
            with self.subTest(path=path):
                self.assertEqual(getattr(self.client, method)(path).status_code, 403)
        self.assertEqual(self.setup_request(POST_OFF, image_bytes()).status_code, 403)
        self.assertIsNone(self.db.tables["instagram_accounts"][0]["disconnected_at"])

    def test_setup_goes_live_and_releases_held_comments_after_the_answer(self):
        self.held().append({"id": "h1", "shop_id": SHOP, "post_id": POST_OFF, "ig_comment_id": "c-9",
                            "commented_at": iso(datetime.now(timezone.utc) - timedelta(hours=2)), "status": "held"})
        with mock.patch.object(comments, "release_held_comments") as release:
            response = self.setup_request(POST_OFF, image_bytes(), offer_text="  Flat 5% off  ", valid_days="3")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body["status"], body["offer_text"], body["valid_days"], body["held_comments_count"]),
                         ("live", "Flat 5% off", 3, 1))
        release.assert_called_once_with(SHOP, POST_OFF, client=self.db)

    def test_status_connect_url_and_disconnect(self):
        status_body = self.client.get("/shop/instagram/status").json()
        self.assertEqual((status_body["connected"], status_body["ig_username"]), (True, "demo_jewels"))
        self.assertNotIn(TOKEN, str(status_body))
        url = self.client.post("/shop/instagram/connect-url").json()["authorize_url"]
        state = parse_qs(urlparse(url).query)["state"][0]
        self.assertEqual(ig.verify_state_with_origin(state)[::2], (SHOP, ig.ORIGIN_SHOP))
        after = self.client.post("/shop/instagram/disconnect").json()
        self.assertFalse(after["connected"])
        self.assertIsNone(self.db.tables["instagram_accounts"][1]["disconnected_at"])  # the other shop's stays


# ---------------------------------------------------------------- refresh + pictures


def media(media_id, media_type, **extra):
    item = {"id": media_id, "media_type": media_type, "permalink": f"https://www.instagram.com/p/{media_id}/",
            "timestamp": "2026-12-10T08:00:00+0000"}
    item.update(extra)
    return item


class RefreshTests(Base):
    def test_display_picture_rules(self):
        self.assertEqual(shop_api.display_picture(
            media("1", "VIDEO", media_url="https://cdn/v.mp4", thumbnail_url="https://cdn/cover.jpg")), "https://cdn/cover.jpg")
        # A reel with licensed audio: no media_url, the cover is enough.
        self.assertEqual(shop_api.display_picture(media("2", "VIDEO", thumbnail_url="https://cdn/c2.jpg")), "https://cdn/c2.jpg")
        self.assertEqual(shop_api.display_picture(media("3", "IMAGE", media_url="https://cdn/p.jpg")), "https://cdn/p.jpg")
        carousel = media("4", "CAROUSEL_ALBUM", media_url="https://cdn/first-own.jpg", children={"data": [
            {"media_type": "VIDEO", "media_url": "https://cdn/x.mp4", "thumbnail_url": "https://cdn/child-cover.jpg"},
            {"media_type": "IMAGE", "media_url": "https://cdn/second.jpg"},
        ]})
        self.assertEqual(shop_api.display_picture(carousel), "https://cdn/child-cover.jpg")
        self.assertEqual([shop_api.media_label(t) for t in ("VIDEO", "REELS", "IMAGE", "CAROUSEL_ALBUM", None, "FEED")],
                         ["Reel", "Reel", "Photo", "Carousel", "Post", "Post"])

    def test_refresh_creates_and_updates_only_own_rows(self):
        items = [
            media("m-new1", "VIDEO", thumbnail_url="https://cdn/new1.jpg"),
            media(f"m-{POST_OFF[:4]}", "IMAGE", media_url="https://cdn/off-new.jpg", caption="Updated"),
            media(f"m-{POST_OTHER[:4]}", "IMAGE", media_url="https://cdn/hijack.jpg"),  # another shop's row
        ]
        with mock.patch.object(ig, "list_recent_media", return_value=items) as listing, contextlib.redirect_stdout(self.out):
            result = shop_api.refresh_posts(self.db, SHOP, now=NOW)
        listing.assert_called_once()
        self.assertEqual(listing.call_args.args[0], TOKEN)
        self.assertEqual(result, {"fetched": 3, "created": 1, "updated": 1, "skipped": 1})
        new = next(row for row in self.db.tables["instagram_posts"] if row["ig_media_id"] == "m-new1")
        self.assertEqual((new["shop_id"], new["status"], new["display_url"], new["media_type"], new["posted_at"]),
                         (SHOP, "pending", "https://cdn/new1.jpg", "VIDEO", "2026-12-10T08:00:00+00:00"))
        self.assertEqual((self.post(POST_OFF)["display_url"], self.post(POST_OFF)["caption"]),
                         ("https://cdn/off-new.jpg", "Updated"))
        self.assertEqual(self.post(POST_OTHER)["display_url"], "https://cdn/other.jpg")  # untouched
        self.assertNotIn(TOKEN, self.out.getvalue())

    def test_refresh_needs_a_connection(self):
        self.db.tables["instagram_accounts"][0]["disconnected_at"] = iso(NOW)
        with self.assertRaises(shop_api.HTTPException) as ctx:
            shop_api.refresh_posts(self.db, SHOP, now=NOW)
        self.assertEqual(ctx.exception.status_code, 409)

    def test_instagram_error_is_a_short_502(self):
        error = ig.InstagramApiError("media list", 400, "Invalid OAuth access token")
        with mock.patch.object(ig, "list_recent_media", side_effect=error), contextlib.redirect_stdout(self.out):
            with self.assertRaises(shop_api.HTTPException) as ctx:
                shop_api.refresh_posts(self.db, SHOP, now=NOW)
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertNotIn("OAuth", ctx.exception.detail)

    def test_stale_pictures_are_read_again_fresh_ones_not(self):
        rows = [dict(self.post(POST_OFF)), dict(self.post(POST_COMMENT_ONLY))]
        rows[0]["display_url_at"] = iso(NOW - timedelta(hours=5))
        reads = []

        def read(media_id, token, http=None):
            reads.append((media_id, token))
            return media(media_id, "VIDEO", thumbnail_url=f"https://cdn/{media_id}.jpg")

        with mock.patch.object(ig, "read_media", side_effect=read):
            shop_api.refresh_stale_pictures(self.db, SHOP, rows, now=NOW)
            self.assertEqual(sorted(reads), sorted([(rows[0]["ig_media_id"], TOKEN), (rows[1]["ig_media_id"], TOKEN)]))
            reads.clear()
            shop_api.refresh_stale_pictures(self.db, SHOP, rows, now=NOW + timedelta(hours=1))
            self.assertEqual(reads, [])  # read less than 4 hours ago
        self.assertEqual(rows[1]["display_url"], f"https://cdn/{rows[1]['ig_media_id']}.jpg")

    def test_failed_read_keeps_the_old_link_and_waits(self):
        row = dict(self.post(POST_OFF), display_url_at=iso(NOW - timedelta(days=1)))
        with mock.patch.object(ig, "read_media", side_effect=ig.InstagramApiError("media read", 400, "gone")):
            shop_api.refresh_stale_pictures(self.db, SHOP, [row], now=NOW)
        self.assertEqual(self.post(POST_OFF)["display_url"], "https://cdn/off.jpg")
        self.assertEqual(self.post(POST_OFF)["display_url_at"], iso(NOW))


# ---------------------------------------------------------------- set up a post


class SetupTests(Base):
    def setup(self, post_id=POST_OFF, **kwargs):
        with contextlib.redirect_stdout(self.out):
            return shop_api.setup_post(self.db, SHOP, post_id, now=NOW, **kwargs)

    def assert_400(self, contains, post_id=POST_OFF, **kwargs):
        with self.assertRaises(shop_api.HTTPException) as ctx:
            self.setup(post_id, **kwargs)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn(contains, ctx.exception.detail)

    def test_photo_required_the_first_time(self):
        self.assert_400("photo", offer_text="Free gift")
        self.assertEqual(self.post(POST_OFF)["status"], "pending")
        self.assertIsNone(self.post(POST_OFF)["voucher_text"])

    def test_first_setup_saves_photo_offer_and_goes_live(self):
        body = self.setup(photo=image_bytes(3000, 1500, "PNG"), content_type="image/png", offer_text=" Flat 10% off ")
        path = f"{SHOP}/{POST_OFF}/piece_20261211090000000000.jpg"
        row = self.post(POST_OFF)
        self.assertEqual(
            (row["source_frame_path"], row["status"], row["is_overridden"], row["model_image_path"],
             row["voucher_text"], row["voucher_valid_days"], row["error"]),
            (path, "ready", True, None, "Flat 10% off", 7, None),
        )
        picture = Image.open(io.BytesIO(self.db.files[("instagram-posts", path)]))
        self.assertEqual((picture.format, max(picture.size)), ("JPEG", 1536))
        self.assertEqual((body["status"], body["offer_text"], body["valid_days"]), ("live", "Flat 10% off", 7))
        self.assertTrue(comments.post_is_live(row))

    def test_offer_rules(self):
        self.assert_400("at most 60", photo=image_bytes(), offer_text="x" * 61)
        self.assert_400("single line", photo=image_bytes(), offer_text="line one\nline two")
        self.assertEqual(self.db.files, {})  # nothing uploaded when a field is wrong
        self.setup(photo=image_bytes(), offer_text="y" * 60)
        self.assertEqual(self.post(POST_OFF)["voucher_text"], "y" * 60)

    def test_empty_offer_means_no_offer_not_the_shop_default(self):
        self.setup(photo=image_bytes(), offer_text="   ")
        self.assertEqual(self.post(POST_OFF)["voucher_text"], "")
        from instagram_tryon import public_api
        self.assertEqual(public_api.voucher_terms(self.post(POST_OFF), self.db.tables["shops"][0])[0], None)
        # Not sent at all on the first set-up: no offer either.
        self.post(POST_COMMENT_ONLY)["voucher_text"] = None
        self.setup(POST_COMMENT_ONLY, photo=image_bytes())
        self.assertEqual(self.post(POST_COMMENT_ONLY)["voucher_text"], "")

    def test_valid_days_3_7_15_default_7(self):
        for bad in ("5", "0", "30", "seven"):
            with self.subTest(days=bad):
                self.assert_400("3, 7 or 15", photo=image_bytes(), valid_days=bad)
        for good in ("3", "7", "15"):
            self.setup(photo=image_bytes(), valid_days=good)
            self.assertEqual(self.post(POST_OFF)["voucher_valid_days"], int(good))
        self.setup(POST_COMMENT_ONLY, photo=image_bytes(), valid_days="")
        self.assertEqual(self.post(POST_COMMENT_ONLY)["voucher_valid_days"], 7)

    def test_photo_checks(self):
        self.assert_400("could not be read", photo=b"not a picture", content_type="image/jpeg")
        self.assert_400("JPEG, PNG or WebP", photo=image_bytes(fmt="GIF"), content_type="image/gif")
        self.assert_400("10 MB", photo=b"x" * (10 * 1024 * 1024 + 1), content_type="image/jpeg")
        self.assert_400("Piece type", photo=image_bytes(), piece_type="watch")
        self.assertEqual(self.db.files, {})

    def test_editing_a_live_post(self):
        old_path = self.post(POST_LIVE)["source_frame_path"]
        body = self.setup(POST_LIVE, offer_text="", valid_days="3")
        row = self.post(POST_LIVE)
        self.assertEqual((row["source_frame_path"], row["voucher_text"], row["voucher_valid_days"], row["status"]),
                         (old_path, "", 3, "ready"))
        self.assertEqual((body["status"], body["offer_text"]), ("live", None))
        # A new photo replaces the old one.
        later = NOW + timedelta(minutes=5)
        with contextlib.redirect_stdout(self.out):
            shop_api.setup_post(self.db, SHOP, POST_LIVE, photo=image_bytes(), now=later, piece_type="Necklace")
        row = self.post(POST_LIVE)
        self.assertEqual(row["source_frame_path"], f"{SHOP}/{POST_LIVE}/piece_20261211090500000000.jpg")
        self.assertEqual((row["voucher_text"], row["voucher_valid_days"], row["piece_type"]), ("", 3, "necklace"))

    def test_post_being_prepared_by_the_worker_is_refused(self):
        self.post(POST_OFF)["status"] = "preparing"
        with self.assertRaises(shop_api.HTTPException) as ctx:
            self.setup(photo=image_bytes())
        self.assertEqual(ctx.exception.status_code, 409)


# ---------------------------------------------------------------- held comments


def comment_value(comment_id, media_id, text="Price?", sender="998877"):
    return {"id": comment_id, "text": text, "from": {"id": sender, "username": "riya"},
            "media": {"id": media_id, "media_product_type": "REELS"}}


class HeldCommentTests(Base):
    def handle(self, value, meta, now=NOW):
        with contextlib.redirect_stdout(self.out):
            return comments.handle_comment(IG_USER, value, client=self.db, http=meta, now=now)

    def release(self, meta, now=NOW, post_id=POST_OFF):
        with contextlib.redirect_stdout(self.out):
            return comments.release_held_comments(SHOP, post_id, client=self.db, http=meta, now=now)

    def go_live(self, post_id=POST_OFF):
        self.post(post_id).update(status="ready", source_frame_path=f"{SHOP}/{post_id}/piece.jpg")

    def test_comment_on_an_off_post_is_held_without_dm_or_charge(self):
        meta = FakeMeta()
        self.assertEqual(self.handle(comment_value("c-1", f"m-{POST_OFF[:4]}"), meta), "held")
        self.assertEqual(meta.calls, [])
        [held] = self.held()
        self.assertEqual(
            {k: held[k] for k in ("shop_id", "post_id", "ig_comment_id", "ig_commenter_id", "status", "commented_at")},
            {"shop_id": SHOP, "post_id": POST_OFF, "ig_comment_id": "c-1", "ig_commenter_id": "998877",
             "status": "held", "commented_at": iso(NOW)},
        )
        self.assertNotIn("text", held)  # the comment text is never kept
        self.assertEqual([s for s in self.db.tables["ig_tryon_sessions"] if s["ig_comment_id"] == "c-1"], [])
        self.assertNotIn("credit_ledger", self.db.tables)
        # The same event again: still one held row.
        self.assertEqual(self.handle(comment_value("c-1", f"m-{POST_OFF[:4]}"), meta), "ignored:duplicate")
        self.assertEqual(len(self.held()), 1)

    def test_comment_on_a_new_post_creates_it_and_is_held(self):
        meta = FakeMeta()
        self.assertEqual(self.handle(comment_value("c-2", "m-brand-new"), meta), "held")
        new = next(row for row in self.db.tables["instagram_posts"] if row["ig_media_id"] == "m-brand-new")
        self.assertEqual((new["shop_id"], new["status"]), (SHOP, "pending"))
        self.assertEqual(self.held()[0]["post_id"], new["id"])

    def test_comment_on_a_live_post_works_as_before(self):
        meta = FakeMeta()
        self.assertEqual(self.handle(comment_value("c-3", f"m-{POST_LIVE[:4]}"), meta), "dm_sent")
        self.assertEqual(meta.dm_comment_ids(), ["c-3"])
        self.assertEqual(self.held(), [])
        session = next(s for s in self.db.tables["ig_tryon_sessions"] if s["ig_comment_id"] == "c-3")
        self.assertEqual((session["post_id"], session["status"]), (POST_LIVE, "dm_sent"))

    def test_no_keyword_is_never_held(self):
        self.assertEqual(self.handle(comment_value("c-4", f"m-{POST_OFF[:4]}", text="so pretty"), FakeMeta()),
                         "ignored:no_keyword")
        self.assertEqual(self.held(), [])

    def test_release_sends_young_comments_and_expires_old_ones(self):
        meta = FakeMeta()
        for comment_id, age in (("young-1", timedelta(hours=3)), ("young-2", timedelta(days=6, hours=23)),
                                ("old-7d", timedelta(days=7)), ("old-9d", timedelta(days=9))):
            self.handle(comment_value(comment_id, f"m-{POST_OFF[:4]}"), meta, now=NOW - age)
        self.assertEqual(meta.calls, [])
        self.go_live()
        counts = self.release(meta)
        self.assertEqual((counts["sent"], counts["expired"]), (2, 2))
        self.assertEqual(sorted(meta.dm_comment_ids()), ["young-1", "young-2"])
        self.assertEqual(len([c for c in meta.calls if c[1].endswith("/replies")]), 2)  # "Check your DM 📩"
        status = {row["ig_comment_id"]: row["status"] for row in self.held()}
        self.assertEqual(status, {"young-1": "released", "young-2": "released", "old-7d": "expired", "old-9d": "expired"})
        sessions_now = {s["ig_comment_id"]: s for s in self.db.tables["ig_tryon_sessions"]}
        self.assertEqual((sessions_now["young-1"]["post_id"], sessions_now["young-1"]["status"]), (POST_OFF, "dm_sent"))
        self.assertNotIn("old-7d", sessions_now)
        # Released once only: a second go-live sends nothing.
        again = self.release(meta)
        self.assertEqual(again["sent"], 0)
        self.assertEqual(len(meta.dm_comment_ids()), 2)
        self.assertNotIn(TOKEN, self.out.getvalue())

    def test_release_respects_the_daily_limit(self):
        self.db.tables["shops"][0]["ig_daily_tryon_limit"] = 2  # 2 sessions today already: no room left
        self.db.tables["ig_tryon_sessions"].append(
            {"id": "s9", "code": "AAAAAAA9", "shop_id": SHOP, "ig_comment_id": "today-1", "status": "sent",
             "created_at": iso(NOW - timedelta(hours=1))})
        self.db.tables["ig_tryon_sessions"].append(
            {"id": "s8", "code": "AAAAAAA8", "shop_id": SHOP, "ig_comment_id": "today-2", "status": "sent",
             "created_at": iso(NOW - timedelta(hours=1))})
        meta = FakeMeta()
        for comment_id in ("h-1", "h-2"):
            self.handle(comment_value(comment_id, f"m-{POST_OFF[:4]}"), meta, now=NOW - timedelta(hours=2))
        self.go_live()
        counts = self.release(meta)
        self.assertEqual((counts["sent"], counts["limit_reached"]), (0, 2))
        self.assertEqual(meta.calls, [])
        limited = [s for s in self.db.tables["ig_tryon_sessions"] if s["ig_comment_id"] in ("h-1", "h-2")]
        self.assertEqual({s["status"] for s in limited}, {"limit_reached"})

    def test_release_waits_while_post_not_live_or_not_connected(self):
        meta = FakeMeta()
        self.handle(comment_value("h-1", f"m-{POST_OFF[:4]}"), meta)
        self.assertEqual(self.release(meta)["waiting"], 1)  # still off
        self.go_live()
        self.db.tables["instagram_accounts"][0]["disconnected_at"] = iso(NOW)
        self.assertEqual(self.release(meta)["waiting"], 1)
        self.assertEqual((meta.calls, self.held()[0]["status"]), ([], "held"))
        self.db.tables["instagram_accounts"][0]["disconnected_at"] = None
        self.assertEqual(self.release(meta)["sent"], 1)

    def test_release_never_raises(self):
        self.db.fail[(comments.HELD_TABLE, "select")] = "down"
        self.assertEqual(self.release(FakeMeta())["sent"], 0)


# ---------------------------------------------------------------- worker switch


class WorkerSwitchTests(Base):
    def runner(self, **kwargs):
        options = dict(
            client_factory=lambda: self.db, gemini=fakes.FakeGemini(AssertionError("no AI call")),
            generate_image=mock.Mock(side_effect=AssertionError("no image model call")),
            read_media=mock.Mock(side_effect=AssertionError("no Instagram read")),
            candidates_for=mock.Mock(side_effect=AssertionError("no frames")),
            memory_mb=lambda: 100.0,
        )
        options.update(kwargs)
        return post_prep.PostPrep(**options)

    def test_auto_prep_off_claims_nothing(self):
        self.assertFalse(get_settings().IG_AUTO_PREP_ENABLED)
        runner = self.runner()
        with contextlib.redirect_stdout(self.out):
            wait = runner.tick()
            runner.tick()
        self.assertEqual(wait, post_prep.AUTO_PREP_OFF_WAIT_SECONDS)
        self.assertEqual(self.post(POST_OFF)["status"], "pending")
        self.assertEqual(self.post(POST_COMMENT_ONLY)["status"], "pending")
        runner.read_media.assert_not_called()
        runner.candidates_for.assert_not_called()
        self.assertEqual(self.out.getvalue().count("IG_AUTO_PREP_ENABLED=false"), 1)  # logged once

    def test_post_made_ready_by_the_worker_releases_held_comments(self):
        release = mock.Mock()
        self.db.files[("instagram-posts", f"{SHOP}/{POST_OFF}/frame.jpg")] = image_bytes()
        self.post(POST_OFF).update(status="preparing", is_overridden=True, source_frame_path=f"{SHOP}/{POST_OFF}/frame.jpg")
        with contextlib.redirect_stdout(self.out):
            outcome = self.runner(release_held=release).process(dict(self.post(POST_OFF)))
        self.assertEqual(outcome, "ready")
        release.assert_called_once_with(SHOP, POST_OFF)


# ---------------------------------------------------------------- connect from the shop app


class ConnectOriginTests(Base):
    class Meta:
        def __init__(self, fail_subscribe=False):
            self.calls, self.fail_subscribe = [], fail_subscribe

        def request(self, method, url, **kwargs):
            self.calls.append(url)
            if url == ig.SHORT_TOKEN_URL:
                return FakeResponse(200, {"access_token": "IGAAshortFAKE0123456789abcdefghij", "user_id": "x"})
            if url.endswith("/access_token"):
                return FakeResponse(200, {"access_token": "IGAAlongFAKE0123456789abcdefghijkl", "expires_in": 5183944})
            if url.endswith("/v25.0/me"):
                return FakeResponse(200, {"user_id": "17841400000000099", "username": "new_shop"})
            if url.endswith("/me/subscribed_apps"):
                if self.fail_subscribe:
                    return FakeResponse(400, {"error": {"message": "nope"}})
                return FakeResponse(200, {"success": True})
            return FakeResponse(404, {})

    def callback(self, state, meta):
        self.db.tables["instagram_accounts"] = [self.db.tables["instagram_accounts"][1]]  # SHOP not connected yet
        with contextlib.redirect_stdout(self.out):
            return connect_api.handle_callback(code="AQBcode#_", state=state, client=self.db, http=meta, now=NOW)

    def test_shop_app_login_returns_to_the_shop_app_and_subscribes_webhooks(self):
        meta = self.Meta()
        response = self.callback(ig.make_state(SHOP, origin=ig.ORIGIN_SHOP), meta)
        self.assertEqual(response.headers["location"], f"{BASE_URL}/instagram?connected=1")
        self.assertTrue(any(url.endswith("/me/subscribed_apps") for url in meta.calls))
        self.assertIn(("shop_id", SHOP), {("shop_id", row["shop_id"]) for row in self.db.tables["instagram_accounts"]})

    def test_shop_app_login_errors_come_back_as_a_short_code(self):
        response = self.callback(ig.make_state(SHOP, origin=ig.ORIGIN_SHOP), self.Meta(fail_subscribe=True))
        self.assertEqual(response.headers["location"], f"{BASE_URL}/instagram?connect_error=webhook_subscribe_failed")
        expired = ig.make_state(SHOP, now=NOW.timestamp() - 3600, origin=ig.ORIGIN_SHOP)
        response = self.callback(expired, self.Meta())
        self.assertEqual(response.headers["location"], f"{BASE_URL}/instagram?connect_error=expired_state")

    def test_admin_panel_login_unchanged(self):
        response = self.callback(ig.make_state(SHOP), self.Meta())
        self.assertEqual(response.headers["location"],
                         f"https://admin.example.test/shops/{SHOP}/settings?instagram=connected")

    def test_origin_cannot_be_forged(self):
        state = ig.make_state(SHOP)
        payload, signature = state.split(".")
        forged = ig._b64(ig._unb64(payload) + b"|shop") + "." + signature
        with self.assertRaises(ig.StateError):
            ig.verify_state_with_origin(forged)


# ---------------------------------------------------------------- module switches


class ModuleSwitchTests(Base):
    def setUp(self):
        super().setUp()
        patch = mock.patch("admin_api.get_supabase_admin_client", lambda: self.db)
        patch.start()
        self.addCleanup(patch.stop)
        self.client = TestClient(main.app, raise_server_exceptions=False)

    def patch_modules(self, body, shop_id=SHOP):
        return self.client.patch(f"/admin/shops/{shop_id}/modules", json=body, headers={"X-Admin-Secret": ADMIN_SECRET})

    def test_admin_switches_only_what_is_sent(self):
        response = self.patch_modules({"fabrics_enabled": False})
        self.assertEqual(response.json(), {"shop_id": SHOP, "fabrics_enabled": False, "ig_enabled": True})
        self.assertEqual(self.patch_modules({"ig_enabled": False}).json()["fabrics_enabled"], False)
        shop = self.db.tables["shops"][0]
        self.assertEqual((shop["fabrics_enabled"], shop["ig_enabled"]), (False, False))
        self.assertEqual(self.db.tables["shops"][1].get("fabrics_enabled"), None)  # other shop untouched
        self.assertEqual(self.patch_modules({}).status_code, 400)
        self.assertIn(self.client.patch(f"/admin/shops/{SHOP}/modules", json={"ig_enabled": True}).status_code, (401, 403))

    def test_me_returns_both_switches(self):
        self.db.tables["shops"][0].update(fabrics_enabled=False, ig_enabled=True)
        main._me_shop_summary_cache.clear()
        self.addCleanup(main._me_shop_summary_cache.clear)
        main.app.dependency_overrides[get_current_shop_context] = lambda: CurrentShopContext(
            auth_user_id="user-1", email="demo@gmail.com", shop_id=SHOP, role="owner"
        )
        self.addCleanup(main.app.dependency_overrides.clear)
        with mock.patch.object(main, "get_supabase_admin_client", lambda: self.db), \
                mock.patch.object(main, "_get_credits_balance", lambda shop_id: 10):
            body = self.client.get("/me").json()
        self.assertEqual((body["fabrics_enabled"], body["ig_enabled"]), (False, True))

    def test_instagram_settings_save_works_when_module_on_but_not_connected(self):
        self.db.tables["instagram_accounts"] = []
        out = shop_admin_api.save_settings(self.db, SHOP, {"ig_enabled": True, "ig_daily_tryon_limit": 10})
        self.assertEqual((out["ig_enabled"], out["ig_daily_tryon_limit"]), (True, 10))
        self.db.tables["shops"][1]["ig_enabled"] = False
        with self.assertRaises(shop_admin_api.HTTPException) as ctx:  # switching ON from off still needs Instagram
            shop_admin_api.save_settings(self.db, OTHER, {"ig_enabled": True})
        self.assertEqual(ctx.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
