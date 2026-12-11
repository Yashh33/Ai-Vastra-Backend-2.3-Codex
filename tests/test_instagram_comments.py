"""Instagram comment -> DM: webhook verification, signature check, keyword matching, the comment
handler (own comment, duplicate, daily limit, happy path, plain-text fallback, failures,
disconnected account) and get_session_by_code.
Mocked: Supabase (in memory) and Meta's HTTP API. No network, no real database, no AI."""
from tests import fakes  # noqa: F401  (fake settings first)

import contextlib
import hashlib
import hmac
import io
import json
import logging
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from fastapi.testclient import TestClient

from config import get_settings
from instagram_tryon import comments, connect_api, sessions, webhook_api
from instagram_tryon import instagram_oauth as ig

SHOP = "11111111-1111-4111-8111-111111111111"
OTHER_SHOP = "22222222-2222-4222-8222-222222222222"
IG_USER = "17841400000000001"
COMMENTER = "998877665544"
APP_SECRET = "fake-instagram-app-secret-0123456789"
VERIFY_TOKEN = "fake-verify-word-0123456789"
TOKEN = "IGAAshopFAKEtoken0123456789abcdefghijklmn"
BASE_URL = "https://tryon.example.test"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)  # 17:30 in India
KEYWORDS = ["try", "price", "rate", "details", "bhav", "kitna"]
LIVE_POST = "33333333-3333-4333-8333-333333333333"


def live_post_row():
    """A live post (the shop's piece photo is set): comments on it get the DM at once, as before."""
    return {"id": LIVE_POST, "shop_id": SHOP, "ig_media_id": "m-1", "media_type": "REELS", "status": "ready",
            "source_frame_path": f"{SHOP}/{LIVE_POST}/piece.jpg", "piece_type": "unknown"}


def settings_patches(**overrides):
    values = {
        "INSTAGRAM_APP_SECRET": APP_SECRET,
        "INSTAGRAM_VERIFY_TOKEN": VERIFY_TOKEN,
        "TRYON_PUBLIC_BASE_URL": BASE_URL + "/",
        "IG_PUBLIC_COMMENT_REPLY": "true",
        "INSTAGRAM_GRAPH_VERSION": "v25.0",
    }
    values.update(overrides)
    return [mock.patch.object(get_settings(), key, value) for key, value in values.items()]


class FakeResponse:
    def __init__(self, status_code, body):
        self.status_code, self._body = status_code, body

    def json(self):
        return self._body


class FakeMeta:
    """Records every call. `answers` maps a URL piece to a list of responses used in order
    (an Exception in the list is raised, like a dropped connection)."""

    def __init__(self, answers=None):
        self.calls = []
        self.answers = answers or {}

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        for piece, queue in self.answers.items():
            if piece in url and queue:
                answer = queue.pop(0)
                if isinstance(answer, BaseException):
                    raise answer
                return answer
        if url.endswith("/messages"):
            return FakeResponse(200, {"recipient_id": COMMENTER, "message_id": "mid.1"})
        if url.endswith("/replies"):
            return FakeResponse(200, {"id": "reply-1"})
        return FakeResponse(404, {"error": {"message": "unknown"}})

    def dm_calls(self):
        return [c for c in self.calls if c[1].endswith("/messages")]

    def reply_calls(self):
        return [c for c in self.calls if c[1].endswith("/replies")]


def comment(text="Price?", *, comment_id="c-1", sender_id=COMMENTER, username="riya_k", media_id="m-1"):
    return {
        "id": comment_id,
        "text": text,
        "from": {"id": sender_id, "username": username},
        "media": {"id": media_id, "media_product_type": "REELS"},
    }


def webhook_body(*values, entry_id=IG_USER):
    return {
        "object": "instagram",
        "entry": [{"id": entry_id, "time": 1, "changes": [{"field": "comments", "value": v} for v in values]}],
    }


class _Base(unittest.TestCase):
    def setUp(self):
        for patch in settings_patches():
            patch.start()
            self.addCleanup(patch.stop)
        self.db = fakes.FakeSupabase()
        self.db.unique["ig_tryon_sessions"] = ("code", "ig_comment_id")
        self.db.unique["instagram_posts"] = ("ig_media_id",)
        self.db.tables["shops"] = [{
            "id": SHOP, "name": "Demo Jewels", "ig_enabled": True, "is_suspended": False,
            "ig_keywords": list(KEYWORDS), "ig_daily_tryon_limit": 30,
            "store_address": "CG Road", "store_maps_url": "https://maps.example/x",
        }]
        self.db.tables["instagram_accounts"] = [{
            "id": "acc-1", "shop_id": SHOP, "ig_user_id": IG_USER, "ig_username": "demo_jewels",
            "access_token": TOKEN, "disconnected_at": None,
        }]
        self.db.tables["instagram_posts"] = [live_post_row()]
        self.out = io.StringIO()

    def shop(self):
        return self.db.tables["shops"][0]

    def sessions(self):
        return self.db.tables.get("ig_tryon_sessions", [])

    def posts(self):
        return self.db.tables.get("instagram_posts", [])

    def handle(self, value, meta=None, entry_id=IG_USER):
        meta = meta or FakeMeta()
        with contextlib.redirect_stdout(self.out):
            result = comments.handle_comment(entry_id, value, client=self.db, http=meta, now=NOW)
        return result, meta

    def assert_token_never_logged(self):
        self.assertNotIn(TOKEN, self.out.getvalue())
        self.assertNotIn(APP_SECRET, self.out.getvalue())


# ---------------------------------------------------------------- endpoints

class WebhookEndpointTests(_Base):
    def setUp(self):
        super().setUp()
        from main import app

        self.client = TestClient(app, raise_server_exceptions=False)

    def get(self, mode="subscribe", token=VERIFY_TOKEN, challenge="12345"):
        with contextlib.redirect_stdout(self.out):
            return self.client.get(
                "/webhook/instagram",
                params={"hub.mode": mode, "hub.verify_token": token, "hub.challenge": challenge},
            )

    def post(self, body: bytes, signature=None):
        headers = {"Content-Type": "application/json"}
        if signature is not None:
            headers["X-Hub-Signature-256"] = signature
        with contextlib.redirect_stdout(self.out):
            return self.client.post("/webhook/instagram", content=body, headers=headers)

    @staticmethod
    def sign(body: bytes, secret=APP_SECRET) -> str:
        return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    def test_verification_returns_the_challenge(self):
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "12345")
        self.assertTrue(response.headers["content-type"].startswith("text/plain"))

    def test_verification_wrong_token_or_mode(self):
        self.assertEqual(self.get(token="wrong").status_code, 403)
        self.assertEqual(self.get(mode="unsubscribe").status_code, 403)

    def test_verification_refused_when_token_not_configured(self):
        with mock.patch.object(get_settings(), "INSTAGRAM_VERIFY_TOKEN", ""):
            self.assertEqual(self.get(token="").status_code, 403)

    def test_valid_signature_accepted_and_processed_in_background(self):
        body = json.dumps(webhook_body(comment())).encode()
        with mock.patch.object(comments, "handle_webhook_body") as handler:
            response = self.post(body, self.sign(body))
        self.assertEqual(response.status_code, 200)
        handler.assert_called_once_with(json.loads(body))

    def test_wrong_signature_rejected(self):
        body = json.dumps(webhook_body(comment())).encode()
        with mock.patch.object(comments, "handle_webhook_body") as handler:
            self.assertEqual(self.post(body, self.sign(body, "another-secret-123456")).status_code, 403)
            self.assertEqual(self.post(body, self.sign(b"other body")).status_code, 403)
            self.assertEqual(self.post(body, "sha256=").status_code, 403)
            self.assertEqual(self.post(body, self.sign(body).replace("sha256=", "sha1=")).status_code, 403)
        handler.assert_not_called()

    def test_missing_signature_rejected(self):
        body = json.dumps(webhook_body(comment())).encode()
        with mock.patch.object(comments, "handle_webhook_body") as handler:
            self.assertEqual(self.post(body).status_code, 403)
        handler.assert_not_called()

    def test_rejected_when_app_secret_not_configured(self):
        body = b"{}"
        with mock.patch.object(get_settings(), "INSTAGRAM_APP_SECRET", ""):
            self.assertEqual(self.post(body, "sha256=" + hmac.new(b"", body, hashlib.sha256).hexdigest()).status_code, 403)

    def test_access_log_hides_the_verify_token(self):
        record = logging.LogRecord(
            "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
            ("1.2.3.4:5", "GET", f"/webhook/instagram?hub.verify_token={VERIFY_TOKEN}", "1.1", 200), None,
        )
        connect_api._HideCallbackQuery().filter(record)
        self.assertNotIn(VERIFY_TOKEN, record.getMessage())


# ---------------------------------------------------------------- keywords

class KeywordTests(unittest.TestCase):
    def test_whole_word_matches(self):
        for text in ("Price?", "price pls", "PRICE", "what's the price!!", "price,size?", "Try"):
            self.assertIsNotNone(comments.keyword_match(text, KEYWORDS), text)

    def test_part_of_a_word_does_not_match(self):
        for text in ("priceless", "pricey", "retry", "trying", "bhavna", "corporate", "nice!!"):
            self.assertIsNone(comments.keyword_match(text, KEYWORDS), text)

    def test_hindi_words(self):
        self.assertEqual(comments.keyword_match("Bhav kya hai?", KEYWORDS), "bhav")
        self.assertEqual(comments.keyword_match("kitna hai ji", KEYWORDS), "kitna")
        self.assertEqual(comments.keyword_match("भाव?", ["भाव"]), "भाव")
        self.assertEqual(comments.keyword_match("इसका भाव क्या है", ["भाव"]), "भाव")
        self.assertIsNone(comments.keyword_match("भावना", ["भाव"]))
        self.assertIsNone(comments.keyword_match("कितनी", ["कितना"]))

    def test_keyword_found_later_in_the_text(self):
        self.assertEqual(comments.keyword_match("priceless... price?", ["price"]), "price")

    def test_empty(self):
        self.assertIsNone(comments.keyword_match("", KEYWORDS))
        self.assertIsNone(comments.keyword_match("price", None))
        self.assertIsNone(comments.keyword_match("price", ["", "  "]))


# ---------------------------------------------------------------- comment handler

class CommentHandlerTests(_Base):
    def test_happy_path_sends_the_button_template(self):
        result, meta = self.handle(comment("Price?"))
        self.assertEqual(result, "dm_sent")

        [session] = self.sessions()
        self.assertEqual(session["status"], "dm_sent")
        self.assertTrue(sessions.valid_code(session["code"]))
        self.assertEqual((session["shop_id"], session["ig_comment_id"]), (SHOP, "c-1"))
        self.assertEqual((session["ig_commenter_id"], session["ig_username"]), (COMMENTER, "riya_k"))
        self.assertEqual(self.posts(), [live_post_row()])  # the live post is never changed
        self.assertEqual(session["post_id"], LIVE_POST)

        [(method, url, kwargs)] = meta.dm_calls()
        self.assertEqual((method, url), ("POST", f"https://graph.instagram.com/v25.0/{IG_USER}/messages"))
        self.assertEqual(kwargs["headers"], {"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(kwargs["json"], {
            "recipient": {"comment_id": "c-1"},
            "message": {"attachment": {"type": "template", "payload": {
                "template_type": "button",
                "text": "Hi 👋 Want to see how this piece looks on you? Tap below 👇",
                "buttons": [{"type": "web_url", "url": f"{BASE_URL}/t/{session['code']}", "title": "Try it on"}],
            }}},
        })
        [(method, url, kwargs)] = meta.reply_calls()
        self.assertEqual(url, "https://graph.instagram.com/v25.0/c-1/replies")
        self.assertEqual(kwargs["params"]["message"], "Check your DM 📩")
        self.assert_token_never_logged()
        self.assertNotIn("Price?", self.out.getvalue())  # comment text is not logged

    def test_button_rejected_falls_back_to_plain_text(self):
        meta = FakeMeta({"/messages": [FakeResponse(400, {"error": {"message": "Unsupported template"}})]})
        result, meta = self.handle(comment(), meta)
        self.assertEqual(result, "dm_sent")
        first, second = meta.dm_calls()
        self.assertIn("attachment", first[2]["json"]["message"])
        code = self.sessions()[0]["code"]
        self.assertEqual(second[2]["json"], {
            "recipient": {"comment_id": "c-1"},
            "message": {"text": f"Hi 👋 Want to see how this piece looks on you? Tap below 👇\n{BASE_URL}/t/{code}"},
        })
        self.assertEqual(self.sessions()[0]["status"], "dm_sent")

    def test_both_failing_marks_the_session_failed_without_token(self):
        meta = FakeMeta({"/messages": [
            FakeResponse(400, {"error": {"message": "Unsupported template"}}),
            FakeResponse(400, {"error": {"message": f"Invalid OAuth access token {TOKEN}"}}),
        ]})
        result, meta = self.handle(comment(), meta)
        self.assertEqual(result, "failed")
        [session] = self.sessions()
        self.assertEqual(session["status"], "failed")
        self.assertIn("Invalid OAuth access token", session["error"])
        self.assertNotIn(TOKEN, session["error"])
        self.assertLessEqual(len(session["error"]), comments.ERROR_MAX)
        self.assertEqual(meta.reply_calls(), [])  # no "Check your DM" when no DM went out
        self.assert_token_never_logged()

    def test_no_answer_from_meta_is_not_retried(self):
        import httpx

        meta = FakeMeta({"/messages": [httpx.ConnectTimeout("timed out")]})
        result, meta = self.handle(comment(), meta)
        self.assertEqual(result, "failed")
        self.assertEqual(len(meta.dm_calls()), 1)  # it may have been delivered: never a second DM

    def test_public_reply_failure_leaves_the_session_alone(self):
        meta = FakeMeta({"/replies": [FakeResponse(400, {"error": {"message": "nope"}})]})
        result, _ = self.handle(comment(), meta)
        self.assertEqual(result, "dm_sent")
        self.assertEqual(self.sessions()[0]["status"], "dm_sent")
        self.assertIn("public reply failed", self.out.getvalue())

    def test_public_reply_can_be_switched_off(self):
        with mock.patch.object(get_settings(), "IG_PUBLIC_COMMENT_REPLY", "false"):
            _, meta = self.handle(comment())
        self.assertEqual(len(meta.dm_calls()), 1)
        self.assertEqual(meta.reply_calls(), [])

    def test_shop_own_comment_ignored(self):
        result, meta = self.handle(comment("price", sender_id=IG_USER, username="demo_jewels"))
        self.assertEqual(result, "ignored:own_comment")
        result, _ = self.handle(comment("price", sender_id="other-id", username="Demo_Jewels", comment_id="c-2"))
        self.assertEqual(result, "ignored:own_comment")
        self.assertEqual((meta.calls, self.sessions()), ([], []))

    def test_no_keyword_ignored(self):
        result, meta = self.handle(comment("so priceless 😍"))
        self.assertEqual(result, "ignored:no_keyword")
        self.assertEqual((meta.calls, self.sessions(), self.posts()), ([], [], [live_post_row()]))

    def test_duplicate_comment_ignored(self):
        first, _ = self.handle(comment())
        second, meta = self.handle(comment())
        self.assertEqual((first, second), ("dm_sent", "ignored:duplicate"))
        self.assertEqual(meta.calls, [])
        self.assertEqual(len(self.sessions()), 1)

    def test_daily_limit_reached_sends_no_dm(self):
        self.shop()["ig_daily_tryon_limit"] = 2
        today_ist = (NOW - timedelta(hours=5)).isoformat()  # still today in India
        yesterday_ist = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc).isoformat()  # 23:30 IST on the 9th
        self.db.tables["ig_tryon_sessions"] = [
            {"id": "s1", "code": "AAAAAAAA", "shop_id": SHOP, "ig_comment_id": "old-1", "status": "sent", "created_at": today_ist},
            {"id": "s2", "code": "BBBBBBBB", "shop_id": SHOP, "ig_comment_id": "old-2", "status": "sent", "created_at": today_ist},
            {"id": "s3", "code": "CCCCCCCC", "shop_id": SHOP, "ig_comment_id": "old-3", "status": "sent", "created_at": yesterday_ist},
            {"id": "s4", "code": "DDDDDDDD", "shop_id": OTHER_SHOP, "ig_comment_id": "old-4", "status": "sent", "created_at": today_ist},
        ]
        result, meta = self.handle(comment())
        self.assertEqual(result, "limit_reached")
        self.assertEqual(meta.calls, [])
        new = [s for s in self.sessions() if s.get("ig_comment_id") == "c-1"]
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0]["status"], "limit_reached")
        self.assertTrue(sessions.valid_code(new[0]["code"]))
        self.assertIsNone(new[0]["post_id"])
        self.assertEqual(self.posts(), [live_post_row()])

    def test_under_the_limit_counts_only_today_in_india(self):
        self.shop()["ig_daily_tryon_limit"] = 1
        self.db.tables["ig_tryon_sessions"] = [{
            "id": "s3", "code": "CCCCCCCC", "shop_id": SHOP, "ig_comment_id": "old-3", "status": "sent",
            "created_at": datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc).isoformat(),  # yesterday, IST
        }]
        result, _ = self.handle(comment())
        self.assertEqual(result, "dm_sent")

    def test_disconnected_account_ignored(self):
        self.db.tables["instagram_accounts"][0]["disconnected_at"] = "2026-12-01T00:00:00+00:00"
        result, meta = self.handle(comment())
        self.assertEqual(result, "ignored:no_connected_account")
        self.assertEqual((meta.calls, self.sessions()), ([], []))

    def test_unknown_account_ignored(self):
        result, meta = self.handle(comment(), entry_id="17840000000009999")
        self.assertEqual(result, "ignored:no_connected_account")
        self.assertEqual(meta.calls, [])

    def test_shop_not_enabled_or_suspended_ignored(self):
        self.shop()["ig_enabled"] = False
        self.assertEqual(self.handle(comment())[0], "ignored:shop_not_enabled")
        self.shop()["ig_enabled"] = True
        self.shop()["is_suspended"] = True
        self.assertEqual(self.handle(comment())[0], "ignored:shop_suspended")
        self.assertEqual(self.sessions(), [])

    def test_missing_settings_skip_sending_with_a_warning(self):
        with mock.patch.object(get_settings(), "TRYON_PUBLIC_BASE_URL", ""):
            result, meta = self.handle(comment())
        self.assertEqual(result, "skipped:not_configured")
        self.assertIn("TRYON_PUBLIC_BASE_URL not set", self.out.getvalue())
        self.assertEqual((meta.calls, self.sessions()), ([], []))
        with mock.patch.object(get_settings(), "INSTAGRAM_VERIFY_TOKEN", ""):
            self.assertEqual(self.handle(comment())[0], "skipped:not_configured")

    def test_existing_post_is_not_overwritten(self):
        existing = {"id": "post-1", "shop_id": SHOP, "ig_media_id": "m-1", "media_type": "FEED",
                    "status": "ready", "piece_type": "necklace", "source_frame_path": f"{SHOP}/post-1/frame.jpg"}
        self.db.tables["instagram_posts"] = [dict(existing)]
        self.handle(comment())
        self.assertEqual(self.posts(), [existing])
        self.assertEqual(self.sessions()[0]["post_id"], "post-1")

    def test_code_clash_gets_a_new_code(self):
        self.db.tables["ig_tryon_sessions"] = [{"id": "s1", "code": "AAAAAAAA", "shop_id": OTHER_SHOP, "ig_comment_id": "x"}]
        with mock.patch.object(sessions, "new_code", side_effect=["AAAAAAAA", "BBBBBBBB"]):
            result, _ = self.handle(comment())
        self.assertEqual(result, "dm_sent")
        self.assertEqual(self.sessions()[-1]["code"], "BBBBBBBB")


class WebhookBodyTests(_Base):
    def run_body(self, body, meta):
        with contextlib.redirect_stdout(self.out):
            return comments.handle_webhook_body(body, client=self.db, http=meta)

    def test_each_comment_handled_on_its_own(self):
        real_account = comments._account
        calls = {"n": 0}

        def flaky(client, ig_user_id):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("database hiccup")
            return real_account(client, ig_user_id)

        meta = FakeMeta()
        with mock.patch.object(comments, "_account", flaky):
            results = self.run_body(webhook_body(comment(comment_id="c-1"), comment(comment_id="c-2")), meta)
        self.assertEqual(results, ["error", "dm_sent"])
        self.assertEqual([s["ig_comment_id"] for s in self.sessions()], ["c-2"])

    def test_same_event_delivered_twice_sends_one_dm(self):
        meta = FakeMeta()
        self.run_body(webhook_body(comment()), meta)
        self.run_body(webhook_body(comment()), meta)
        self.assertEqual(len(meta.dm_calls()), 1)

    def test_other_events_are_logged_and_ignored(self):
        body = {"object": "instagram", "entry": [{
            "id": IG_USER,
            "messaging": [
                {"sender": {"id": COMMENTER}, "recipient": {"id": IG_USER}, "message": {"mid": "1", "text": "price"}},
                {"sender": {"id": IG_USER}, "recipient": {"id": COMMENTER}, "message": {"mid": "2", "is_echo": True}},
            ],
            "changes": [{"field": "mentions", "value": {}}],
        }]}
        meta = FakeMeta()
        self.assertEqual(self.run_body(body, meta), [])
        log = self.out.getvalue()
        for kind in ("type=messages", "type=message_echo", "type=mentions"):
            self.assertIn(kind, log)
        self.assertEqual((meta.calls, self.sessions()), ([], []))

    def test_garbage_body_never_raises(self):
        for body in (None, [], "x", {"object": "page"}, {"object": "instagram", "entry": [None, {"changes": [None]}]}):
            self.assertEqual(self.run_body(body, FakeMeta()), [])


# ---------------------------------------------------------------- get_session_by_code

class SessionByCodeTests(_Base):
    def test_returns_session_shop_and_post_without_tokens(self):
        self.handle(comment())
        code = self.sessions()[0]["code"]
        found = sessions.get_session_by_code(code, client=self.db)
        self.assertEqual(found["session"]["code"], code)
        self.assertEqual(found["shop"]["id"], SHOP)
        self.assertEqual(found["post"]["ig_media_id"], "m-1")
        self.assertNotIn(TOKEN, json.dumps(found, default=str))
        # Only the listed public columns are asked for: never the token, never instagram_accounts.
        reads = [entry for entry in self.db.log if entry[1] == "select"]
        self.assertNotIn("instagram_accounts", [t for t, _, _ in reads[-3:]])
        self.assertNotIn("access_token", sessions.SESSION_COLUMNS + sessions.SHOP_PUBLIC_COLUMNS + sessions.POST_PUBLIC_COLUMNS)

    def test_unknown_or_malformed_code(self):
        self.assertIsNone(sessions.get_session_by_code("ZZZZZZZZ", client=self.db))
        for bad in (None, "", "short", "has-dash1", "' or 1=1", "AAAAAAAAA"):
            self.assertIsNone(sessions.get_session_by_code(bad, client=self.db))


if __name__ == "__main__":
    unittest.main()
