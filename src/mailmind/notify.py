"""Alerts (with quiet hours) and the daily digest, built from the local database."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta
from email.utils import parseaddr
from typing import Protocol

from . import links, state
from .config import Settings, parse_clock, parse_quiet_hours
from .links import CLOSABLE_CATEGORIES
from .telegram import escape
from .triage import is_vip

DIGEST_SECTION_LIMIT = 10
DIGEST_KEY = "last_digest_date"
DIGEST_PROGRESS_KEY = "digest_progress"  # what today's scheduled digest has sent so far
DIGEST_RETRY_SECONDS = 60  # doubles with each failed attempt
DIGEST_MAX_RETRY_SECONDS = 3600

# Quick actions under each single-thread message: code -> (button label, handler).
# Add a handler and a row in ACTIONS to offer another button.
CALLBACK_PREFIX = "a"


def _act_done(conn: sqlite3.Connection, settings: Settings, mail_id: str, now: datetime) -> str:
    return "Thread not found" if "error" in state.mark_done(conn, mail_id) else "✓ Done"


def _act_remind(conn: sqlite3.Connection, settings: Settings, mail_id: str, now: datetime) -> str:
    if links.settled_of(conn, [mail_id]):
        return "Already closed automatically: reopen it first"
    # a closed item is never reminded about: say so instead of snoozing it
    row = conn.execute(
        "SELECT done FROM threads WHERE id = ?", (links.canonical_of(conn, mail_id),)
    ).fetchone()
    if row is not None and row["done"]:
        return "Already closed, no reminder set"
    hours = settings.remind_later_hours
    res = state.snooze(conn, mail_id, (now + timedelta(hours=hours)).isoformat())
    return "Thread not found" if "error" in res else f"⏰ Reminded in {hours:g}h"


UNDO_CODE = "u"


def _act_undo(conn: sqlite3.Connection, settings: Settings, mail_id: str, now: datetime) -> str:
    """Undo an auto-close: the same reopen as the assistant's reopen_thread tool."""
    row = conn.execute("SELECT subject FROM threads WHERE id = ?", (mail_id,)).fetchone()
    if row is None or "error" in state.reopen(conn, mail_id):
        return "Thread not found"
    return f"↩ Reopened: {' '.join((row['subject'] or '(no subject)').split())}"


ACTIONS: dict[str, tuple[str, Callable[[sqlite3.Connection, Settings, str, datetime], str]]] = {
    "d": ("✓ Done", _act_done),
    "r": ("⏰ Remind later", _act_remind),
    UNDO_CODE: ("↩ Undo", _act_undo),
}


def action_keyboard(chat_thread_id: int) -> dict:
    """Inline keyboard for a chat thread; callback data 'a:<code>:<chat thread id>' is short."""
    return {
        "inline_keyboard": [
            [
                {"text": label, "callback_data": f"{CALLBACK_PREFIX}:{code}:{chat_thread_id}"}
                for code, (label, _) in ACTIONS.items()
                if code != UNDO_CODE
            ]
        ]
    }


def undo_keyboard(chat_thread_id: int, count: int) -> dict:
    """One Undo button per close; 'a:u:<chat thread id>[:<index of the close>]'."""
    label = ACTIONS[UNDO_CODE][0]
    base = f"{CALLBACK_PREFIX}:{UNDO_CODE}:{chat_thread_id}"
    if count == 1:
        return {"inline_keyboard": [[{"text": label, "callback_data": base}]]}
    return {
        "inline_keyboard": [
            [{"text": f"{label} {i + 1}", "callback_data": f"{base}:{i}"}] for i in range(count)
        ]
    }


class Sender(Protocol):
    def send_message(
        self, chat_id: int | str, html_text: str, *, reply_markup: dict | None = None
    ) -> list[int] | None: ...


def in_quiet_hours(spec: str | None, now: datetime) -> bool:
    """True if local time `now` falls in 'HH:MM-HH:MM' (the window may wrap midnight)."""
    if not spec:
        return False
    start, end = parse_quiet_hours(spec)
    t = now.time().replace(second=0, microsecond=0)
    if start == end:
        return False
    if start < end:
        return start <= t < end
    return t >= start or t < end


def digest_due(digest_time: str, now: datetime, last_sent_date: str | None) -> bool:
    """Due once per local day, from `digest_time` on (also catches up after downtime)."""
    return now.time() >= parse_clock(digest_time) and last_sent_date != now.date().isoformat()


def _who(from_addr: str | None) -> str:
    name, addr = parseaddr(from_addr or "")
    return name or addr or "unknown sender"


def _item(r: sqlite3.Row, sender: str | None) -> str:
    lines = [f"<b>{escape(r['subject'] or '(no subject)')}</b>"]
    lines.append(f"{escape(_who(sender))} · P{r['priority']}")
    if r["summary"]:
        lines.append(escape(r["summary"]))
    if r["action"]:
        lines.append(f"Action: {escape(r['action'])}")
    return "\n".join(lines)


def _eligible(
    conn: sqlite3.Connection, settings: Settings, held: bool, now: int | None = None
) -> list[tuple[sqlite3.Row, str | None]]:
    clause, params = state.open_clause(now)
    # the mail that settled an auto-closed request is the confirmation: no alert of its own,
    # unless it also asks something; newer mail in that thread is alerted as usual
    # an ended snooze (open, so snoozed_until has passed) is a reminder, due until sent once
    rows = conn.execute(
        "SELECT t.* FROM threads t WHERE t.triaged_at IS NOT NULL "
        "AND (t.notified_at IS NULL OR t.notified_at < t.snoozed_until) "
        f"AND (t.category IN ({','.join('?' * len(CLOSABLE_CATEGORIES))}) "
        "OR NOT EXISTS (SELECT 1 FROM threads c WHERE c.auto_closed_by = t.id "
        "AND t.last_message_at <= c.auto_closed_by_last)) "
        f"AND t.alert_held = ? AND {clause} ORDER BY t.priority DESC, t.last_message_at DESC",
        [*CLOSABLE_CATEGORIES, int(held), *params],
    ).fetchall()
    vips = settings.vip_senders + state.sender_patterns(conn, "vip")
    noise = state.sender_patterns(conn, "noise")
    out = []
    for r in rows:
        sender = state.latest_sender(conn, r["id"])
        if is_vip(sender, noise):
            continue
        wanted = r["snoozed_until"] is not None  # the owner asked for this reminder
        if wanted or (r["priority"] or 0) >= settings.notify_min_priority or is_vip(sender, vips):
            out.append((r, sender))
    return out


def select_alerts(
    conn: sqlite3.Connection, settings: Settings, now: int | None = None
) -> list[tuple[sqlite3.Row, str | None]]:
    """Threads to alert about: open, not held, and either not yet notified with priority >= min
    or a VIP sender, or with a snooze that ended since the last alert."""
    return _eligible(conn, settings, held=False, now=now)


def _mark_notified(conn: sqlite3.Connection, ids: list[str], ts: int) -> None:
    # snoozed linked members count as reminded too, so splitting the item later sends no repeat
    with conn:
        conn.executemany(
            "UPDATE threads SET notified_at = ? "
            "WHERE id = ? OR (canonical_id = ? AND snoozed_until IS NOT NULL)",
            [(ts, i, i) for i in ids],
        )


def _new_chat_thread(conn: sqlite3.Connection, kind: str, context: dict, ts: int) -> int:
    """Record a chat thread, so a reply to any of its messages routes to it."""
    with conn:
        cur = conn.execute(
            "INSERT INTO chat_threads (kind, context_json, history_json, created_at, "
            "last_active_at) VALUES (?, ?, '[]', ?, ?)",
            (kind, json.dumps(context), ts, ts),
        )
    return int(cur.lastrowid or 0)


def _record_messages(conn: sqlite3.Connection, chat_thread_id: int, message_ids: list[int]) -> None:
    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO chat_messages (message_id, thread_id) VALUES (?, ?)",
            [(m, chat_thread_id) for m in message_ids if isinstance(m, int)],
        )


def _send_thread(
    conn: sqlite3.Connection,
    client: Sender,
    chat_id: str,
    text: str,
    kind: str,
    rows: list[sqlite3.Row],
    ts: int,
) -> None:
    """Send one message that opens its own chat thread about `rows` (mail threads).

    A message about a single mail thread carries the quick-action buttons.
    """
    if len(rows) == 1:
        context: dict = {"mail_thread_id": rows[0]["id"], "subject": rows[0]["subject"] or ""}
    else:
        context = {"mail_thread_ids": [r["id"] for r in rows]}
    chat_thread_id = _new_chat_thread(conn, kind, context, ts)
    if len(rows) == 1:
        ids = client.send_message(chat_id, text, reply_markup=action_keyboard(chat_thread_id))
    else:
        ids = client.send_message(chat_id, text)
    _record_messages(conn, chat_thread_id, list(ids or []))


def send_alerts(
    conn: sqlite3.Connection, settings: Settings, client: Sender, chat_id: str, now: datetime
) -> int:
    """Alert once per thread (and once more after each snooze), each as its own chat thread.
    Quiet hours hold alerts for the digest.

    At most [notify] max_alerts_per_run get their own message; the rest share one combined
    message (one chat thread). Returns the number of threads notified. A thread is marked
    notified only after its message was sent, so a failed send is retried on the next pass.
    """
    ts = int(now.timestamp())
    pending = select_alerts(conn, settings, ts)
    if not pending:
        return 0
    if in_quiet_hours(settings.quiet_hours, now):
        with conn:
            conn.executemany(
                "UPDATE threads SET alert_held = 1 WHERE id = ?", [(r["id"],) for r, _ in pending]
            )
        return 0
    limit = settings.notify_max_alerts_per_run
    for r, sender in pending[:limit]:
        _send_thread(conn, client, chat_id, f"🔔 {_item(r, sender)}", "alert", [r], ts)
        _mark_notified(conn, [r["id"]], ts)
    rest = pending[limit:]
    if rest:
        body = "\n\n".join(_item(r, s) for r, s in rest)
        text = f"🔔 <b>{len(rest)} more important threads</b>\n\n{body}"
        _send_thread(conn, client, chat_id, text, "alert", [r for r, _ in rest], ts)
        _mark_notified(conn, [r["id"] for r, _ in rest], ts)
    return len(pending)


def pending_closes(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Auto-closed threads not announced yet, oldest close first."""
    return conn.execute(
        "SELECT * FROM threads WHERE auto_closed_by IS NOT NULL "
        "AND auto_close_notified_at IS NULL ORDER BY auto_closed_at, id"
    ).fetchall()


def _close_line(conn: sqlite3.Connection, r: sqlite3.Row) -> str:
    who = escape(_who(state.latest_sender(conn, r["id"])))
    lines = [f"<b>{escape(r['subject'] or '(no subject)')}</b>", f"Asked by {who}"]
    if r["auto_close_reason"]:
        lines.append(f"Why: {escape(r['auto_close_reason'])}")
    return "\n".join(lines)


def _send_closes(
    conn: sqlite3.Connection,
    client: Sender,
    chat_id: str,
    rows: list[sqlite3.Row],
    title: str,
    ts: int,
) -> None:
    """One message for all `rows` (its own chat thread of kind 'auto-close'), one Undo each.

    Marks the closes announced only after the send succeeded."""
    if len(rows) == 1:
        head = f"✅ <b>{title}</b>\n"
    else:
        head = f"✅ <b>{title} ({len(rows)})</b>\n\n"
    text = head + "\n\n".join(_close_line(conn, r) for r in rows)
    context: dict = {
        "mail_thread_ids": [r["id"] for r in rows],
        "auto_closed": [
            {"id": r["id"], "by": r["auto_closed_by"], "reason": r["auto_close_reason"]}
            for r in rows
        ],
    }
    if len(rows) == 1:
        context["mail_thread_id"] = rows[0]["id"]
        context["subject"] = rows[0]["subject"] or ""
    chat_thread_id = _new_chat_thread(conn, "auto-close", context, ts)
    ids = client.send_message(chat_id, text, reply_markup=undo_keyboard(chat_thread_id, len(rows)))
    _record_messages(conn, chat_thread_id, list(ids or []))
    with conn:
        conn.executemany(
            "UPDATE threads SET auto_close_notified_at = ? WHERE id = ?",
            [(ts, r["id"]) for r in rows],
        )


def send_closes(
    conn: sqlite3.Connection, settings: Settings, client: Sender, chat_id: str, now: datetime
) -> int:
    """Announce new auto-closes right away in one short message with an Undo button each.

    Quiet hours hold them for the digest. Returns the number announced."""
    rows = pending_closes(conn)
    if not rows or in_quiet_hours(settings.quiet_hours, now):
        return 0
    _send_closes(conn, client, chat_id, rows, "Closed", int(now.timestamp()))
    return len(rows)


def _open_items(conn: sqlite3.Connection, col: str, now: int) -> list[sqlite3.Row]:
    clause, params = state.open_clause(now)
    return conn.execute(
        f"SELECT t.* FROM threads t WHERE t.{col} = 1 AND {clause} "
        "ORDER BY t.priority DESC, t.last_message_at DESC",
        params,
    ).fetchall()


def _section(
    conn: sqlite3.Connection, title: str, rows: list[sqlite3.Row], limit: int = DIGEST_SECTION_LIMIT
) -> list[str]:
    if not rows:
        return []
    out = [f"<b>{title} ({len(rows)})</b>"]
    for r in rows[:limit]:
        item = _item(r, state.latest_sender(conn, r["id"]))
        out.append("• " + item.replace("\n", "\n   "))
    if len(rows) > limit:
        out.append(f"…and {len(rows) - limit} more")
    return out + [""]


def _closed_section(conn: sqlite3.Connection) -> list[str]:
    rows = pending_closes(conn)
    if not rows:
        return []
    out = [f"<b>Closed automatically ({len(rows)})</b>"]
    for r in rows:
        why = f" — {escape(r['auto_close_reason'])}" if r["auto_close_reason"] else ""
        out.append(f"• {escape(r['subject'] or '(no subject)')}{why}")
    return out + [""]


def todo_text(conn: sqlite3.Connection, now: datetime) -> str:
    ts = int(now.timestamp())
    reply, action = _open_items(conn, "needs_reply", ts), _open_items(conn, "needs_action", ts)
    lines = _section(conn, "Needs reply", reply) + _section(conn, "Needs action", action)
    return "\n".join(lines).strip() or "Nothing open. 🎉"


def _collect_digest(
    conn: sqlite3.Connection, settings: Settings, now: datetime
) -> tuple[str, list[tuple[str, list[sqlite3.Row]]], list[str]]:
    """What a digest shows, for both its forms: the header, (title, threads) per section and the
    ids of held alerts included."""
    ts = int(now.timestamp())
    reply, action = _open_items(conn, "needs_reply", ts), _open_items(conn, "needs_action", ts)
    held = [r for r, _ in _eligible(conn, settings, held=True, now=ts)]
    clause, params = state.open_clause(ts)
    fyi = conn.execute(
        f"SELECT t.* FROM threads t WHERE t.category = 'fyi' AND t.priority >= 3 AND {clause} "
        "AND t.triaged_at >= ? ORDER BY t.priority DESC, t.last_message_at DESC",
        [*params, ts - 86400],
    ).fetchall()
    untriaged = conn.execute(
        "SELECT COUNT(*) FROM threads t WHERE t.triaged_at IS NULL"
    ).fetchone()[0]
    header = (
        f"☀️ <b>Daily digest · {now.strftime('%Y-%m-%d')}</b>\n"
        f"{len(reply)} to reply · {len(action)} to act on · {len(fyi)} notable FYI · "
        f"{untriaged} not triaged yet"
    )
    sections = [
        ("Held during quiet hours", held),
        ("Needs reply", reply),
        ("Needs action", action),
        ("Notable FYI", fyi),
    ]
    return header, sections, [r["id"] for r in held]


def build_digest(
    conn: sqlite3.Connection, settings: Settings, now: datetime
) -> tuple[str, list[str]]:
    """Return (html, ids of held alerts included, to be marked notified once sent)."""
    header, sections, held_ids = _collect_digest(conn, settings, now)
    lines = [header, ""]
    for title, rows in sections:
        lines += _section(conn, title, rows)
    lines += _closed_section(conn)
    return "\n".join(lines).strip(), held_ids


def _set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    with conn:
        conn.execute(
            "INSERT INTO sync_state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def _digest_progress(conn: sqlite3.Connection, day: str) -> dict:
    """The saved progress of the scheduled digest of `day`, or a fresh one."""
    row = conn.execute(
        "SELECT value FROM sync_state WHERE key = ?", (DIGEST_PROGRESS_KEY,)
    ).fetchone()
    saved = json.loads(row["value"]) if row else {}
    if saved.get("date") == day:
        return saved
    return {"date": day, "header": False, "sent": [], "failures": 0, "retry_at": 0}


def send_digest(
    conn: sqlite3.Connection,
    settings: Settings,
    client: Sender,
    chat_id: str,
    now: datetime,
    scheduled: bool = False,
) -> None:
    """Send the digest as a header plus one chat thread per item; held alerts count as notified.

    Items beyond [digest] max_items go into one final "N more" message (one chat thread).
    `scheduled` records the day, and saves each sent message so that a retry after a failure
    sends only what is still missing.
    """
    ts = int(now.timestamp())
    header, sections, held_ids = _collect_digest(conn, settings, now)
    unique: dict[str, tuple[str, sqlite3.Row]] = {}  # a thread is sent once, in its first section
    for label, rows in sections:
        for r in rows:
            unique.setdefault(r["id"], (label, r))
    day = now.date().isoformat()
    # an on-demand digest starts fresh and saves nothing
    progress = _digest_progress(conn, day if scheduled else "")

    def save() -> None:
        if scheduled:
            _set_state(conn, DIGEST_PROGRESS_KEY, json.dumps(progress))

    def send_item(text: str, rows: list[sqlite3.Row]) -> None:
        _send_thread(conn, client, chat_id, text, "digest-item", rows, ts)
        ids = [r["id"] for r in rows]
        _mark_notified(conn, [i for i in ids if i in held_ids], ts)
        progress["sent"] += ids
        save()

    if not progress["header"]:
        client.send_message(chat_id, header)
        progress["header"] = True
        save()
    limit = max(0, settings.digest_max_items - len(progress["sent"]))
    done = set(progress["sent"])
    items = [(label, r) for label, r in unique.values() if r["id"] not in done]
    for label, r in items[:limit]:
        send_item(f"<i>{label}</i>\n{_item(r, state.latest_sender(conn, r['id']))}", [r])
    rest = [r for _, r in items[limit:]]
    if rest:
        lines = [f"<b>{len(rest)} more</b>"]
        lines += [f"• {escape(r['subject'] or '(no subject)')}" for r in rest]
        send_item("\n".join(lines), rest)
    closes = pending_closes(conn)
    if closes:
        _send_closes(conn, client, chat_id, closes, "Closed automatically", ts)
    if scheduled:
        _set_state(conn, DIGEST_KEY, day)


def send_digest_if_due(
    conn: sqlite3.Connection, settings: Settings, client: Sender, chat_id: str, now: datetime
) -> bool:
    """Send the daily digest if it is due. A failed send raises; later calls wait (backing off)
    and then send only the messages that did not get through."""
    row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (DIGEST_KEY,)).fetchone()
    if not digest_due(settings.digest_time, now, row["value"] if row else None):
        return False
    day = now.date().isoformat()
    if now.timestamp() < _digest_progress(conn, day)["retry_at"]:
        return False
    try:
        send_digest(conn, settings, client, chat_id, now, scheduled=True)
    except Exception:
        progress = _digest_progress(conn, day)  # includes what did get through
        delay = min(DIGEST_RETRY_SECONDS * 2 ** progress["failures"], DIGEST_MAX_RETRY_SECONDS)
        progress["failures"] += 1
        progress["retry_at"] = now.timestamp() + delay
        _set_state(conn, DIGEST_PROGRESS_KEY, json.dumps(progress))
        raise
    return True
