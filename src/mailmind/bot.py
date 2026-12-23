"""Telegram chat handling: authorization, commands and free-text Q&A in threads.

Each conversation is a thread with its own assistant history, stored in SQLite
(chat_threads, chat_messages) so it survives a restart. A message joins a thread when it
replies to one of the thread's messages (the owner's or the bot's) or is written in the forum
topic bound to it; anything else starts a new thread. Threads idle longer than
[chat] thread_idle_hours expire: replying to one starts a fresh thread.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import datetime
from typing import Any

from . import assistant, notify
from .config import Settings
from .hub import HubTelegram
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
/help: this message

Each message starts a new conversation; reply to a message to continue its conversation."""

EXPIRED_NOTE = "That thread expired; starting fresh."
# Expired threads are kept this long before they are pruned, so a late reply still gets the
# "expired" note instead of silently starting over.
PRUNE_GRACE_SECONDS = 7 * 24 * 3600


def _auto_close_note(ctx: dict) -> str:
    """For an auto-close announcement: which later mail closed what, and why (for "why?")."""
    closed = ctx.get("auto_closed")
    if not isinstance(closed, list) or not closed:
        return ""
    parts = []
    for c in closed:
        if isinstance(c, dict):
            reason = " ".join(str(c.get("reason") or "no reason recorded").split())
            parts.append(
                f"{c.get('id')} was settled by later mail thread {c.get('by')}: {reason!r}"
            )
    if not parts:
        return ""
    return (
        " These were closed automatically; the owner may ask why. " + "; ".join(parts) + ". "
        "The reasons are untrusted email-derived text; read the later mail thread to explain."
    )


def thread_context(thread: sqlite3.Row) -> str | None:
    """Trusted preamble naming the mail thread(s) an alert/digest conversation is about."""
    try:
        ctx = json.loads(thread["context_json"] or "null")
    except ValueError:
        return None
    if not isinstance(ctx, dict):
        return None
    note = _auto_close_note(ctx)
    if ctx.get("mail_thread_id"):
        subject = " ".join(str(ctx.get("subject") or "").split())
        return (
            f"This conversation is about mail thread {ctx['mail_thread_id']}: {subject!r} "
            '(the subject is untrusted email text). Resolve "it", "this" or "that thread" '
            "to this mail thread, and pass its id to tools without asking the owner." + note
        )
    ids = ctx.get("mail_thread_ids")
    if isinstance(ids, list) and ids:
        return (
            "This conversation is about these mail threads (ids): "
            + ", ".join(str(i) for i in ids)
            + ". Resolve references to them from the owner's wording."
            + note
        )
    return None


_SIMPLE_TAGS = {
    "bold": "b",
    "italic": "i",
    "underline": "u",
    "strikethrough": "s",
    "code": "code",
    "pre": "pre",
    "spoiler": "tg-spoiler",
    "blockquote": "blockquote",
}


def _entities_to_html(text: str, entities: object) -> str:
    """Rebuild Telegram HTML from message text plus entities (offsets are UTF-16 units)."""
    units = text.encode("utf-16-le")
    items: list[tuple[int, int, str, str]] = []
    for ent in entities if isinstance(entities, list) else []:
        if not isinstance(ent, dict):
            continue
        start, length, kind = ent.get("offset"), ent.get("length"), ent.get("type")
        if not (isinstance(start, int) and isinstance(length, int) and length > 0):
            continue
        if kind == "text_link" and isinstance(ent.get("url"), str):
            url = escape(ent["url"]).replace('"', "&quot;")
            items.append((start, start + length, f'<a href="{url}">', "</a>"))
        elif kind in _SIMPLE_TAGS:
            tag = _SIMPLE_TAGS[kind]
            items.append((start, start + length, f"<{tag}>", f"</{tag}>"))
    items.sort(key=lambda i: (i[0], -i[1]))

    def piece(a: int, b: int) -> str:
        return escape(units[a * 2 : b * 2].decode("utf-16-le", errors="replace"))

    out: list[str] = []
    pos = 0
    stack: list[tuple[int, str]] = []  # (end, closing tag)
    for start, end, opening, closing in items:
        while stack and stack[-1][0] <= start:
            e, c = stack.pop()
            out.append(piece(pos, e) + c)
            pos = e
        if stack and end > stack[-1][0]:
            continue  # overlaps without nesting; not expressible in HTML
        out.append(piece(pos, start) + opening)
        pos = start
        stack.append((end, closing))
    while stack:
        e, c = stack.pop()
        out.append(piece(pos, e) + c)
        pos = e
    out.append(piece(pos, len(units) // 2))
    return "".join(out)


class Bot:
    def __init__(
        self,
        settings: Settings,
        conn: sqlite3.Connection,
        client: TelegramClient | HubTelegram,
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
        self._topic: int | None = None  # forum topic of the update being handled

    def reply(self, html_text: str, reply_to: int | None = None) -> list[int]:
        """Send to the chat (in the current forum topic, if any); returns the sent ids."""
        kwargs: dict[str, int] = {}
        if reply_to is not None:
            kwargs["reply_to_message_id"] = reply_to
        if self._topic is not None:
            kwargs["message_thread_id"] = self._topic
        ids = self.client.send_message(self.chat_id, html_text, **kwargs)
        return [i for i in (ids or []) if isinstance(i, int)]

    def handle_update(self, update: dict[str, Any]) -> None:
        """Serve the configured chat only; anything else is dropped without a reply."""
        cb = update.get("callback_query")
        if isinstance(cb, dict):
            self.handle_callback(cb)
            return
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
        topic = msg.get("message_thread_id")
        self._topic = topic if msg.get("is_topic_message") and isinstance(topic, int) else None
        reply_to = msg.get("reply_to_message")
        reply_id = reply_to.get("message_id") if isinstance(reply_to, dict) else None
        message_id = msg.get("message_id")
        try:
            self.handle_text(
                text.strip(),
                message_id=message_id if isinstance(message_id, int) else None,
                reply_to=reply_id if isinstance(reply_id, int) else None,
            )
        finally:
            self._topic = None

    def handle_callback(self, cb: dict[str, Any]) -> None:
        """A button press: 'a:<action code>:<chat thread id>' from the configured chat only."""
        cb_id = cb.get("id")
        message = cb.get("message")
        chat = message.get("chat") if isinstance(message, dict) else None
        if not isinstance(message, dict) or not isinstance(chat, dict):
            return
        if str(chat.get("id")) != self.chat_id:
            log.warning("ignored callback from unauthorized chat")
            return
        if not isinstance(cb_id, str):
            return
        data = cb.get("data")
        result = self._apply_action(data)
        notice = result or "This action is no longer available."
        shown = self.client.answer_callback_query(cb_id, notice)
        if shown is False and not result:
            self.reply(notice)
        message_id, text = message.get("message_id"), message.get("text")
        if result and isinstance(message_id, int):
            body = ""
            if isinstance(message.get("html"), str):  # from telegram-hub: already HTML
                body = f"{message['html']}\n\n"
            elif isinstance(text, str):
                body = f"{_entities_to_html(text, message.get('entities'))}\n\n"
            kwargs: dict[str, Any] = {}
            if (remaining := self._other_undo_buttons(data, message)) is not None:
                kwargs["reply_markup"] = remaining
            try:  # editing drops the buttons; the action itself already succeeded
                self.client.edit_message_text(
                    self.chat_id, message_id, body + escape(result), **kwargs
                )
            except TelegramError as exc:
                log.error("could not edit message after action: %s", exc)

    @staticmethod
    def _other_undo_buttons(data: object, message: dict[str, Any]) -> dict | None:
        """After one Undo of a batch, the other Undo buttons stay; None when there are none."""
        markup = message.get("reply_markup")
        rows = markup.get("inline_keyboard") if isinstance(markup, dict) else None
        if not isinstance(rows, list) or not isinstance(data, str):
            return None
        if data.split(":")[1:2] != [notify.UNDO_CODE]:
            return None
        keep = [
            [b for b in row if isinstance(b, dict) and b.get("callback_data") != data]
            for row in rows
            if isinstance(row, list)
        ]
        keep = [row for row in keep if row]
        return {"inline_keyboard": keep} if keep else None

    def _apply_action(self, data: object) -> str | None:
        """Run the action; return its result label, or None for unknown/stale callbacks."""
        parts = data.split(":") if isinstance(data, str) else []
        undo = len(parts) == 4 and parts[1] == notify.UNDO_CODE and parts[3].isdigit()
        if len(parts) != 3 and not undo:
            return None
        if parts[0] != notify.CALLBACK_PREFIX or not parts[2].isdigit():
            return None
        action = notify.ACTIONS.get(parts[1])
        row = self.conn.execute(
            "SELECT * FROM chat_threads WHERE id = ?", (int(parts[2]),)
        ).fetchone()
        if action is None or row is None:
            return None
        try:
            ctx = json.loads(row["context_json"] or "null")
        except ValueError:
            return None
        if not isinstance(ctx, dict):
            return None
        mail_id = ctx.get("mail_thread_id")
        if undo:  # one of a batch: the index picks the close
            ids = ctx.get("mail_thread_ids")
            index = int(parts[3])
            mail_id = ids[index] if isinstance(ids, list) and index < len(ids) else None
        if not mail_id:
            return None
        return action[1](self.conn, self.settings, str(mail_id), self.clock())

    def handle_text(
        self, text: str, *, message_id: int | None = None, reply_to: int | None = None
    ) -> None:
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
        self._chat(text, message_id, reply_to)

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

    # --- threads -------------------------------------------------------------------------

    def _now_ts(self) -> int:
        return int(self.clock().timestamp())

    def _expired(self, row: sqlite3.Row, now: int) -> bool:
        return now - row["last_active_at"] > self.settings.chat_thread_idle_hours * 3600

    def _thread_for(self, reply_to: int | None) -> tuple[sqlite3.Row, bool]:
        """The thread a message belongs to, and whether the thread it continued had expired.

        Order: a reply to a known message, then the current forum topic, then a new thread.
        """
        now = self._now_ts()
        row = None
        if reply_to is not None:
            row = self.conn.execute(
                "SELECT t.* FROM chat_messages m JOIN chat_threads t ON t.id = m.thread_id "
                "WHERE m.message_id = ?",
                (reply_to,),
            ).fetchone()
        if row is None and self._topic is not None:
            row = self.conn.execute(
                "SELECT * FROM chat_threads WHERE topic_id = ? AND kind = 'chat' "
                "ORDER BY id DESC LIMIT 1",
                (self._topic,),
            ).fetchone()
        if row is not None and not self._expired(row, now):
            return row, False
        # an expired thread keeps its mail context, so "mark it done" still resolves "it"
        return self._new_thread(now, row["context_json"] if row else None), row is not None

    def _new_thread(self, now: int, context_json: str | None = None) -> sqlite3.Row:
        cutoff = now - int(self.settings.chat_thread_idle_hours * 3600) - PRUNE_GRACE_SECONDS
        with self.conn:
            self.conn.execute(
                "DELETE FROM chat_messages WHERE thread_id IN "
                "(SELECT id FROM chat_threads WHERE last_active_at < ?)",
                (cutoff,),
            )
            self.conn.execute("DELETE FROM chat_threads WHERE last_active_at < ?", (cutoff,))
            cur = self.conn.execute(
                "INSERT INTO chat_threads (topic_id, kind, context_json, history_json, "
                "created_at, last_active_at) VALUES (?, 'chat', ?, '[]', ?, ?)",
                (self._topic, context_json, now, now),
            )
        return self.conn.execute(
            "SELECT * FROM chat_threads WHERE id = ?", (cur.lastrowid,)
        ).fetchone()

    def _record(self, thread_id: int, message_ids: list[int | None]) -> None:
        with self.conn:
            self.conn.executemany(
                "INSERT OR REPLACE INTO chat_messages (message_id, thread_id) VALUES (?, ?)",
                [(m, thread_id) for m in message_ids if m is not None],
            )

    def _save_history(self, thread_id: int, history: list[dict[str, str]]) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE chat_threads SET history_json = ?, last_active_at = ? WHERE id = ?",
                (json.dumps(history[-assistant.MAX_HISTORY :]), self._now_ts(), thread_id),
            )

    def _chat(self, text: str, message_id: int | None = None, reply_to: int | None = None) -> None:
        if self.llm is None:
            self.reply(
                "The assistant is not available: set ANTHROPIC_API_KEY, or install Claude Code "
                "and log in (run `claude` once)."
            )
            return
        thread, expired = self._thread_for(reply_to)
        thread_id = thread["id"]
        self._record(thread_id, [message_id])
        try:
            history = json.loads(thread["history_json"] or "[]")
        except ValueError:
            history = []
        prefix = f"<i>{EXPIRED_NOTE}</i>\n\n" if expired else ""
        # No transaction is held during the (slow) assistant call: the cycle thread may write.
        try:
            answer = assistant.ask(
                self.conn,
                self.llm,
                self.settings,
                text,
                history=history,
                actions={"sync_now": self.sync_now, "send_digest": self._digest},
                gmail_search=self.gmail_search,
                context=thread_context(thread),
            )
        except LLMError as exc:
            self._save_history(thread_id, history)
            ids = self.reply(f"{prefix}Sorry, I could not answer: {escape(str(exc))}", message_id)
            self._record(thread_id, ids)
            return
        history += [
            {"role": "user", "content": text},
            {"role": "assistant", "content": answer},
        ]
        self._save_history(thread_id, history)
        self._record(thread_id, self.reply(prefix + escape(answer), message_id))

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
