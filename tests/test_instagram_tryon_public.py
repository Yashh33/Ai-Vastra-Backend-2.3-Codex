"""Instagram try-on, public page endpoints (/ig-tryon/*): session lookup, city, submit (checks,
charge, lead + voucher, background try-on, refunds, WhatsApp errors), status polling, the per-IP
limit, extra CORS origins and the selfie rules.
Fakes only: Supabase in memory, a fake Gemini client and a fake WhatsApp HTTP client.
No network, no real database, no real image generation, no real WhatsApp."""
from tests import fakes  # noqa: F401  (fake settings first)

import builtins
import contextlib
import io
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from fastapi.testclient import TestClient
from PIL import Image

import attempt_log
import supabase_client
from config import get_settings
import tryon_api
import whatsapp_transport
from instagram_tryon import prompts, public_api, tryon_job
from instagram_tryon import whatsapp as tryon_wa
from main import app, extra_cors_origins

# The try-on prompt, word for word as agreed with the owner (2026-12-11).
EXPECTED_TRYON_PROMPT = (
    "Image 1 is a selfie of a person. Image 2 is a shop's photo of jewellery.\n\n"
    "Look at image 2 and find all the jewellery in it (for example a necklace and earrings). "
    "Ignore the stand, bust, box, model or background.\n\n"
    "Show how this person would look if they really wore the jewellery from image 2. Make the person "
    "in image 1 wear all of that jewellery, exactly as it looks in image 2: same design, same stones "
    "and colours, same metal colour and finish (gold, silver, platinum, rose gold, oxidised or any "
    "other), at a realistic size for this person. If image 1 shows a hand, put rings on the ring "
    "finger and bangles on the wrist.\n\n"
    "If the person is already wearing jewellery in the same place, remove it first.\n\n"
    "Keep everything else from image 1 the same: face, hair, clothes, background and framing.\n\n"
    "The final image must look like a real, unedited phone photo of this person actually wearing the "
    "jewellery, not photoshopped and not pasted on. Match the light, shadows and sharpness of image 1."
)

SHOP = "11111111-1111-4111-8111-111111111111"
POST = "33333333-3333-4333-8333-333333333333"
SESSION = "66666666-6666-4666-8666-666666666666"
CODE = "AbCd1234"
PHONE_LOCAL = "9876543210"
PHONE = "91" + PHONE_LOCAL
COMMENTER_ID = "17841400000000001"
USERNAME = "priya_k"
IG_TOKEN = "IGQ-very-secret-token-123"
FRAME_PATH = f"{SHOP}/{POST}/frame.jpg"
MODEL_PATH = f"{SHOP}/{POST}/model.jpg"
CONSENT_TEXT = "I agree that my selfie is used once to make this try-on and is not stored."
IST = timezone(timedelta(hours=5, minutes=30))


def jpeg(width=64, height=48, color=(200, 120, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="JPEG")
    return buf.getvalue()


def noisy_png(size=800) -> bytes:
    """Over 1 MB (Starlette's default would spill this to a temporary file on disk)."""
    buf = io.BytesIO()
    Image.frombytes("RGB", (size, size), os.urandom(size * size * 3)).save(buf, format="PNG")
    return buf.getvalue()


def iso(dt: datetime) -> str:
    return dt.isoformat()


def now() -> datetime:
    return datetime.now(timezone.utc)


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body if body is not None else {"messages": [{"id": "wamid.tryon-1"}]}
        self.text = str(self._body)

    def json(self):
        return self._body


class FakeWhatsAppHttp:
    """Uploads (POST .../media) and sends (POST .../messages)."""

    def __init__(self):
        self.uploads: list[dict] = []
        self.sends: list[dict] = []
        self.send_response = FakeResponse()

    def post(self, url, headers=None, json=None, data=None, files=None, **_kwargs):
        if url.endswith("/media"):
            self.uploads.append({"data": data, "files": files})
            return FakeResponse(200, {"id": "media-1"})
        self.sends.append(json)
        return self.send_response


@contextlib.contextmanager
def captured():
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        yield out


class PublicApiTestCase(unittest.TestCase):
    def setUp(self):
        self.db = fakes.FakeSupabase()
        self.db.unique["tryon_leads"] = ("session_id", "voucher_code")
        self.db.tables.update(
            {
                "shops": [
                    {
                        "id": SHOP, "name": "Shree Jewels", "header_display_text": "Shree", "logo_path": f"{SHOP}/logo.png",
                        "ig_allowed_cities": ["Ahmedabad", "Gandhinagar"], "ig_voucher_text": "Flat 10% off making charges",
                        "ig_voucher_valid_days": 7, "store_address": "CG Road, Ahmedabad",
                        "store_maps_url": "https://maps.app.goo.gl/abc", "is_suspended": False,
                    }
                ],
                "instagram_accounts": [{"shop_id": SHOP, "ig_user_id": "1784", "access_token": IG_TOKEN}],
                "instagram_posts": [
                    {
                        "id": POST, "shop_id": SHOP, "ig_media_id": "m1", "piece_type": "earrings", "status": "ready",
                        "source_frame_path": FRAME_PATH, "model_image_path": MODEL_PATH,
                        "voucher_text": None, "voucher_valid_days": None,
                    }
                ],
                "ig_tryon_sessions": [
                    {
                        "id": SESSION, "code": CODE, "shop_id": SHOP, "post_id": POST, "ig_comment_id": "c1",
                        "ig_commenter_id": COMMENTER_ID, "ig_username": USERNAME, "city": None, "status": "dm_sent",
                        "error": None, "created_at": iso(now() - timedelta(hours=1)), "opened_at": None,
                        "completed_at": None,
                    }
                ],
                "tryon_leads": [],
            }
        )
        self.db.files[("instagram-posts", FRAME_PATH)] = jpeg(300, 300, (220, 190, 60))
        fakes.install_tryon_credits(self.db, balance=150)
        attempt_log.configure(client_factory=lambda: self.db, sync=True)
        public_api.reset_rate_limit()
        tryon_wa.reset_caches()

        self.result_image = jpeg(512, 512, (10, 200, 30))
        self.gemini = fakes.FakeGemini(fakes.image_response(data=self.result_image))
        self.http = FakeWhatsAppHttp()
        for patch in (
            mock.patch.object(supabase_client, "RETRY_DELAY_SECONDS", 0),
            mock.patch.object(public_api, "get_supabase_admin_client", lambda: self.db),
            mock.patch.object(tryon_job, "get_supabase_admin_client", lambda: self.db),
            mock.patch.object(tryon_wa, "get_supabase_admin_client", lambda: self.db),
            mock.patch.object(tryon_api, "_get_gemini_client", lambda: self.gemini),
            mock.patch.object(whatsapp_transport, "_client", self.http),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.client = TestClient(app, raise_server_exceptions=False)

    # helpers
    @property
    def session(self) -> dict:
        return self.db.tables["ig_tryon_sessions"][0]

    def set_session(self, **fields):
        self.session.update(fields)

    def post_row(self) -> dict:
        return self.db.tables["instagram_posts"][0]

    def ledger(self, reason: str) -> list[dict]:
        return [row for row in self.db.tables["credit_ledger"] if row["reason"] == reason]

    def submit(self, *, selfie=None, content_type="image/jpeg", phone=PHONE_LOCAL, consent="true",
               consent_text=CONSENT_TEXT, code=CODE):
        selfie = jpeg(640, 480) if selfie is None else selfie
        data = {"phone": phone, "consent": consent, "consent_text": consent_text}
        files = {"selfie": ("selfie.jpg", selfie, content_type)}
        return self.client.post(f"/ig-tryon/session/{code}/submit", data=data, files=files)

    def ready_session(self, **fields):
        self.set_session(**{"city": "Ahmedabad", "status": "opened", "opened_at": iso(now()), "error": None, **fields})


# ---------------------------------------------------------------- a) session lookup

class SessionLookupTests(PublicApiTestCase):
    def test_unknown_and_malformed_codes_are_404(self):
        for code in ("Zz999999", "short", "bad-code!"):
            response = self.client.get(f"/ig-tryon/session/{code}")
            self.assertEqual(response.status_code, 404, code)
            self.assertEqual(response.json()["error_code"], "not_found")

    def test_older_than_seven_days_is_410(self):
        self.set_session(created_at=iso(now() - timedelta(days=7, minutes=1)))
        response = self.client.get(f"/ig-tryon/session/{CODE}")
        self.assertEqual(response.status_code, 410)
        self.assertEqual(response.json()["detail"], "This link has expired")
        self.assertEqual(self.session["status"], "dm_sent")  # not opened
        for path in ("/status",):
            self.assertEqual(self.client.get(f"/ig-tryon/session/{CODE}{path}").status_code, 410)
        self.assertEqual(self.submit().status_code, 410)

    def test_first_open_marks_opened_once(self):
        response = self.client.get(f"/ig-tryon/session/{CODE}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.session["status"], "opened")
        first_opened = self.session["opened_at"]
        self.assertTrue(first_opened)
        self.assertEqual(response.json()["status"], "opened")

        self.client.get(f"/ig-tryon/session/{CODE}")
        self.assertEqual(self.session["opened_at"], first_opened)

    def test_open_does_not_change_a_later_status(self):
        self.set_session(status="outside_city", opened_at=None)
        self.client.get(f"/ig-tryon/session/{CODE}")
        self.assertEqual(self.session["status"], "outside_city")
        self.assertTrue(self.session["opened_at"])

    def test_ready_payload_and_signed_urls(self):
        body = self.client.get(f"/ig-tryon/session/{CODE}").json()
        self.assertEqual(body["shop_name"], "Shree Jewels")
        self.assertEqual(body["allowed_cities"], ["Ahmedabad", "Gandhinagar"])
        self.assertEqual(body["piece_type"], "earrings")
        self.assertEqual(body["post_status"], "ready")
        self.assertIn(MODEL_PATH, body["model_image_url"])
        self.assertTrue(body["model_image_url"].startswith("https://fake-project.supabase.test/"))
        self.assertIn(f"{SHOP}/logo.png", body["shop_logo_url"])
        self.assertEqual(body["store_address"], "CG Road, Ahmedabad")
        self.assertEqual(body["store_maps_url"], "https://maps.app.goo.gl/abc")
        self.assertFalse(body["tryon_sent"])
        self.assertIn(("instagram-posts", MODEL_PATH, 1800), self.db.signed)
        # The picked picture, signed the same way.
        self.assertIn(FRAME_PATH, body["piece_image_url"])
        self.assertTrue(body["piece_image_url"].startswith("https://fake-project.supabase.test/"))
        self.assertIn(("instagram-posts", FRAME_PATH, 1800), self.db.signed)

    def test_ready_post_without_a_model_image(self):
        # IG_MODEL_IMAGE_ENABLED off: the post is ready with only the picked picture.
        self.post_row()["model_image_path"] = None
        body = self.client.get(f"/ig-tryon/session/{CODE}").json()
        self.assertEqual((body["post_status"], body["piece_type"]), ("ready", "earrings"))
        self.assertIsNone(body["model_image_url"])
        self.assertIn(FRAME_PATH, body["piece_image_url"])
        self.assertFalse(any(path == MODEL_PATH for _bucket, path, _s in self.db.signed))
        self.assertEqual(self.client.get(f"/ig-tryon/session/{CODE}/status").json()["error"], None)

    def test_preparing_and_failed_posts(self):
        for status, expected in (("pending", "preparing"), ("preparing", "preparing"), ("failed", "failed")):
            self.post_row()["status"] = status
            body = self.client.get(f"/ig-tryon/session/{CODE}").json()
            self.assertEqual(body["post_status"], expected)
            self.assertIsNone(body["model_image_url"])
            self.assertIsNone(body["piece_image_url"])

    def test_never_returns_private_data(self):
        self.db.tables["tryon_leads"].append(
            {"id": "lead-x", "shop_id": SHOP, "session_id": SESSION, "phone_number": PHONE, "consented_at": iso(now())}
        )
        self.set_session(status="sent")
        text = self.client.get(f"/ig-tryon/session/{CODE}").text
        for secret in (IG_TOKEN, COMMENTER_ID, USERNAME, PHONE_LOCAL, "access_token", "ig_username", "phone"):
            self.assertNotIn(secret, text)
        self.assertTrue(self.client.get(f"/ig-tryon/session/{CODE}").json()["tryon_sent"])

    def test_internal_error_text_is_hidden(self):
        self.set_session(status="failed", error="private reply failed: code=10 token=abc")
        body = self.client.get(f"/ig-tryon/session/{CODE}/status").json()
        self.assertEqual(body, {"status": "failed", "error": "internal"})


# ---------------------------------------------------------------- b) city

class CityTests(PublicApiTestCase):
    def test_allowed_city_case_insensitive(self):
        response = self.client.post(f"/ig-tryon/session/{CODE}/city", json={"city": "  aHmEdAbAd "})
        self.assertEqual(response.json(), {"allowed": True})
        self.assertEqual(self.session["city"], "Ahmedabad")
        self.assertEqual(self.session["status"], "opened")

    def test_not_allowed_city(self):
        response = self.client.post(f"/ig-tryon/session/{CODE}/city", json={"city": "Surat"})
        self.assertEqual(
            response.json(),
            {"allowed": False, "store_address": "CG Road, Ahmedabad", "store_maps_url": "https://maps.app.goo.gl/abc"},
        )
        self.assertEqual(self.session["city"], "Surat")
        self.assertEqual(self.session["status"], "outside_city")

    def test_other_is_never_allowed(self):
        self.db.tables["shops"][0]["ig_allowed_cities"] = ["Ahmedabad", "Other"]
        response = self.client.post(f"/ig-tryon/session/{CODE}/city", json={"city": "other"})
        self.assertFalse(response.json()["allowed"])
        self.assertEqual(self.session["status"], "outside_city")

    def test_changing_to_an_allowed_city_reopens(self):
        self.set_session(status="outside_city", city="Surat")
        self.assertTrue(self.client.post(f"/ig-tryon/session/{CODE}/city", json={"city": "Gandhinagar"}).json()["allowed"])
        self.assertEqual(self.session["status"], "opened")

    def test_empty_city(self):
        response = self.client.post(f"/ig-tryon/session/{CODE}/city", json={"city": " "})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error_code"], "city_required")

    def test_submit_needs_an_allowed_city(self):
        self.set_session(status="opened", city=None)
        self.assertEqual(self.submit().json()["error_code"], "city_required")
        self.set_session(status="outside_city", city="Surat")
        self.assertEqual(self.submit().json()["error_code"], "outside_city")
        self.assertEqual(self.gemini.calls, 0)


# ---------------------------------------------------------------- phone numbers

class PhoneTests(unittest.TestCase):
    def test_valid(self):
        for raw in ("9876543210", "+919876543210", "919876543210", "09876543210", "+91 98765 43210",
                    "98765-43210", " 6000000000 ", "(+91) 7000000000"):
            self.assertIsNotNone(public_api.normalize_phone(raw), raw)
        self.assertEqual(public_api.normalize_phone("+91 98765 43210"), "919876543210")
        self.assertEqual(public_api.normalize_phone("09876543210"), "919876543210")
        self.assertEqual(public_api.normalize_phone("6000000000"), "916000000000")

    def test_invalid(self):
        for raw in ("", None, "5876543210", "12345", "987654321", "98765432101", "+19876543210", "+9109876543210",
                    "0091987654321", "+9876543210", "9+919876543210", "98765abc10", "+91 5876543210", "919876543210123", "0 5876543210"):
            self.assertIsNone(public_api.normalize_phone(raw), raw)

    def test_invalid_phone_on_submit(self):
        case = PublicApiTestCase("run")
        case.setUp()
        try:
            case.ready_session()
            response = case.submit(phone="12345")
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["error_code"], "invalid_phone")
            self.assertEqual(case.db.tables["tryon_leads"], [])
        finally:
            case.doCleanups()


# ---------------------------------------------------------------- c) submit

class SubmitTests(PublicApiTestCase):
    def test_happy_path(self):
        self.ready_session()
        with captured() as out:
            response = self.submit(phone="+91 98765 43210")
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json(), {"status": "generating"})

        # The background job ran (TestClient waits for it).
        self.assertEqual(self.session["status"], "sent")
        self.assertTrue(self.session["completed_at"])
        self.assertEqual(self.client.get(f"/ig-tryon/session/{CODE}/status").json(), {"status": "sent", "error": None})

        lead = self.db.tables["tryon_leads"][0]
        self.assertEqual(lead["phone_number"], PHONE)
        self.assertEqual(lead["city"], "Ahmedabad")
        self.assertEqual(lead["consent_text"], CONSENT_TEXT)
        self.assertEqual(lead["session_id"], SESSION)
        self.assertEqual(lead["post_id"], POST)
        self.assertTrue(lead["consented_at"])
        self.assertEqual(lead["whatsapp_message_id"], "wamid.tryon-1")

        # One charge of one web try-on's price, keyed by the session; no refund.
        debit = self.ledger("web_tryon")
        self.assertEqual(len(debit), 1)
        self.assertEqual(debit[0]["attempt_id"], SESSION)
        self.assertEqual(-debit[0]["delta"], 50)
        self.assertEqual(self.ledger("web_tryon_refund"), [])

        # Gemini: the fixed model, 1K, the selfie then the jewellery picture.
        request = self.gemini.requests[0]
        self.assertEqual(request["model"], "gemini-nano-banana-2.1")
        self.assertEqual(request["config"].image_config.image_size, "1K")
        prompt, selfie_part, reference_part = request["contents"]
        self.assertEqual(prompt, EXPECTED_TRYON_PROMPT)
        self.assertEqual(reference_part.inline_data.data, self.db.files[("instagram-posts", FRAME_PATH)])
        self.assertEqual(selfie_part.inline_data.mime_type, "image/jpeg")

        # WhatsApp template to the normalised number, image uploaded.
        self.assertEqual(len(self.http.uploads), 1)
        send = self.http.sends[0]
        self.assertEqual(send["to"], PHONE)
        self.assertEqual(send["template"]["components"][1]["parameters"][0]["text"], "Shree Jewels")

        # Cost logged as ig_tryon for this shop.
        attempt = self.db.only_attempt()
        self.assertEqual(attempt["attempt_type"], "ig_tryon")
        self.assertEqual(attempt["shop_id"], SHOP)
        self.assertEqual(attempt["status"], "succeeded")
        self.assertEqual(attempt["credits_charged"], 50)
        self.assertEqual(attempt["model_id"], "gemini-nano-banana-2.1")
        self.assertIsNotNone(attempt.get("ai_cost_inr"))
        self.assertNotIn(PHONE_LOCAL, str(attempt))
        self.assertNotIn(PHONE_LOCAL, out.getvalue())
        self.assertIn("****3210", out.getvalue())

    def test_submit_works_without_a_model_image(self):
        # Only the picked picture is ever used for the try-on; no model image needed.
        self.post_row()["model_image_path"] = None
        self.ready_session()
        response = self.submit()
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(self.session["status"], "sent")
        self.assertEqual(self.client.get(f"/ig-tryon/session/{CODE}/status").json(), {"status": "sent", "error": None})
        _prompt, _selfie, reference_part = self.gemini.requests[0]["contents"]
        self.assertEqual(reference_part.inline_data.data, self.db.files[("instagram-posts", FRAME_PATH)])
        self.assertEqual(len(self.ledger("web_tryon")), 1)

    def test_one_tryon_per_session(self):
        self.ready_session()
        self.assertEqual(self.submit().status_code, 202)
        again = self.submit()
        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.json()["error_code"], "already_sent")
        self.assertEqual(len(self.ledger("web_tryon")), 1)
        self.assertEqual(self.gemini.calls, 1)

    def test_generating_and_used_sessions_are_refused(self):
        self.ready_session(status="generating")
        self.assertEqual(self.submit().json()["error_code"], "already_generating")
        self.ready_session(status="failed", error="not_on_whatsapp")
        self.assertEqual(self.submit().json()["error_code"], "already_used")
        self.ready_session()
        self.db.tables["tryon_leads"].append({"id": "old", "shop_id": SHOP, "session_id": SESSION, "phone_number": PHONE})
        self.assertEqual(self.submit().json()["error_code"], "already_used")
        self.assertEqual(self.gemini.calls, 0)
        self.assertEqual(self.ledger("web_tryon"), [])

    def test_post_not_ready(self):
        self.ready_session()
        self.post_row()["status"] = "preparing"
        self.assertEqual(self.submit().json()["error_code"], "preparing")
        self.post_row()["status"] = "failed"
        self.assertEqual(self.submit().json()["error_code"], "piece_unavailable")

    def test_consent_required(self):
        self.ready_session()
        for consent, text in (("false", CONSENT_TEXT), ("", CONSENT_TEXT), ("true", ""), ("true", "   ")):
            response = self.submit(consent=consent, consent_text=text)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["error_code"], "consent_required")
        self.assertEqual(self.db.tables["tryon_leads"], [])
        self.assertEqual(self.ledger("web_tryon"), [])

    def test_daily_limit_per_phone_india_day(self):
        self.ready_session()
        today_ist = now().astimezone(IST).replace(hour=0, minute=1, second=0, microsecond=0)
        leads = self.db.tables["tryon_leads"]
        for i in range(3):
            leads.append({"id": f"l{i}", "shop_id": SHOP, "session_id": f"s{i}", "phone_number": PHONE,
                          "consented_at": iso(today_ist.astimezone(timezone.utc))})
        response = self.submit(phone="09876543210")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["error_code"], "daily_limit")
        self.assertEqual(self.ledger("web_tryon"), [])

        # Yesterday (India time) and other numbers / shops do not count.
        for lead in leads:
            lead["consented_at"] = iso((today_ist - timedelta(minutes=2)).astimezone(timezone.utc))
        leads[0].update(consented_at=iso(now()), phone_number="919999900000")
        leads[1].update(consented_at=iso(now()), shop_id="other-shop")
        self.assertEqual(self.submit().status_code, 202)

    def three_leads_today(self) -> list[dict]:
        leads = self.db.tables["tryon_leads"]
        for i in range(3):
            leads.append({"id": f"l{i}", "shop_id": SHOP, "session_id": f"s{i}", "phone_number": PHONE,
                          "consented_at": iso(now()), "whatsapp_status": "delivered" if i else None})
        return leads

    def assert_limited(self):
        response = self.submit()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(
            response.json(),
            {"detail": "You've reached today's limit of 3 try-ons. Please try again tomorrow.", "error_code": "daily_limit"},
        )
        self.assertEqual(self.ledger("web_tryon"), [])

    def test_non_exempt_number_still_blocked_at_three(self):
        self.ready_session()
        leads = self.three_leads_today()
        # Other sessions that did not fail (sent / generating) still count.
        self.db.tables["ig_tryon_sessions"] += [
            {"id": "s1", "code": "AAAAAAA1", "shop_id": SHOP, "status": "sent"},
            {"id": "s2", "code": "AAAAAAA2", "shop_id": SHOP, "status": "generating"},
        ]
        with mock.patch.object(get_settings(), "TRYON_LIMIT_EXEMPT_PHONES", "+919000000001, 919000000002"):
            self.assert_limited()
        leads[0]["whatsapp_status"] = "read"
        self.assert_limited()

    def test_failed_whatsapp_delivery_is_not_counted(self):
        self.ready_session()
        leads = self.three_leads_today()
        leads[2]["whatsapp_status"] = "failed"
        self.assertEqual(self.submit().status_code, 202)

    def test_failed_session_is_not_counted(self):
        self.ready_session()
        self.three_leads_today()
        self.db.tables["ig_tryon_sessions"].append(
            {"id": "s1", "code": "AAAAAAA1", "shop_id": SHOP, "status": "failed", "error": "generation_failed"}
        )
        self.assertEqual(self.submit().status_code, 202)

    def test_exempt_number_skips_the_per_phone_limit(self):
        self.ready_session()
        self.three_leads_today()
        exempt = f" , +91{PHONE_LOCAL} ,, not-a-number "
        with captured() as out, mock.patch.object(get_settings(), "TRYON_LIMIT_EXEMPT_PHONES", exempt):
            response = self.submit()
        self.assertEqual(response.status_code, 202, response.text)
        # Credits charged as usual; the full number is never logged.
        self.assertEqual(len(self.ledger("web_tryon")), 1)
        self.assertNotIn(PHONE_LOCAL, out.getvalue())
        self.assertIn("****3210", out.getvalue())

    def test_exempt_list_parsing(self):
        self.assertEqual(public_api.limit_exempt_phones(""), frozenset())
        self.assertEqual(public_api.limit_exempt_phones(" , ,"), frozenset())
        self.assertEqual(
            public_api.limit_exempt_phones(" +919099282473 ,919876543210,9123456789, junk ,"),
            frozenset({"919099282473", "919876543210", "919123456789"}),
        )
        with mock.patch.object(get_settings(), "TRYON_LIMIT_EXEMPT_PHONES", ""):
            self.assertEqual(public_api.limit_exempt_phones(), frozenset())

    def test_file_checks(self):
        self.ready_session()
        cases = [
            (dict(selfie=b"x" * (10 * 1024 * 1024 + 1)), 413, "selfie_too_large"),
            (dict(selfie=jpeg(), content_type="image/gif"), 415, "selfie_type"),
            (dict(selfie=jpeg(), content_type="image/heic"), 415, "selfie_type"),
            (dict(selfie=b"definitely not an image"), 400, "selfie_unreadable"),
            (dict(selfie=b""), 400, "selfie_required"),
        ]
        for kwargs, status, code in cases:
            response = self.submit(**kwargs)
            self.assertEqual(response.status_code, status, (code, response.text))
            self.assertEqual(response.json()["error_code"], code)
        self.assertEqual(self.ledger("web_tryon"), [])
        self.assertEqual(self.db.tables["tryon_leads"], [])

    def test_selfie_is_downscaled(self):
        self.ready_session()
        self.assertEqual(self.submit(selfie=jpeg(3000, 2000)).status_code, 202)
        selfie_part = self.gemini.requests[0]["contents"][1]
        with Image.open(io.BytesIO(selfie_part.inline_data.data)) as image:
            self.assertEqual(max(image.size), 1536)

    def test_no_credits(self):
        self.ready_session()
        self.db.tables["credit_ledger"][0]["balance_after"] = 10
        response = self.submit()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"], "Try-on isn't available right now. Please visit the store.")
        self.assertNotIn("credit", response.text.lower())
        self.assertEqual(self.session["status"], "failed")
        self.assertEqual(self.session["error"], "no credits")
        self.assertEqual(self.db.tables["tryon_leads"], [])
        self.assertEqual(self.gemini.calls, 0)
        self.assertEqual(self.http.sends, [])
        attempt = self.db.only_attempt()
        self.assertEqual((attempt["status"], attempt["failed_step"]), ("failed", "credits"))

        # After a top-up the same link works (nothing was charged before).
        self.db.tables["credit_ledger"][0]["balance_after"] = 500
        self.assertEqual(self.submit().status_code, 202)
        self.assertEqual(self.session["status"], "sent")

    def test_suspended_shop(self):
        self.ready_session()
        self.db.tables["shops"][0]["is_suspended"] = True
        self.assertEqual(self.submit().json()["error_code"], "unavailable")
        self.assertEqual(self.ledger("web_tryon"), [])


# ---------------------------------------------------------------- vouchers

class VoucherTests(PublicApiTestCase):
    def test_code_format_and_shop_voucher(self):
        self.ready_session()
        self.assertEqual(self.submit().status_code, 202)
        lead = self.db.tables["tryon_leads"][0]
        self.assertRegex(lead["voucher_code"], r"^[A-Z]{2}-\d{4}$")
        self.assertTrue(lead["voucher_code"].startswith("SJ-"))
        expires = datetime.fromisoformat(lead["voucher_expires_at"]).astimezone(IST)
        self.assertEqual(expires.date(), now().astimezone(IST).date() + timedelta(days=7))
        self.assertEqual((expires.hour, expires.minute, expires.second), (23, 59, 59))

    def test_post_override(self):
        self.ready_session()
        self.post_row().update(voucher_text="Free nose pin with this set", voucher_valid_days=2)
        self.assertEqual(self.submit().status_code, 202)
        lead = self.db.tables["tryon_leads"][0]
        expires = datetime.fromisoformat(lead["voucher_expires_at"]).astimezone(IST)
        self.assertEqual(expires.date(), now().astimezone(IST).date() + timedelta(days=2))
        self.assertEqual(public_api.voucher_terms(self.post_row(), self.db.tables["shops"][0]),
                         ("Free nose pin with this set", 2))

    def test_post_text_with_shop_days(self):
        shop = {"ig_voucher_text": "Shop offer", "ig_voucher_valid_days": 5}
        self.assertEqual(public_api.voucher_terms({"voucher_text": "Post offer", "voucher_valid_days": None}, shop),
                         ("Post offer", 5))
        # No post offer saved (null): the shop's offer. Saved empty by the shop app: no offer at all.
        self.assertEqual(public_api.voucher_terms({"voucher_text": None, "voucher_valid_days": None}, shop),
                         ("Shop offer", 5))
        self.assertEqual(public_api.voucher_terms({"voucher_text": "", "voucher_valid_days": 7}, shop), (None, 7))
        self.assertEqual(public_api.voucher_terms({"voucher_text": "  ", "voucher_valid_days": None}, shop), (None, 5))
        self.assertEqual(public_api.voucher_terms(None, {"ig_voucher_text": None}), (None, 7))

    def test_no_voucher_text_no_code(self):
        self.ready_session()
        self.db.tables["shops"][0]["ig_voucher_text"] = None
        self.assertEqual(self.submit().status_code, 202)
        lead = self.db.tables["tryon_leads"][0]
        self.assertIsNone(lead.get("voucher_code"))
        self.assertIsNone(lead.get("voucher_expires_at"))

    def test_code_clash_retries(self):
        self.ready_session()
        self.db.tables["tryon_leads"].append({"id": "other", "shop_id": SHOP, "session_id": "other-session",
                                              "phone_number": "919999900000", "voucher_code": "SJ-0042"})
        with mock.patch.object(public_api.secrets, "randbelow", side_effect=[42, 7]):
            self.assertEqual(self.submit().status_code, 202)
        self.assertEqual(self.db.tables["tryon_leads"][1]["voucher_code"], "SJ-0007")

    def test_prefix(self):
        self.assertEqual(public_api.voucher_prefix("Shree Jewels"), "SJ")
        self.assertEqual(public_api.voucher_prefix("Tanishq"), "TA")
        self.assertEqual(public_api.voucher_prefix("Café Gold & Co"), "CG")
        self.assertEqual(public_api.voucher_prefix("ज्वेलर्स"), "XX")
        self.assertEqual(public_api.voucher_prefix("K"), "KX")


# ---------------------------------------------------------------- failures and refunds

class FailureTests(PublicApiTestCase):
    def assert_failed_and_refunded(self, error):
        self.assertEqual(self.session["status"], "failed")
        self.assertEqual(self.session["error"], error)
        self.assertEqual(len(self.ledger("web_tryon")), 1)
        refunds = self.ledger("web_tryon_refund")
        self.assertEqual(len(refunds), 1)
        self.assertEqual(refunds[0]["attempt_id"], SESSION)
        self.assertEqual(refunds[0]["delta"], 50)
        self.assertEqual(self.client.get(f"/ig-tryon/session/{CODE}/status").json(), {"status": "failed", "error": error})
        attempt = self.db.only_attempt()
        self.assertEqual(attempt["status"], "failed")
        self.assertEqual(attempt["credits_refunded"], 50)

    def test_refund_when_generation_returns_no_image(self):
        self.ready_session()
        self.gemini.outcome = fakes.empty_response()
        self.assertEqual(self.submit().status_code, 202)
        self.assert_failed_and_refunded("ai_no_image")
        self.assertEqual(self.http.sends, [])

    def test_refund_when_generation_raises(self):
        self.ready_session()
        self.gemini.outcome = ValueError("boom")
        self.assertEqual(self.submit().status_code, 202)
        self.assert_failed_and_refunded("ai_failed")

    def test_refund_when_reference_picture_is_missing(self):
        self.ready_session()
        self.db.storage_fail[("instagram-posts", "download")] = "object not found"
        self.assertEqual(self.submit().status_code, 202)
        self.assert_failed_and_refunded("piece_unavailable")
        self.assertEqual(self.gemini.calls, 0)

    def test_refund_when_whatsapp_fails(self):
        self.ready_session()
        self.http.send_response = FakeResponse(500, {"error": {"code": 131000, "message": "Something went wrong"}})
        self.assertEqual(self.submit().status_code, 202)
        self.assert_failed_and_refunded("whatsapp_failed")

    def test_not_on_whatsapp(self):
        self.ready_session()
        self.http.send_response = FakeResponse(400, {"error": {"code": 131026, "message": "Message undeliverable"}})
        self.assertEqual(self.submit().status_code, 202)
        self.assert_failed_and_refunded("not_on_whatsapp")

    def test_not_on_whatsapp_mapping(self):
        self.assertEqual(tryon_job.whatsapp_error_code(tryon_wa.TryonWhatsAppError("send failed status=400 code=131026 message=x")),
                         "not_on_whatsapp")
        self.assertEqual(tryon_job.whatsapp_error_code(tryon_wa.TryonWhatsAppError("send failed status=400 code=131030")),
                         "whatsapp_failed")
        self.assertEqual(tryon_job.whatsapp_error_code(RuntimeError("timeout")), "whatsapp_failed")

    def test_refund_only_once_even_if_called_again(self):
        self.ready_session()
        self.gemini.outcome = fakes.empty_response()
        self.submit()
        # A later stuck sweep / repeated failure path finds the session already finished.
        self.assertIsNone(tryon_job.fail_and_refund(self.db, session_id=SESSION, shop_id=SHOP, error="timeout",
                                                    credits_charged=50))
        self.assertEqual(len(self.ledger("web_tryon_refund")), 1)

    def test_stuck_session_is_failed_and_refunded(self):
        self.ready_session(status="generating")
        self.db.rpc_handlers["debit_credits_for_tryon"](
            {"p_shop_id": SHOP, "p_attempt_id": SESSION, "p_amount": 50}
        )
        self.db.tables["tryon_leads"].append({"id": "l1", "shop_id": SHOP, "session_id": SESSION, "phone_number": PHONE,
                                              "consented_at": iso(now() - timedelta(minutes=5))})
        self.assertEqual(self.client.get(f"/ig-tryon/session/{CODE}/status").json()["status"], "generating")
        self.db.tables["tryon_leads"][0]["consented_at"] = iso(now() - timedelta(minutes=16))
        self.assertEqual(self.client.get(f"/ig-tryon/session/{CODE}/status").json(), {"status": "failed", "error": "timeout"})
        self.assertEqual(len(self.ledger("web_tryon_refund")), 1)
        self.assertEqual(tryon_job.sweep_stuck(self.db), 0)  # nothing left, nothing refunded twice
        self.assertEqual(len(self.ledger("web_tryon_refund")), 1)

    def test_sweeper_only_on_render(self):
        with captured() as out:
            self.assertIsNone(tryon_job.start_stuck_sweeper({}))
        self.assertIn("off (not on Render)", out.getvalue())


# ---------------------------------------------------------------- selfie rules

class SelfieNeverStoredTests(PublicApiTestCase):
    def test_selfie_never_written_to_storage_disk_db_or_logs(self):
        self.ready_session()
        selfie = noisy_png()
        self.assertGreater(len(selfie), 1024 * 1024)
        files_before = dict(self.db.files)
        disk_writes: list = []
        real_open = builtins.open

        def spy_open(file, mode="r", *args, **kwargs):
            if any(flag in str(mode) for flag in ("w", "a", "x", "+")):
                disk_writes.append(str(file))
            return real_open(file, mode, *args, **kwargs)

        def no_disk(*_args, **_kwargs):
            disk_writes.append("temporary file")
            raise AssertionError("a temporary file was created")

        jobs: list = []
        real_run = tryon_job.run

        def keep_job(job, **kwargs):
            jobs.append(job)
            return real_run(job, **kwargs)

        with captured() as out, \
                mock.patch.object(builtins, "open", spy_open), \
                mock.patch.object(tempfile.SpooledTemporaryFile, "rollover", no_disk), \
                mock.patch.object(tempfile, "TemporaryFile", no_disk), \
                mock.patch.object(tempfile, "NamedTemporaryFile", no_disk), \
                mock.patch.object(tempfile, "mkstemp", no_disk), \
                mock.patch.object(tryon_job, "run", keep_job):
            response = self.submit(selfie=selfie, content_type="image/png")
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(self.session["status"], "sent")

        self.assertEqual(disk_writes, [])
        self.assertEqual(self.db.files, files_before)  # nothing uploaded to storage
        sent_selfie = self.gemini.requests[0]["contents"][1].inline_data.data
        for table, op, payload in self.db.log:
            text = repr(payload)
            self.assertNotIn(repr(selfie[:64])[2:-1], text, (table, op))
            self.assertNotIn(repr(sent_selfie[:64])[2:-1], text, (table, op))
            self.assertNotIn(repr(self.result_image[:64])[2:-1], text, (table, op))
        self.assertNotIn(PHONE_LOCAL, out.getvalue())
        self.assertEqual(len(jobs), 1)
        self.assertIsNone(jobs[0].selfie)  # reference dropped

    def test_selfie_dropped_on_failure_too(self):
        self.ready_session()
        self.gemini.outcome = fakes.empty_response()
        jobs: list = []
        real_run = tryon_job.run
        with mock.patch.object(tryon_job, "run", lambda job, **kw: (jobs.append(job), real_run(job, **kw))[1]):
            self.submit()
        self.assertIsNone(jobs[0].selfie)
        self.assertEqual(self.session["status"], "failed")


# ---------------------------------------------------------------- abuse limit and CORS

class RateLimitAndCorsTests(PublicApiTestCase):
    def test_30_requests_per_minute_per_ip(self):
        headers = {"X-Forwarded-For": "203.0.113.7, 10.0.0.1"}
        for _ in range(30):
            self.assertEqual(self.client.get(f"/ig-tryon/session/{CODE}/status", headers=headers).status_code, 200)
        blocked = self.client.get(f"/ig-tryon/session/{CODE}", headers=headers)
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.json()["error_code"], "rate_limited")
        self.assertIn("wait a minute", blocked.json()["detail"])
        # Another customer is not affected.
        other = self.client.get(f"/ig-tryon/session/{CODE}/status", headers={"X-Forwarded-For": "198.51.100.9"})
        self.assertEqual(other.status_code, 200)

    def test_extra_cors_origins(self):
        self.assertEqual(extra_cors_origins(""), [])
        self.assertEqual(
            extra_cors_origins(" https://try.example.com/ , https://b.example.com,,*,https://try.example.com"),
            ["https://try.example.com", "https://b.example.com"],
        )


class PromptTests(unittest.TestCase):
    def test_one_exact_prompt_for_every_piece_type(self):
        for piece in ("earrings", "necklace", "ring", "bangle", "set", "other", "unknown", "", None):
            with self.subTest(piece=piece):
                self.assertEqual(tryon_job.tryon_prompt(piece), EXPECTED_TRYON_PROMPT)
        self.assertEqual(tryon_job.tryon_prompt(), EXPECTED_TRYON_PROMPT)
        self.assertFalse(hasattr(prompts, "TRYON_PLACEMENT"))

    def test_model_and_size_unchanged(self):
        self.assertEqual((tryon_job.MODEL_ID, tryon_job.IMAGE_SIZE), ("gemini-nano-banana-2.1", "1K"))


class NoRetiredBotImportsTests(unittest.TestCase):
    def test_new_modules_do_not_import_the_old_bot(self):
        for name in ("public_api.py", "tryon_job.py", "prompts.py"):
            path = os.path.join(os.path.dirname(public_api.__file__), name)
            with open(path, encoding="utf-8") as handle:
                source = handle.read()
            self.assertIsNone(re.search(r"^\s*(from|import)\s+whatsapp_(state|watcher)\b", source, re.M), name)


if __name__ == "__main__":
    unittest.main()
