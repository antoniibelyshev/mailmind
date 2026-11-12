"""Alerts (with quiet hours) and the daily digest, built from the local database."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from email.utils import parseaddr
from typing import Protocol

from . import state
from .config import Settings, parse_clock, parse_quiet_hours
from .telegram import escape
from .triage import is_vip

BATCH_THRESHOLD = 5  # more eligible threads than this are sent as one batched message
DIGEST_SECTION_LIMIT = 10
DIGEST_KEY = "last_digest_date"


class Sender(Protocol):
    def send_message(self, chat_id: int | str, html_text: str) -> None: ...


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
    rows = conn.execute(
        "SELECT t.* FROM threads t WHERE t.triaged_at IS NOT NULL AND t.notified_at IS NULL "
        f"AND t.alert_held = ? AND {clause} ORDER BY t.priority DESC, t.last_message_at DESC",
        [int(held), *params],
    ).fetchall()
    vips = settings.vip_senders + state.sender_patterns(conn, "vip")
    noise = state.sender_patterns(conn, "noise")
    out = []
    for r in rows:
        sender = state.latest_sender(conn, r["id"])
        if is_vip(sender, noise):
            continue
        if (r["priority"] or 0) >= settings.notify_min_priority or is_vip(sender, vips):
            out.append((r, sender))
    return out


def select_alerts(
    conn: sqlite3.Connection, settings: Settings, now: int | None = None
) -> list[tuple[sqlite3.Row, str | None]]:
    """Threads to alert about: priority >= min or VIP sender, open, not yet notified/held."""
    return _eligible(conn, settings, held=False, now=now)


def _mark_notified(conn: sqlite3.Connection, ids: list[str], ts: int) -> None:
    with conn:
        conn.executemany("UPDATE threads SET notified_at = ? WHERE id = ?", [(ts, i) for i in ids])


def send_alerts(
    conn: sqlite3.Connection, settings: Settings, client: Sender, chat_id: str, now: datetime
) -> int:
    """Alert once per thread (batched if many). Quiet hours hold alerts for the digest.

    Returns the number of threads notified. A thread is marked notified only after its
    message was sent, so a failed send is retried on the next pass.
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
    if len(pending) > BATCH_THRESHOLD:
        body = "\n\n".join(_item(r, s) for r, s in pending)
        client.send_message(chat_id, f"🔔 <b>{len(pending)} important threads</b>\n\n{body}")
        _mark_notified(conn, [r["id"] for r, _ in pending], ts)
        return len(pending)
    for r, sender in pending:
        client.send_message(chat_id, f"🔔 {_item(r, sender)}")
        _mark_notified(conn, [r["id"]], ts)
    return len(pending)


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


def todo_text(conn: sqlite3.Connection, now: datetime) -> str:
    ts = int(now.timestamp())
    reply, action = _open_items(conn, "needs_reply", ts), _open_items(conn, "needs_action", ts)
    lines = _section(conn, "Needs reply", reply) + _section(conn, "Needs action", action)
    return "\n".join(lines).strip() or "Nothing open. 🎉"


def build_digest(
    conn: sqlite3.Connection, settings: Settings, now: datetime
) -> tuple[str, list[str]]:
    """Return (html, ids of held alerts included, to be marked notified once sent)."""
    ts = int(now.timestamp())
    reply, action = _open_items(conn, "needs_reply", ts), _open_items(conn, "needs_action", ts)
    held = _eligible(conn, settings, held=True, now=ts)
    clause, params = state.open_clause(ts)
    fyi = conn.execute(
        f"SELECT t.* FROM threads t WHERE t.category = 'fyi' AND t.priority >= 3 AND {clause} "
        "AND t.triaged_at >= ? ORDER BY t.priority DESC, t.last_message_at DESC",
        [*params, ts - 86400],
    ).fetchall()
    untriaged = conn.execute(
        "SELECT COUNT(*) FROM threads t WHERE t.triaged_at IS NULL"
    ).fetchone()[0]
    lines = [
        f"☀️ <b>Daily digest · {now.strftime('%Y-%m-%d')}</b>",
        f"{len(reply)} to reply · {len(action)} to act on · {len(fyi)} notable FYI · "
        f"{untriaged} not triaged yet",
        "",
        *_section(conn, "Held during quiet hours", [r for r, _ in held]),
        *_section(conn, "Needs reply", reply),
        *_section(conn, "Needs action", action),
        *_section(conn, "Notable FYI", fyi),
    ]
    return "\n".join(lines).strip(), [r["id"] for r, _ in held]


def send_digest(
    conn: sqlite3.Connection,
    settings: Settings,
    client: Sender,
    chat_id: str,
    now: datetime,
    scheduled: bool = False,
) -> None:
    """Send the digest; held alerts it contained count as notified. `scheduled` records the day."""
    text, held_ids = build_digest(conn, settings, now)
    client.send_message(chat_id, text)
    _mark_notified(conn, held_ids, int(now.timestamp()))
    if scheduled:
        with conn:
            conn.execute(
                "INSERT INTO sync_state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (DIGEST_KEY, now.date().isoformat()),
            )


def send_digest_if_due(
    conn: sqlite3.Connection, settings: Settings, client: Sender, chat_id: str, now: datetime
) -> bool:
    row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (DIGEST_KEY,)).fetchone()
    if not digest_due(settings.digest_time, now, row["value"] if row else None):
        return False
    send_digest(conn, settings, client, chat_id, now, scheduled=True)
    return True
