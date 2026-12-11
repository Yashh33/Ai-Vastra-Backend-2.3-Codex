"""Instagram try-on, WhatsApp side: the new webhook parser, send_tryon_result (template), the
incoming-event handler (quick replies, STOP, DELETE, other text, status updates) and the
old-bot switch in the webhook and at startup.
Mocked: Supabase (in memory) and the WhatsApp HTTP client. No network, no real database, no AI."""
from tests import fakes  # noqa: F401  (fake settings first)

import asyncio
import contextlib
import io
import unittest
from types import SimpleNamespace
from unittest import mock

import supabase_client
import whatsapp_transport
from instagram_tryon import whatsapp as tryon_wa
from instagram_tryon.whatsapp_parser import parse_tryon_webhook

SHOP = "11111111-1111-4111-8111-111111111111"
OTHER_SHOP = "22222222-2222-4222-8222-222222222222"
POST = "33333333-3333-4333-8333-333333333333"
LEAD = "44444444-4444-4444-8444-444444444444"
LEAD_2 = "55555555-5555-4555-8555-555555555555"
PHONE = "919876543210"
OTHER_PHONE = "919999900000"


def wa_body(*, messages=None, statuses=None) -> dict:
    value = {"messaging_product": "whatsapp", "metadata": {"phone_number_id": "123"}}
    if messages is not None:
        value["contacts"] = [{"profile": {"name": "Test"}, "wa_id": PHONE}]
        value["messages"] = messages
    if statuses is not None:
        value["statuses"] = statuses
    return {"object": "whatsapp_business_account", "entry": [{"id": "1", "changes": [{"field": "messages", "value": value}]}]}


def text_msg(text, *, phone=PHONE, msg_id="wamid.in1"):
    return {"from": phone, "id": msg_id, "timestamp": "1", "type": "text", "text": {"body": text}}


def button_msg(payload, *, phone=PHONE, msg_id="wamid.btn1", text="Show details"):
    return {
        "from": phone,
        "id": msg_id,
        "timestamp": "1",
        "type": "button",
        "context": {"from": "15550001111", "id": "wamid.out1"},
        "button": {"payload": payload, "text": text},
    }


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body if body is not None else {"messages": [{"id": "wamid.out-new"}]}
        self.text = str(self._body)

    def json(self):
        return self._body


class FakeHttp:
    def __init__(self):
        self.posts: list[dict] = []
        self.response = FakeResponse()
        self.raise_exc = None

    def post(self, url, headers=None, json=None, **_kwargs):
        self.posts.append({"url": url, "headers": headers, "json": json})
        if self.raise_exc:
            raise self.raise_exc
        return self.response

    def texts(self) -> list[str]:
        return [p["json"]["text"]["body"] for p in self.posts if p["json"].get("type") == "text"]


@contextlib.contextmanager
def captured():
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        yield out


class ParserTests(unittest.TestCase):
    def test_text_message(self):
        events = parse_tryon_webhook(wa_body(messages=[text_msg("Hello")]))
        self.assertEqual(events, [{"kind": "text", "from_phone": PHONE, "message_id": "wamid.in1", "text": "Hello"}])

    def test_template_quick_reply_button(self):
        events = parse_tryon_webhook(wa_body(messages=[button_msg(f"SHOW_DETAILS:{LEAD}")]))
        self.assertEqual(
            events,
            [{"kind": "button", "from_phone": PHONE, "message_id": "wamid.btn1",
              "payload": f"SHOW_DETAILS:{LEAD}", "text": "Show details"}],
        )

    def test_status_updates_with_errors(self):
        statuses = [
            {"id": "wamid.out1", "status": "delivered", "recipient_id": PHONE, "timestamp": "1"},
            {
                "id": "wamid.out2",
                "status": "failed",
                "recipient_id": PHONE,
                "errors": [{"code": 131026, "title": "Message undeliverable", "error_data": {"details": "nope"}}],
            },
        ]
        events = parse_tryon_webhook(wa_body(statuses=statuses))
        self.assertEqual(events[0], {"kind": "status", "message_id": "wamid.out1", "status": "delivered",
                                     "recipient_id": PHONE, "errors": []})
        self.assertEqual(events[1]["status"], "failed")
        self.assertEqual(events[1]["errors"], [{"code": 131026, "title": "Message undeliverable", "message": "nope"}])

    def test_other_message_types_and_bad_bodies(self):
        image = {"from": PHONE, "id": "wamid.img", "type": "image", "image": {"id": "media1"}}
        self.assertEqual(parse_tryon_webhook(wa_body(messages=[image]))[0]["kind"], "other")
        self.assertEqual(parse_tryon_webhook(None), [])
        self.assertEqual(parse_tryon_webhook({"entry": "nope"}), [])
        self.assertEqual(parse_tryon_webhook({"entry": [{"changes": [None, {"value": "x"}]}]}), [])
        mixed = wa_body(messages=["junk", text_msg("hi")], statuses=["junk"])
        self.assertEqual([e["kind"] for e in parse_tryon_webhook(mixed)], ["text"])


class TryonWhatsAppTestCase(unittest.TestCase):
    def setUp(self):
        self.db = fakes.FakeSupabase()
        self.http = FakeHttp()
        self.db.tables["shops"] = [
            {"id": SHOP, "name": "Shree Jewels", "ig_voucher_text": "Flat 10% off making charges",
             "store_address": "CG Road, Ahmedabad", "store_maps_url": "https://maps.app.goo.gl/abc"},
            {"id": OTHER_SHOP, "name": "Plain Shop", "ig_voucher_text": None,
             "store_address": "", "store_maps_url": "https://maps.app.goo.gl/xyz"},
        ]
        self.db.tables["instagram_posts"] = [{"id": POST, "shop_id": SHOP, "voucher_text": "Free nose pin on this set"}]
        self.db.tables["instagram_accounts"] = [{"shop_id": SHOP, "ig_username": "shreejewels"}]
        self.db.tables["tryon_leads"] = [
            {"id": LEAD, "shop_id": SHOP, "post_id": POST, "phone_number": PHONE, "voucher_code": "SJ-7K2Q",
             "voucher_expires_at": "2026-12-20T10:00:00+00:00", "whatsapp_message_id": None,
             "whatsapp_status": None, "opted_out_at": None},
            {"id": LEAD_2, "shop_id": OTHER_SHOP, "post_id": None, "phone_number": f"+{PHONE}",
             "voucher_code": None, "voucher_expires_at": None, "whatsapp_message_id": "wamid.out1",
             "whatsapp_status": "sent", "opted_out_at": None},
            {"id": "66666666-6666-4666-8666-666666666666", "shop_id": SHOP, "post_id": None,
             "phone_number": OTHER_PHONE, "voucher_code": None, "voucher_expires_at": None,
             "whatsapp_message_id": None, "whatsapp_status": None, "opted_out_at": None},
        ]
        tryon_wa.reset_caches()
        for patch in (
            mock.patch.object(supabase_client, "RETRY_DELAY_SECONDS", 0),
            mock.patch.object(tryon_wa, "get_supabase_admin_client", lambda: self.db),
            mock.patch.object(whatsapp_transport, "_client", self.http),
            mock.patch.object(whatsapp_transport, "upload_media", self.fake_upload),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.uploads: list[tuple] = []

    def fake_upload(self, image_bytes, mime_type):
        self.uploads.append((image_bytes, mime_type))
        return "media-123"

    def lead(self, lead_id=LEAD) -> dict:
        return next(row for row in self.db.tables["tryon_leads"] if row["id"] == lead_id)

    def deliver(self, **kwargs) -> str:
        with captured() as out:
            tryon_wa.handle_webhook_body(wa_body(**kwargs))
        return out.getvalue()


class SendTryonResultTests(TryonWhatsAppTestCase):
    def test_sends_template_and_saves_message_id(self):
        with captured() as out:
            message_id = tryon_wa.send_tryon_result(f"+{PHONE}", b"jpeg-bytes", "image/jpeg", "Shree\nJewels", LEAD)

        self.assertEqual(message_id, "wamid.out-new")
        self.assertEqual(self.uploads, [(b"jpeg-bytes", "image/jpeg")])
        self.assertEqual(len(self.http.posts), 1)
        payload = self.http.posts[0]["json"]
        self.assertEqual(payload["to"], PHONE)
        self.assertEqual(payload["type"], "template")
        template = payload["template"]
        self.assertEqual(template["name"], "tryon_result")
        self.assertEqual(template["language"], {"code": "en"})
        header, body, button0, button1 = template["components"]
        self.assertEqual(header, {"type": "header", "parameters": [{"type": "image", "image": {"id": "media-123"}}]})
        self.assertEqual(body, {"type": "body", "parameters": [{"type": "text", "text": "Shree Jewels"}]})
        self.assertEqual(button0["sub_type"], "quick_reply")
        self.assertEqual(button0["index"], "0")
        self.assertEqual(button0["parameters"], [{"type": "payload", "payload": f"SHOW_DETAILS:{LEAD}"}])
        self.assertEqual(button1["index"], "1")
        self.assertEqual(button1["parameters"], [{"type": "payload", "payload": f"TRY_ANOTHER:{LEAD}"}])
        self.assertEqual(self.lead()["whatsapp_message_id"], "wamid.out-new")

        log = out.getvalue()
        self.assertIn("****3210", log)
        self.assertNotIn(PHONE, log)
        self.assertNotIn(fakes.os.environ["WHATSAPP_ACCESS_TOKEN"], log)

    def test_template_name_and_language_come_from_settings(self):
        settings = SimpleNamespace(WHATSAPP_TRYON_TEMPLATE_NAME="tryon_v2", WHATSAPP_TRYON_TEMPLATE_LANG="hi",
                                   WHATSAPP_PHONE_NUMBER_ID="999")
        with mock.patch.object(tryon_wa, "get_settings", lambda: settings), captured():
            tryon_wa.send_tryon_result(PHONE, b"x", "image/png", "Shop", LEAD)
        template = self.http.posts[0]["json"]["template"]
        self.assertEqual((template["name"], template["language"]["code"]), ("tryon_v2", "hi"))
        self.assertIn("/999/messages", self.http.posts[0]["url"])

    def test_upload_failure_sends_nothing(self):
        def broken_upload(*_args):
            raise whatsapp_transport.WhatsAppTransportError("upload_media failed status=500")

        with mock.patch.object(whatsapp_transport, "upload_media", broken_upload):
            with self.assertRaises(whatsapp_transport.WhatsAppTransportError):
                tryon_wa.send_tryon_result(PHONE, b"x", "image/jpeg", "Shop", LEAD)
        self.assertEqual(self.http.posts, [])
        self.assertIsNone(self.lead()["whatsapp_message_id"])

    def test_send_failure_raises_with_masked_phone(self):
        self.http.response = FakeResponse(400, {"error": {"code": 132001, "message": "Template does not exist"}})
        with self.assertRaises(tryon_wa.TryonWhatsAppError) as ctx:
            tryon_wa.send_tryon_result(PHONE, b"x", "image/jpeg", "Shop", LEAD)
        self.assertIn("****3210", str(ctx.exception))
        self.assertIn("132001", str(ctx.exception))
        self.assertNotIn(PHONE, str(ctx.exception))
        self.assertIsNone(self.lead()["whatsapp_message_id"])

    def test_failure_to_save_id_still_returns_it(self):
        self.db.fail[("tryon_leads", "update")] = "boom"
        with captured() as out:
            message_id = tryon_wa.send_tryon_result(PHONE, b"x", "image/jpeg", "Shop", LEAD)
        self.assertEqual(message_id, "wamid.out-new")
        self.assertIn("could not save message id", out.getvalue())


class IncomingEventTests(TryonWhatsAppTestCase):
    def test_show_details_uses_post_voucher(self):
        self.deliver(messages=[button_msg(f"SHOW_DETAILS:{LEAD}")])
        self.assertEqual(
            self.http.texts(),
            ["Shree Jewels\n🎁 Free nose pin on this set\nCode: SJ-7K2Q · Valid till 20 Dec\n"
             "📍 Get directions: https://maps.app.goo.gl/abc"],
        )
        self.assertEqual(self.http.posts[0]["json"]["to"], PHONE)

    def test_show_details_falls_back_to_shop_voucher(self):
        self.lead()["post_id"] = None
        self.deliver(messages=[button_msg(f"SHOW_DETAILS:{LEAD}")])
        self.assertIn("Flat 10% off making charges", self.http.texts()[0])

    def test_show_details_without_voucher_sends_name_address_map_only(self):
        # LEAD_2: shop without voucher text and without address; lead saved with a leading +.
        self.deliver(messages=[button_msg(f"SHOW_DETAILS:{LEAD_2}")])
        self.assertEqual(self.http.texts(), ["Plain Shop\n📍 Get directions: https://maps.app.goo.gl/xyz"])

    def test_show_details_for_someone_elses_lead_reveals_nothing(self):
        log = self.deliver(messages=[button_msg(f"SHOW_DETAILS:{LEAD}", phone=OTHER_PHONE)])
        self.assertEqual(self.http.texts(), [tryon_wa.HELP_TEXT])
        self.assertIn("another number", log)

    def test_bad_lead_id_does_not_crash(self):
        self.deliver(messages=[button_msg("SHOW_DETAILS:not-a-uuid")])
        self.assertEqual(self.http.texts(), [tryon_wa.HELP_TEXT])

    def test_try_another_links_shop_instagram(self):
        self.deliver(messages=[button_msg(f"TRY_ANOTHER:{LEAD}", text="Try another piece")])
        self.assertEqual(
            self.http.texts(),
            ["Comment TRY on any other post on our Instagram to try it on 👉 https://instagram.com/shreejewels"],
        )

    def test_stop_opts_out_every_lead_of_that_number(self):
        self.deliver(messages=[text_msg("  stop ")])
        self.assertIsNotNone(self.lead(LEAD)["opted_out_at"])
        self.assertIsNotNone(self.lead(LEAD_2)["opted_out_at"])  # saved as +91...
        self.assertIsNone(self.lead("66666666-6666-4666-8666-666666666666")["opted_out_at"])
        self.assertEqual(self.http.texts(), [tryon_wa.STOP_REPLY])

    def test_stop_not_confirmed_if_not_saved(self):
        self.db.fail[("tryon_leads", "update")] = "boom"
        log = self.deliver(messages=[text_msg("STOP")])
        self.assertEqual(self.http.texts(), [])
        self.assertIn("STOP NOT SAVED phone=****3210", log)

    def test_delete_request_is_logged_and_answered(self):
        log = self.deliver(messages=[text_msg(" Delete")])
        self.assertIn("[ig_tryon] DATA DELETION REQUEST phone=****3210", log)
        self.assertEqual(self.http.texts(), [tryon_wa.DELETE_REPLY])

    def test_other_text_gets_help_once(self):
        self.deliver(messages=[text_msg("HELLO", msg_id="wamid.a")])
        self.deliver(messages=[text_msg("hello again", msg_id="wamid.b")])
        self.assertEqual(self.http.texts(), [tryon_wa.HELP_TEXT])
        self.assertEqual(
            tryon_wa.HELP_TEXT,
            "This number sends the try-on images you request from shops on Instagram. "
            "Reply STOP to stop offers or DELETE to delete your data.",
        )

    def test_same_message_delivered_twice_is_answered_once(self):
        self.deliver(messages=[text_msg("DELETE")])
        self.deliver(messages=[text_msg("DELETE")])
        self.assertEqual(len(self.http.posts), 1)

    def test_image_is_ignored(self):
        image = {"from": PHONE, "id": "wamid.img", "type": "image", "image": {"id": "media1"}}
        self.deliver(messages=[image])
        self.assertEqual(self.http.posts, [])

    def test_status_update_saved_and_never_replied(self):
        self.deliver(statuses=[{"id": "wamid.out1", "status": "delivered", "recipient_id": PHONE}])
        self.assertEqual(self.lead(LEAD_2)["whatsapp_status"], "delivered")
        self.deliver(statuses=[{"id": "wamid.out1", "status": "read", "recipient_id": PHONE}])
        self.assertEqual(self.lead(LEAD_2)["whatsapp_status"], "read")
        # Late "delivered" after "read" does not move it back.
        self.deliver(statuses=[{"id": "wamid.out1", "status": "delivered", "recipient_id": PHONE}])
        self.assertEqual(self.lead(LEAD_2)["whatsapp_status"], "read")
        self.assertEqual(self.http.posts, [])

    def test_failed_status_logged_without_full_phone(self):
        log = self.deliver(statuses=[{"id": "wamid.out1", "status": "failed", "recipient_id": PHONE,
                                      "errors": [{"code": 131047, "title": "Re-engagement message"}]}])
        self.assertEqual(self.lead(LEAD_2)["whatsapp_status"], "failed")
        self.assertIn("131047", log)
        self.assertNotIn(PHONE, log)

    def test_unknown_message_id_status_changes_nothing(self):
        self.deliver(statuses=[{"id": "wamid.unknown", "status": "read", "recipient_id": PHONE}])
        self.assertEqual(self.lead(LEAD_2)["whatsapp_status"], "sent")

    def test_database_errors_never_escape(self):
        self.db.fail[("tryon_leads", "*")] = "database down"
        log = self.deliver(
            messages=[button_msg(f"SHOW_DETAILS:{LEAD}")],
            statuses=[{"id": "wamid.out1", "status": "read", "recipient_id": PHONE}],
        )
        self.assertIn("event failed kind=status", log)
        self.assertIn("event failed kind=button", log)

    def test_send_errors_never_escape(self):
        self.http.raise_exc = RuntimeError("network down")
        log = self.deliver(messages=[text_msg("DELETE")])
        self.assertIn("reply failed", log)
        self.assertNotIn(PHONE, log)

    def test_logs_never_hold_full_phone(self):
        log = self.deliver(messages=[text_msg("hi", msg_id="m1"), text_msg("STOP", msg_id="m2"),
                                     button_msg(f"SHOW_DETAILS:{LEAD}", msg_id="m3")])
        self.assertNotIn(PHONE, log)


class DetailsTextTests(unittest.TestCase):
    SHOP = {"name": "Shree Jewels", "ig_voucher_text": "Flat 10% off making charges",
            "store_address": "CG Road, Ahmedabad", "store_maps_url": "https://maps.app.goo.gl/abc"}
    LEAD = {"voucher_code": "SJ-7K2Q", "voucher_expires_at": "2026-12-18T18:29:59+00:00"}

    def build(self, shop=None, post=None, lead=None):
        return tryon_wa.build_details_text({**self.SHOP, **(shop or {})}, post or {}, {**self.LEAD, **(lead or {})})

    def test_full_message(self):
        self.assertEqual(
            self.build(),
            "Shree Jewels\n🎁 Flat 10% off making charges\nCode: SJ-7K2Q · Valid till 18 Dec\n"
            "📍 Get directions: https://maps.app.goo.gl/abc",
        )

    def test_post_voucher_wins_over_shop_voucher(self):
        self.assertIn("🎁 Free nose pin\n", self.build(post={"voucher_text": "Free nose pin"}))

    def test_no_voucher_text_no_gift_and_no_code_line(self):
        self.assertEqual(
            self.build(shop={"ig_voucher_text": "  "}),
            "Shree Jewels\n📍 Get directions: https://maps.app.goo.gl/abc",
        )

    def test_no_maps_link_shows_the_address(self):
        self.assertEqual(
            self.build(shop={"store_maps_url": None}),
            "Shree Jewels\n🎁 Flat 10% off making charges\nCode: SJ-7K2Q · Valid till 18 Dec\n📍 CG Road, Ahmedabad",
        )

    def test_no_maps_link_and_no_address_no_pin_line(self):
        self.assertEqual(
            self.build(shop={"store_maps_url": "", "store_address": None}),
            "Shree Jewels\n🎁 Flat 10% off making charges\nCode: SJ-7K2Q · Valid till 18 Dec",
        )

    def test_no_address_line_when_the_maps_link_exists(self):
        text = self.build()
        self.assertNotIn("Address", text)
        self.assertNotIn("CG Road", text)

    def test_code_line_with_only_code_or_only_date(self):
        self.assertIn("\nCode: SJ-7K2Q\n", self.build(lead={"voucher_expires_at": None}))
        self.assertIn("\nValid till 18 Dec\n", self.build(lead={"voucher_code": ""}))
        self.assertEqual(
            self.build(lead={"voucher_code": None, "voucher_expires_at": None}),
            "Shree Jewels\n🎁 Flat 10% off making charges\n📍 Get directions: https://maps.app.goo.gl/abc",
        )


class OldBotSwitchTests(unittest.TestCase):
    def test_webhook_goes_to_tryon_unless_old_bot_enabled(self):
        import whatsapp_api

        body = wa_body(messages=[text_msg("menu")])
        for flag, expect_old in (("false", False), ("", False), ("TRUE", True)):
            settings = SimpleNamespace(WHATSAPP_OLD_BOT_ENABLED=flag)
            with mock.patch.object(whatsapp_api, "get_settings", lambda: settings), \
                    mock.patch.object(whatsapp_api, "handle_incoming") as old, \
                    mock.patch.object(whatsapp_api, "handle_tryon_webhook") as new, captured():
                whatsapp_api.process_webhook_events(body)
            self.assertEqual(old.called, expect_old, flag)
            self.assertEqual(new.called, not expect_old, flag)

    def test_tryon_handler_crash_never_escapes_webhook(self):
        import whatsapp_api

        settings = SimpleNamespace(WHATSAPP_OLD_BOT_ENABLED="false")
        with mock.patch.object(whatsapp_api, "get_settings", lambda: settings), \
                mock.patch.object(whatsapp_api, "handle_tryon_webhook", side_effect=RuntimeError("x")), captured():
            whatsapp_api.process_webhook_events({})

    def test_startup_watcher_needs_old_bot_and_watcher_on(self):
        import main

        cases = [
            ("true", "true", True, "OLD bot"),
            ("true", "false", False, "WhatsApp watcher disabled (WHATSAPP_WATCHER_ENABLED=false)"),
            ("false", "true", False, "Instagram try-on"),
            ("false", "false", False, "WhatsApp watcher disabled (WHATSAPP_WATCHER_ENABLED=false)"),
        ]
        for old_bot, watcher, expect_start, expect_log in cases:
            settings = SimpleNamespace(WHATSAPP_OLD_BOT_ENABLED=old_bot, WHATSAPP_WATCHER_ENABLED=watcher)
            with mock.patch.object(main, "get_settings", lambda: settings), \
                    mock.patch.object(main, "start_completion_watcher") as start, captured() as out:
                asyncio.run(main._start_whatsapp_completion_watcher())
            self.assertEqual(start.called, expect_start, (old_bot, watcher))
            self.assertIn(expect_log, out.getvalue())
            self.assertEqual(out.getvalue().count("\n"), 1)


class NoOldBotImportsTest(unittest.TestCase):
    def test_package_never_imports_old_bot(self):
        import ast
        import pathlib

        for path in pathlib.Path(tryon_wa.__file__).parent.glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                for name in names:
                    self.assertNotIn(name.split(".")[0], ("whatsapp_state", "whatsapp_watcher"), path.name)


if __name__ == "__main__":
    unittest.main()
