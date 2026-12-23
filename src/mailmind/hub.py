"""Telegram through telegram-hub: one local service whose bot serves every project of the owner.

`HubTelegram` stands in for `TelegramClient`: hub events become the Bot API updates that `Bot`
and `runner.run_loop` read, and their sends and edits go to the hub. The hub owns the token, the
pairing and the topics, so everything that arrives is the owner's.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from .telegram import TelegramError
from .telegram_hub import HubError, TelegramHub

log = logging.getLogger("mailmind.hub")

CHAT_ID = "hub"
CONSUMER = "mailmind"
COMMANDS = {
    "digest": "send the digest now",
    "todo": "open reply/action items",
    "sync": "sync, triage and alert now",
    "help": "what mailmind can do",
}
# Another bot's chat counts messages and topics from 1 too, and the database may still hold ids
# of the bot used before; with this added they never match.
ID_BASE = 1_000_000_000_000
# How long a send may wait for Telegram. After that the hub still sends it, on its own.
SEND_WAIT_SECONDS = 60


def _keyboard(rows: list[list[dict[str, Any]]]) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": b["text"], "callback_data": b["data"]} for b in row if "data" in b]
            for row in rows
        ]
    }


def _buttons(markup: dict[str, Any] | None) -> list[list[dict[str, str]]]:
    rows = (markup or {}).get("inline_keyboard") or []
    return [[{"text": b["text"], "data": b["callback_data"]} for b in row] for row in rows]


class HubTelegram:
    def __init__(self, hub: TelegramHub, sleep: Callable[[float], None] = time.sleep) -> None:
        self._hub = hub
        self._sleep = sleep
        self._leased: list[int] = []  # delivered to us and not acknowledged yet
        self._commands_set = False

    @classmethod
    def connect(cls, project: str) -> HubTelegram:
        try:
            return cls(TelegramHub.connect(project, CONSUMER, retry_seconds=5))
        except HubError as exc:
            raise TelegramError(str(exc)) from None

    def _call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except HubError as exc:
            network = exc.code == "NETWORK_RETRYABLE"
            raise TelegramError(f"telegram-hub: {exc}", network=network) from None

    def get_me(self) -> dict[str, Any]:
        info = self._call(self._hub.project)
        if not info.get("paired"):
            raise TelegramError("telegram-hub is not paired yet: run `telegram-hub setup`")
        return {"username": info.get("bot") or "?"}

    # --- inbound -------------------------------------------------------------------------

    def get_updates(self, offset: int | None = None, timeout: int = 25) -> list[dict[str, Any]]:
        """Like the Bot API: asking from `offset` on confirms every earlier update."""
        if not self._commands_set:
            self._call(self._hub.set_commands, COMMANDS)
            self._commands_set = True
        done = [i for i in self._leased if offset is not None and i < offset]
        if done:
            self._call(self._hub.ack, *done)
        events = sorted(self._call(self._hub.events, timeout), key=lambda e: e["id"])
        self._leased = [e["id"] for e in events]
        return [self._update(e) for e in events]

    def _update(self, event: dict[str, Any]) -> dict[str, Any]:
        """The event as a Bot API update; one without content for events mailmind has no use for."""
        update: dict[str, Any] = {"update_id": event["id"]}
        kind = event["type"]
        if kind == "button":
            source = event["source"]
            update["callback_query"] = {
                "id": str(event["id"]),
                "data": event["data"],
                # the hub edits by its own id, and keeps the HTML that was sent
                "message": {
                    "chat": {"id": CHAT_ID},
                    "message_id": source["id"],
                    "html": source["text"],
                    "reply_markup": _keyboard(source["buttons"]),
                },
            }
        elif kind in ("message", "command"):
            text = event.get("text", "")
            if kind == "command":
                text = f"/{event['name']} {event['args']}".strip()
            message: dict[str, Any] = {"chat": {"id": CHAT_ID}, "text": text}
            if event.get("message_id"):
                message["message_id"] = ID_BASE + event["message_id"]
            if event.get("reply_to"):
                message["reply_to_message"] = {
                    "message_id": ID_BASE + event["reply_to"]["message_id"]
                }
            if event.get("thread"):  # a chain of replies, wherever in the chat it was started
                message["message_thread_id"] = ID_BASE + event["thread"]
                message["is_topic_message"] = True
            update["message"] = message
        elif kind == "send_failed":
            log.error("telegram-hub gave up on message %s: %s", event["send_id"], event["error"])
        return update

    # --- outbound ------------------------------------------------------------------------

    def send_message(
        self,
        chat_id: int | str,
        html_text: str,
        *,
        reply_to_message_id: int | None = None,
        message_thread_id: int | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> list[int]:
        """Send; returns the message ids, or none when the hub took it but Telegram is away."""
        options: dict[str, Any] = {"format": "html", "wait": 25}
        if reply_markup:
            options["buttons"] = _buttons(reply_markup)
        # ids below ID_BASE belong to the bot used before
        if reply_to_message_id is not None and reply_to_message_id > ID_BASE:
            options["reply_to"] = reply_to_message_id - ID_BASE
        elif message_thread_id is not None and message_thread_id > ID_BASE:
            options["thread"] = message_thread_id - ID_BASE
        try:
            sent = self._hub.send(html_text, **options)
        except HubError as exc:
            if exc.status != 404 or not ({"reply_to", "thread"} & options.keys()):
                raise TelegramError(
                    f"telegram-hub: {exc}", network=exc.code == "NETWORK_RETRYABLE"
                ) from None
            # the hub has forgotten what this answers; the text still matters
            options.pop("reply_to", None)
            options.pop("thread", None)
            sent = self._call(self._hub.send, html_text, **options)
        waited = 0
        while sent["status"] in ("queued", "sending"):
            if waited >= SEND_WAIT_SECONDS:
                log.warning("message %s waits in telegram-hub and is sent later", sent["id"])
                return []
            self._sleep(2)
            waited += 2
            try:
                sent = self._hub.get(sent["id"])
            except HubError as exc:
                if exc.code != "NETWORK_RETRYABLE":
                    raise TelegramError(f"telegram-hub: {exc}") from None
        if sent["status"] != "sent":
            raise TelegramError(f"telegram-hub could not send: {sent.get('error', sent['status'])}")
        return [ID_BASE + i for i in sent["message_ids"]]

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> bool:
        """False: `text` was not shown, because the hub has already answered the tap."""
        return False

    def edit_message_text(
        self,
        chat_id: int | str,
        message_id: int,
        html_text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        """Replace a message's text; without `reply_markup` its buttons are removed."""
        self._call(
            self._hub.edit, message_id, html_text, format="html", buttons=_buttons(reply_markup)
        )
