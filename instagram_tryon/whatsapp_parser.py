"""Reads a raw WhatsApp Cloud API webhook body into simple events for the try-on handler.

Separate from whatsapp_transport.parse_webhook_payload (the old bot's parser, left unchanged).

Event shapes (dicts):
  {"kind": "text",   "from_phone", "message_id", "text"}
  {"kind": "button", "from_phone", "message_id", "payload", "text"}   # template quick reply tap
  {"kind": "status", "message_id", "status", "recipient_id", "errors": [{"code", "title", "message"}]}
  {"kind": "other",  "from_phone", "message_id", "type"}              # image, audio, ...
"""
from typing import Any


def _errors(raw: Any) -> list[dict]:
    out: list[dict] = []
    for err in raw or []:
        if not isinstance(err, dict):
            continue
        error_data = err.get("error_data") if isinstance(err.get("error_data"), dict) else {}
        out.append(
            {
                "code": err.get("code"),
                "title": err.get("title"),
                "message": err.get("message") or error_data.get("details"),
            }
        )
    return out


def _message_event(message: dict) -> dict:
    msg_type = message.get("type")
    base = {"from_phone": message.get("from"), "message_id": message.get("id")}

    if msg_type == "text":
        return {"kind": "text", **base, "text": (message.get("text") or {}).get("body") or ""}

    if msg_type == "button":
        button = message.get("button") or {}
        return {"kind": "button", **base, "payload": button.get("payload") or "", "text": button.get("text") or ""}

    if msg_type == "interactive":
        # Interactive replies (not used by the try-on template, but read the same way just in case).
        interactive = message.get("interactive") or {}
        reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
        if reply.get("id"):
            return {"kind": "button", **base, "payload": reply.get("id") or "", "text": reply.get("title") or ""}

    return {"kind": "other", **base, "type": msg_type}


def parse_tryon_webhook(body: Any) -> list[dict]:
    """Never raises: a malformed body or entry is skipped."""
    events: list[dict] = []
    if not isinstance(body, dict):
        return events

    for entry in body.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes") or []:
            if not isinstance(change, dict):
                continue
            value = change.get("value") or {}
            if not isinstance(value, dict):
                continue

            for status in value.get("statuses") or []:
                if not isinstance(status, dict):
                    continue
                events.append(
                    {
                        "kind": "status",
                        "message_id": status.get("id"),
                        "status": status.get("status"),
                        "recipient_id": status.get("recipient_id"),
                        "errors": _errors(status.get("errors")),
                    }
                )

            for message in value.get("messages") or []:
                if isinstance(message, dict):
                    events.append(_message_event(message))

    return events
