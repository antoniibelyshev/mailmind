"""Telegram chat handling: authorization, commands and free-text Q&A."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from datetime import datetime
from typing import Any

from . import assistant, notify
from .config import Settings
from .llm import LLM, LLMError
from .telegram import TelegramClient, TelegramError, escape

log = logging.getLogger("mailmind.bot")

HELP = """\
<b>mailmind</b>: ask about your mail or tell me what to do, in plain language.
Examples: "what needs a reply?", "mark the invoice thread as done", \
"snooze the contract thread until Friday", "treat news@shop.io as noise", "sync now".

/digest: send the digest now
/todo: open reply/action items
/sync: sync, triage and alert now
/help: this message"""


class Bot:
    def __init__(
        self,
        settings: Settings,
        conn: sqlite3.Connection,
        client: TelegramClient,
        chat_id: str,
        llm: LLM | None,
        sync_now: Callable[[], str],
        gmail_search: assistant.GmailSearch | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now().astimezone(),
    ) -> None:
        self.settings = settings
        self.conn = conn
        self.client = client
        self.chat_id = str(chat_id)
        self.llm = llm
        self.sync_now = sync_now
        self.gmail_search = gmail_search
        self.clock = clock
        self.history: list[dict[str, str]] = []

    def reply(self, html_text: str) -> None:
        self.client.send_message(self.chat_id, html_text)

    def handle_update(self, update: dict[str, Any]) -> None:
        """Serve the configured chat only; anything else is dropped without a reply."""
        msg = update.get("message")
        if not isinstance(msg, dict):
            return
        chat = msg.get("chat")
        if not isinstance(chat, dict) or str(chat.get("id")) != self.chat_id:
            log.warning("ignored message from unauthorized chat")
            return
        text = msg.get("text")
        if not isinstance(text, str) or not text.strip():
            return
        self.handle_text(text.strip())

    def handle_text(self, text: str) -> None:
        if text.startswith("/"):
            command = text.split()[0][1:].split("@")[0].lower()
            handler = {
                "start": self._help,
                "help": self._help,
                "digest": self._digest,
                "todo": self._todo,
                "sync": self._sync,
            }.get(command)
            if handler is not None:
                handler()
                return
            self.reply(f"Unknown command. {HELP}")
            return
        self._chat(text)

    def _help(self) -> None:
        self.reply(HELP)

    def _digest(self) -> str:
        notify.send_digest(self.conn, self.settings, self.client, self.chat_id, self.clock())
        return "digest sent"

    def _todo(self) -> None:
        self.reply(notify.todo_text(self.conn, self.clock()))

    def _sync(self) -> str:
        self.reply("Syncing…")
        result = self.sync_now()
        self.reply(escape(result))
        return result

    def _chat(self, text: str) -> None:
        if self.llm is None:
            self.reply(
                "The assistant is not available: set ANTHROPIC_API_KEY, or install Claude Code "
                "and log in (run `claude` once)."
            )
            return
        try:
            answer = assistant.ask(
                self.conn,
                self.llm,
                self.settings,
                text,
                history=self.history,
                actions={"sync_now": self.sync_now, "send_digest": self._digest},
                gmail_search=self.gmail_search,
            )
        except LLMError as exc:
            self.reply(f"Sorry, I could not answer: {escape(str(exc))}")
            return
        self.history += [
            {"role": "user", "content": text},
            {"role": "assistant", "content": answer},
        ]
        del self.history[: -assistant.MAX_HISTORY]
        self.reply(escape(answer))

    def process_updates(self, updates: list[dict[str, Any]]) -> int | None:
        """Handle each update (one failing never blocks the rest); return the next offset."""
        offset = None
        for upd in updates:
            uid = upd.get("update_id")
            if isinstance(uid, int):
                offset = uid + 1
            try:
                self.handle_update(upd)
            except TelegramError as exc:
                log.error("telegram error while handling update: %s", exc)
            except Exception:
                log.exception("error handling update")
        return offset
