"""Instagram connect: signed state, the OAuth callback (happy path, already linked to another
shop, reused / expired state, not configured), the admin endpoints, and the token renewal.
Mocked: Supabase (in memory) and Meta's HTTP API. No network, no real database."""
from tests import fakes  # noqa: F401  (fake settings first)

import contextlib
import io
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from config import get_settings
from instagram_tryon import connect_api, token_renewal
from instagram_tryon import instagram_oauth as ig

SHOP = "11111111-1111-4111-8111-111111111111"
OTHER_SHOP = "22222222-2222-4222-8222-222222222222"
IG_USER = "17841400000000001"
APP_SECRET = "fake-instagram-app-secret-0123456789"
SHORT_TOKEN = "IGAAshortlivedFAKEtoken0123456789abcdef"
LONG_TOKEN = "IGAAlonglivedFAKEtoken0123456789abcdefgh"
NEW_TOKEN = "IGAArefreshedFAKEtoken0123456789abcdefgh"
OLD_TOKEN = "IGAAoldFAKEtoken0123456789abcdefghijklmn"
ADMIN_SECRET = "fake-admin-secret-0123456789"


def configured(**overrides):
    values = {
        "INSTAGRAM_APP_ID": "1234567890",
        "INSTAGRAM_APP_SECRET": APP_SECRET,
        "INSTAGRAM_REDIRECT_URI": "https://backend.example.test/instagram/connect/callback",
        "INSTAGRAM_GRAPH_VERSION": "v25.0",
        "ADMIN_PANEL_URL": "https://admin.example.test/",
    }
    values.update(overrides)
    settings = get_settings()
    return [mock.patch.object(settings, key, value) for key, value in values.items()]


class FakeResponse:
    def __init__(self, status_code: int, body) -> None:
        self.status_code, self._body = status_code, body

    def json(self):
        return self._body


class FakeMeta:
    """Answers the five Meta calls by URL; records every call."""

    def __init__(self, *, wrapped_short=True, wrapped_me=False, fail=None) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.wrapped_short, self.wrapped_me = wrapped_short, wrapped_me
        self.fail = fail or {}

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        for key, response in self.fail.items():
            if key in url:
                return response
        if url == ig.SHORT_TOKEN_URL:
            info = {"access_token": SHORT_TOKEN, "user_id": "app-scoped-1", "permissions": ig.SCOPES}
            return FakeResponse(200, {"data": [info]} if self.wrapped_short else info)
        if url == f"{ig.GRAPH_HOST}/access_token":
            return FakeResponse(200, {"access_token": LONG_TOKEN, "token_type": "bearer", "expires_in": 5183944})
        if url == f"{ig.GRAPH_HOST}/refresh_access_token":
            return FakeResponse(200, {"access_token": NEW_TOKEN, "token_type": "bearer", "expires_in": 5183944})
        if url.endswith("/v25.0/me"):
            info = {"user_id": IG_USER, "username": "demo_jewels", "id": "app-scoped-1"}
            return FakeResponse(200, {"data": [info]} if self.wrapped_me else info)
        if url.endswith("/v25.0/me/subscribed_apps"):
            return FakeResponse(200, {"success": True})
        return FakeResponse(404, {"error": {"message": "unknown url"}})

    def urls(self) -> list[str]:
        return [url for _, url, _ in self.calls]


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        for patch in configured():
            patch.start()
            self.addCleanup(patch.stop)
        ig.reset_used_states()
        self.db = fakes.FakeSupabase()
        self.db.unique["instagram_accounts"] = ("shop_id", "ig_user_id")
        self.db.tables["shops"] = [{"id": SHOP, "name": "Demo"}, {"id": OTHER_SHOP, "name": "Other"}]
        self.out = io.StringIO()

    def accounts(self) -> list[dict]:
        return self.db.tables.get("instagram_accounts", [])

    def callback(self, meta: FakeMeta, *, state=None, code="AQBfakecode#_", now=None, error=None):
        state = ig.make_state(SHOP) if state is None else state
        with contextlib.redirect_stdout(self.out):
            return connect_api.handle_callback(code=code, state=state, error=error, client=self.db, http=meta, now=now)

    def assert_no_secrets_logged(self) -> None:
        text = self.out.getvalue()
        for secret in (SHORT_TOKEN, LONG_TOKEN, NEW_TOKEN, OLD_TOKEN, APP_SECRET, "AQBfakecode"):
            self.assertNotIn(secret, text)


# ---------------------------------------------------------------- state

class StateTests(_Base):
    def test_valid_state_round_trips(self):
        shop_id, nonce = ig.verify_state(ig.make_state(SHOP))
        self.assertEqual(shop_id, SHOP)
        self.assertTrue(nonce)

    def test_two_states_differ(self):
        self.assertNotEqual(ig.make_state(SHOP), ig.make_state(SHOP))

    def test_tampered_signature_rejected(self):
        payload, signature = ig.make_state(SHOP).split(".")
        flipped = ("A" if signature[0] != "A" else "B") + signature[1:]
        with self.assertRaises(ig.StateError) as ctx:
            ig.verify_state(f"{payload}.{flipped}")
        self.assertEqual(ctx.exception.reason, "invalid")

    def test_tampered_shop_id_rejected(self):
        payload, signature = ig.make_state(SHOP).split(".")
        _, expires, nonce = ig._unb64(payload).decode().split("|")
        forged = ig._b64(f"{OTHER_SHOP}|{expires}|{nonce}".encode())
        with self.assertRaises(ig.StateError) as ctx:
            ig.verify_state(f"{forged}.{signature}")
        self.assertEqual(ctx.exception.reason, "invalid")

    def test_state_signed_with_another_secret_rejected(self):
        with mock.patch.object(get_settings(), "INSTAGRAM_APP_SECRET", "a-different-secret-987654321"):
            other = ig.make_state(SHOP)
        with self.assertRaises(ig.StateError):
            ig.verify_state(other)

    def test_garbage_rejected(self):
        for value in (None, "", "abc", "a.b.c", "x.y"):
            with self.assertRaises(ig.StateError):
                ig.verify_state(value)

    def test_expired_state_rejected(self):
        state = ig.make_state(SHOP, now=time.time() - ig.STATE_TTL_SECONDS - 5)
        with self.assertRaises(ig.StateError) as ctx:
            ig.verify_state(state)
        self.assertEqual(ctx.exception.reason, "expired")
        self.assertEqual(ctx.exception.shop_id, SHOP)  # genuine signature: safe to send back there

    def test_still_valid_just_before_expiry(self):
        state = ig.make_state(SHOP, now=time.time() - ig.STATE_TTL_SECONDS + 30)
        self.assertEqual(ig.verify_state(state)[0], SHOP)

    def test_state_accepted_once(self):
        _, nonce = ig.verify_state(ig.make_state(SHOP))
        ig.consume_nonce(nonce)
        with self.assertRaises(ig.StateError) as ctx:
            ig.consume_nonce(nonce)
        self.assertEqual(ctx.exception.reason, "used")

    def test_authorize_url(self):
        url = urlparse(ig.authorize_url(SHOP))
        query = parse_qs(url.query)
        self.assertEqual(f"{url.scheme}://{url.netloc}{url.path}", "https://www.instagram.com/oauth/authorize")
        self.assertEqual(query["client_id"], ["1234567890"])
        self.assertEqual(query["redirect_uri"], ["https://backend.example.test/instagram/connect/callback"])
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(
            query["scope"],
            ["instagram_business_basic,instagram_business_manage_comments,instagram_business_manage_messages"],
        )
        self.assertEqual(ig.verify_state(query["state"][0])[0], SHOP)
        self.assertNotIn(APP_SECRET, ig.authorize_url(SHOP))

    def test_scrub_removes_tokens_and_secret(self):
        text = ig.scrub(f"bad token {LONG_TOKEN} secret={APP_SECRET} access_token=abc123xyz", LONG_TOKEN)
        self.assertNotIn(LONG_TOKEN, text)
        self.assertNotIn(APP_SECRET, text)
        self.assertNotIn("abc123xyz", text)


# ---------------------------------------------------------------- callback

class CallbackTests(_Base):
    def test_happy_path(self):
        meta = FakeMeta()
        now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        response = self.callback(meta, now=now)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.headers["location"],
            f"https://admin.example.test/shops/{SHOP}/settings?instagram=connected",
        )
        [row] = self.accounts()
        self.assertEqual(row["shop_id"], SHOP)
        self.assertEqual(row["ig_user_id"], IG_USER)
        self.assertEqual(row["ig_username"], "demo_jewels")
        self.assertEqual(row["access_token"], LONG_TOKEN)  # the long-lived one, not the 1-hour one
        self.assertEqual(row["token_expires_at"], (now + timedelta(seconds=5183944)).isoformat())
        self.assertEqual(row["connected_at"], now.isoformat())
        self.assertIsNone(row["disconnected_at"])

        # The code exchange: the "#_" suffix stripped, every documented form field sent.
        method, url, kwargs = meta.calls[0]
        self.assertEqual((method, url), ("POST", ig.SHORT_TOKEN_URL))
        self.assertEqual(kwargs["data"]["code"], "AQBfakecode")
        self.assertEqual(kwargs["data"]["grant_type"], "authorization_code")
        self.assertEqual(kwargs["data"]["client_id"], "1234567890")
        self.assertEqual(kwargs["data"]["client_secret"], APP_SECRET)
        # Long-lived exchange, then /me, then the webhook subscription with the long-lived token.
        self.assertEqual(meta.calls[1][2]["params"]["grant_type"], "ig_exchange_token")
        self.assertEqual(meta.calls[1][2]["params"]["access_token"], SHORT_TOKEN)
        self.assertTrue(meta.calls[2][1].endswith("/v25.0/me"))
        method, url, kwargs = meta.calls[3]
        self.assertEqual((method, url), ("POST", "https://graph.instagram.com/v25.0/me/subscribed_apps"))
        self.assertEqual(kwargs["params"], {"subscribed_fields": "comments,messages", "access_token": LONG_TOKEN})
        self.assert_no_secrets_logged()

    def test_flat_short_token_and_wrapped_me_answers(self):
        response = self.callback(FakeMeta(wrapped_short=False, wrapped_me=True))
        self.assertIn("instagram=connected", response.headers["location"])
        self.assertEqual(self.accounts()[0]["ig_user_id"], IG_USER)

    def test_reconnect_updates_the_shops_own_row(self):
        self.db.tables["instagram_accounts"] = [{
            "id": "row-1", "shop_id": SHOP, "ig_user_id": "old-account", "ig_username": "old",
            "access_token": OLD_TOKEN, "token_expires_at": "2026-12-01T00:00:00+00:00",
            "connected_at": "2026-10-01T00:00:00+00:00", "disconnected_at": "2026-11-01T00:00:00+00:00",
        }]
        response = self.callback(FakeMeta())
        self.assertIn("instagram=connected", response.headers["location"])
        [row] = self.accounts()
        self.assertEqual(row["id"], "row-1")
        self.assertEqual((row["ig_user_id"], row["access_token"]), (IG_USER, LONG_TOKEN))
        self.assertIsNone(row["disconnected_at"])

    def test_already_linked_to_another_shop_is_refused(self):
        other = {
            "id": "row-other", "shop_id": OTHER_SHOP, "ig_user_id": IG_USER, "ig_username": "demo_jewels",
            "access_token": OLD_TOKEN, "token_expires_at": "2027-01-01T00:00:00+00:00",
            "connected_at": "2026-11-01T00:00:00+00:00", "disconnected_at": None,
        }
        self.db.tables["instagram_accounts"] = [dict(other)]
        meta = FakeMeta()
        response = self.callback(meta)

        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlparse(response.headers["location"]).query)
        self.assertEqual(query, {"instagram": ["error"], "reason": ["linked_to_other_shop"]})
        self.assertEqual(self.accounts(), [other])  # the other shop's row is untouched
        self.assertFalse(any("subscribed_apps" in url for url in meta.urls()))
        self.assert_no_secrets_logged()

    def test_reused_state_is_refused(self):
        state = ig.make_state(SHOP)
        self.callback(FakeMeta(), state=state)
        meta = FakeMeta()
        response = self.callback(meta, state=state)
        self.assertIn("reason=state_used", response.headers["location"])
        self.assertEqual(meta.calls, [])

    def test_expired_state_goes_back_to_that_shop_with_an_error(self):
        state = ig.make_state(SHOP, now=time.time() - ig.STATE_TTL_SECONDS - 5)
        meta = FakeMeta()
        response = self.callback(meta, state=state)
        self.assertEqual(
            response.headers["location"],
            f"https://admin.example.test/shops/{SHOP}/settings?instagram=error&reason=expired_state",
        )
        self.assertEqual(meta.calls, [])

    def test_forged_state_goes_to_the_panel_home(self):
        response = self.callback(FakeMeta(), state="forged.state")
        self.assertEqual(response.headers["location"], "https://admin.example.test/?instagram=error&reason=invalid_state")
        self.assertEqual(self.accounts(), [])

    def test_owner_cancelled(self):
        meta = FakeMeta()
        response = self.callback(meta, code=None, error="access_denied")
        self.assertIn("reason=denied", response.headers["location"])
        self.assertEqual(meta.calls, [])

    def test_meta_error_gives_a_short_reason_and_no_secrets(self):
        meta = FakeMeta(fail={"api.instagram.com": FakeResponse(400, {
            "error_type": "OAuthException", "code": 400,
            "error_message": f"Matching code was not found ({SHORT_TOKEN})",
        })})
        response = self.callback(meta)
        self.assertIn("reason=token_exchange_failed", response.headers["location"])
        self.assertEqual(self.accounts(), [])
        self.assertIn("Matching code was not found", self.out.getvalue())
        self.assert_no_secrets_logged()

    def test_subscribe_failure_keeps_the_connection_and_says_so(self):
        meta = FakeMeta(fail={"subscribed_apps": FakeResponse(400, {"error": {"message": "nope"}})})
        response = self.callback(meta)
        self.assertIn("reason=webhook_subscribe_failed", response.headers["location"])
        self.assertEqual(self.accounts()[0]["access_token"], LONG_TOKEN)

    def test_not_configured(self):
        with mock.patch.object(get_settings(), "INSTAGRAM_REDIRECT_URI", ""):
            response = self.callback(FakeMeta(), state="anything")
        self.assertIn("reason=not_configured", response.headers["location"])

    def test_plain_page_when_admin_panel_url_is_empty(self):
        with mock.patch.object(get_settings(), "ADMIN_PANEL_URL", ""):
            ok = self.callback(FakeMeta())
            bad = self.callback(FakeMeta(), state="forged.state")
        self.assertEqual(ok.status_code, 200)
        self.assertIn(b"Instagram connected", ok.body)
        self.assertEqual(bad.status_code, 400)
        self.assertIn(b"not connected", bad.body)
        self.assertNotIn(LONG_TOKEN.encode(), ok.body)


# ---------------------------------------------------------------- admin endpoints

class AdminEndpointTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        from main import app

        patch = mock.patch.object(connect_api, "get_supabase_admin_client", lambda: self.db)
        patch.start()
        self.addCleanup(patch.stop)
        self.client = TestClient(app, raise_server_exceptions=False)
        self.headers = {"x-admin-secret": ADMIN_SECRET}
        self.base = f"/admin/shops/{SHOP}/instagram"

    def test_admin_secret_required(self):
        for method, path in (("get", self.base), ("post", f"{self.base}/connect-url"), ("post", f"{self.base}/disconnect")):
            self.assertEqual(getattr(self.client, method)(path).status_code, 401)
            self.assertEqual(getattr(self.client, method)(path, headers={"x-admin-secret": "wrong"}).status_code, 401)

    def test_connect_url(self):
        response = self.client.post(f"{self.base}/connect-url", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        url = response.json()["authorize_url"]
        self.assertTrue(url.startswith("https://www.instagram.com/oauth/authorize?"))
        state = parse_qs(urlparse(url).query)["state"][0]
        self.assertEqual(ig.verify_state(state)[0], SHOP)

    def test_connect_url_unknown_shop(self):
        response = self.client.post("/admin/shops/33333333-3333-4333-8333-333333333333/instagram/connect-url", headers=self.headers)
        self.assertEqual(response.status_code, 404)

    def test_connect_url_not_configured_is_a_clear_message(self):
        with mock.patch.object(get_settings(), "INSTAGRAM_APP_ID", ""), \
                mock.patch.object(get_settings(), "INSTAGRAM_APP_SECRET", ""):
            response = self.client.post(f"{self.base}/connect-url", headers=self.headers)
        self.assertEqual(response.status_code, 503)
        detail = response.json()["detail"]
        self.assertIn("not set up", detail)
        self.assertIn("INSTAGRAM_APP_ID", detail)

    def test_status_and_disconnect_never_return_the_token(self):
        self.assertEqual(self.client.get(self.base, headers=self.headers).json()["connected"], False)
        self.db.tables["instagram_accounts"] = [{
            "id": "row-1", "shop_id": SHOP, "ig_user_id": IG_USER, "ig_username": "demo_jewels",
            "access_token": LONG_TOKEN, "token_expires_at": "2027-02-01T00:00:00+00:00",
            "connected_at": "2026-12-01T00:00:00+00:00", "disconnected_at": None,
        }]
        status = self.client.get(self.base, headers=self.headers)
        self.assertEqual(status.status_code, 200)
        body = status.json()
        self.assertEqual((body["connected"], body["ig_username"]), (True, "demo_jewels"))
        self.assertEqual(body["token_expires_at"], "2027-02-01T00:00:00+00:00")
        self.assertNotIn("access_token", body)
        self.assertNotIn(LONG_TOKEN, status.text)

        with contextlib.redirect_stdout(io.StringIO()):
            gone = self.client.post(f"{self.base}/disconnect", headers=self.headers)
        self.assertEqual(gone.status_code, 200)
        self.assertFalse(gone.json()["connected"])
        self.assertNotIn(LONG_TOKEN, gone.text)
        [row] = self.accounts()
        self.assertIsNotNone(row["disconnected_at"])
        self.assertEqual(row["access_token"], LONG_TOKEN)  # nothing else cleared

    def test_access_log_hides_the_callback_query(self):
        import logging

        record = logging.LogRecord(
            "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
            ("1.2.3.4:5", "GET", "/instagram/connect/callback?code=AQBfakecode&state=abc", "1.1", 302), None,
        )
        connect_api._HideCallbackQuery().filter(record)
        self.assertNotIn("AQBfakecode", record.getMessage())
        self.assertIn("/instagram/connect/callback?[hidden]", record.getMessage())
        self.assertTrue(any(isinstance(f, connect_api._HideCallbackQuery)
                            for f in logging.getLogger("uvicorn.access").filters))

    def test_callback_route_is_public_and_mounted(self):
        response = self.client.get("/instagram/connect/callback?state=forged.state&code=x", follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertIn("reason=invalid_state", response.headers["location"])


# ---------------------------------------------------------------- token renewal

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def account(shop_id, *, expires_in_days, age_hours=24 * 50, disconnected=False, token=OLD_TOKEN, row_id=None):
    issued = NOW - timedelta(hours=age_hours)
    return {
        "id": row_id or f"row-{shop_id[:4]}",
        "shop_id": shop_id,
        "ig_user_id": f"ig-{shop_id[:4]}",
        "access_token": token,
        "token_expires_at": (NOW + timedelta(days=expires_in_days)).isoformat(),
        "connected_at": issued.isoformat(),
        "updated_at": issued.isoformat(),
        "disconnected_at": (NOW - timedelta(days=1)).isoformat() if disconnected else None,
    }


class RenewalSelectionTests(unittest.TestCase):
    def test_due(self):
        self.assertTrue(token_renewal.is_due(account(SHOP, expires_in_days=9), NOW))
        self.assertTrue(token_renewal.is_due(account(SHOP, expires_in_days=0.5), NOW))

    def test_not_due_when_far_from_expiry(self):
        self.assertFalse(token_renewal.is_due(account(SHOP, expires_in_days=11), NOW))

    def test_not_due_when_token_younger_than_24_hours(self):
        self.assertFalse(token_renewal.is_due(account(SHOP, expires_in_days=5, age_hours=23), NOW))
        self.assertTrue(token_renewal.is_due(account(SHOP, expires_in_days=5, age_hours=24), NOW))

    def test_last_refresh_counts_as_token_age(self):
        row = account(SHOP, expires_in_days=5)
        row["updated_at"] = (NOW - timedelta(hours=2)).isoformat()
        self.assertFalse(token_renewal.is_due(row, NOW))

    def test_not_due_when_disconnected_expired_or_unknown(self):
        self.assertFalse(token_renewal.is_due(account(SHOP, expires_in_days=5, disconnected=True), NOW))
        self.assertFalse(token_renewal.is_due(account(SHOP, expires_in_days=-1), NOW))
        row = account(SHOP, expires_in_days=5)
        row["token_expires_at"] = None
        self.assertFalse(token_renewal.is_due(row, NOW))

    def test_select_due(self):
        rows = [
            account(SHOP, expires_in_days=3, row_id="due"),
            account(OTHER_SHOP, expires_in_days=30, row_id="later"),
            account(OTHER_SHOP, expires_in_days=3, age_hours=1, row_id="young"),
        ]
        self.assertEqual([row["id"] for row in token_renewal.select_due(rows, NOW)], ["due"])


class RenewalRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = fakes.FakeSupabase()
        self.out = io.StringIO()

    def run_renewal(self, meta):
        with contextlib.redirect_stdout(self.out):
            return token_renewal.renew_due_tokens(self.db, http=meta, now=NOW)

    def test_renews_only_due_rows(self):
        later = account(OTHER_SHOP, expires_in_days=30, token="IGAAotherFAKEtoken0123456789abcdefghijk")
        self.db.tables["instagram_accounts"] = [account(SHOP, expires_in_days=3), dict(later)]
        meta = FakeMeta()
        self.assertEqual(self.run_renewal(meta), 1)

        due_row, later_row = self.db.tables["instagram_accounts"]
        self.assertEqual(due_row["access_token"], NEW_TOKEN)
        self.assertEqual(due_row["token_expires_at"], (NOW + timedelta(seconds=5183944)).isoformat())
        self.assertEqual(later_row, later)
        _, url, kwargs = meta.calls[0]
        self.assertEqual(url, "https://graph.instagram.com/refresh_access_token")
        self.assertEqual(kwargs["params"], {"grant_type": "ig_refresh_token", "access_token": OLD_TOKEN})
        self.assertEqual(len(meta.calls), 1)
        self.assertNotIn(NEW_TOKEN, self.out.getvalue())
        self.assertNotIn(OLD_TOKEN, self.out.getvalue())

    def test_failure_is_logged_without_token_and_row_kept(self):
        row = account(SHOP, expires_in_days=3)
        self.db.tables["instagram_accounts"] = [dict(row)]
        meta = FakeMeta(fail={"refresh_access_token": FakeResponse(400, {
            "error": {"message": f"Error validating access token {OLD_TOKEN}", "type": "OAuthException"},
        })})
        self.assertEqual(self.run_renewal(meta), 0)
        self.assertEqual(self.db.tables["instagram_accounts"], [row])
        log = self.out.getvalue()
        self.assertIn("renewal failed, retry next run", log)
        self.assertNotIn(OLD_TOKEN, log)

    def test_read_failure_never_raises(self):
        self.db.fail[("instagram_accounts", "select")] = "down"
        self.assertEqual(self.run_renewal(FakeMeta()), 0)

    def test_reconnect_meanwhile_is_not_overwritten(self):
        self.db.tables["instagram_accounts"] = [account(SHOP, expires_in_days=3)]
        meta = FakeMeta()
        original = meta.request

        def reconnect_then_answer(method, url, **kwargs):
            self.db.tables["instagram_accounts"][0]["access_token"] = LONG_TOKEN  # owner reconnected
            return original(method, url, **kwargs)

        meta.request = reconnect_then_answer
        self.assertEqual(self.run_renewal(meta), 0)
        self.assertEqual(self.db.tables["instagram_accounts"][0]["access_token"], LONG_TOKEN)

    def test_starts_at_most_once_every_6_hours(self):
        started = []
        with mock.patch.object(token_renewal.threading, "Thread",
                               lambda target, **_: SimpleNamespace(start=lambda: (started.append(1), target()))), \
                mock.patch.object(token_renewal, "renew_due_tokens", return_value=0):
            state: dict = {}
            self.assertTrue(token_renewal.maybe_start(state, lambda: self.db, 1000.0))
            self.assertFalse(token_renewal.maybe_start(state, lambda: self.db, 1000.0 + 5 * 3600))
            self.assertTrue(token_renewal.maybe_start(state, lambda: self.db, 1000.0 + 6 * 3600))
        self.assertEqual(len(started), 2)


if __name__ == "__main__":
    unittest.main()
