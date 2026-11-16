"""Local-only state changes (done, snooze, sender rules). Gmail is never modified."""

from __future__ import annotations

import re
import sqlite3
import time
from datetime import UTC, datetime
from typing import Any

from .links import members_of
from .triage import is_vip

RULES = ("vip", "noise")


def open_clause(now: int | None = None) -> tuple[str, list[int]]:
    """SQL (alias `t`) selecting open items: threads that are neither done nor snoozed, and
    not merged into a linked item (`canonical_id` set: the item's canonical thread stands
    for them)."""
    now = int(time.time()) if now is None else now
    return (
        "(t.canonical_id IS NULL AND t.done = 0 AND "
        "(t.snoozed_until IS NULL OR t.snoozed_until <= ?))",
        [now],
    )


def latest_sender(conn: sqlite3.Connection, thread_id: str) -> str | None:
    row = conn.execute(
        "SELECT from_addr FROM messages WHERE thread_id=? ORDER BY internal_date DESC LIMIT 1",
        (thread_id,),
    ).fetchone()
    return row["from_addr"] if row else None


def sender_patterns(conn: sqlite3.Connection, rule: str) -> tuple[str, ...]:
    rows = conn.execute("SELECT pattern FROM sender_rules WHERE rule = ?", (rule,))
    return tuple(r["pattern"] for r in rows)


def _thread_exists(conn: sqlite3.Connection, thread_id: str) -> bool:
    return conn.execute("SELECT 1 FROM threads WHERE id = ?", (thread_id,)).fetchone() is not None


def mark_done(conn: sqlite3.Connection, thread_id: str, done: bool = True) -> dict[str, Any]:
    if not _thread_exists(conn, thread_id):
        return {"error": f"no thread with id {thread_id!r}"}
    members = members_of(conn, thread_id)  # a linked item: done applies to all its threads
    with conn:
        conn.executemany(
            "UPDATE threads SET done = ?, snoozed_until = NULL WHERE id = ?",
            [(int(done), m) for m in members],
        )
    out: dict[str, Any] = {"ok": True, "id": thread_id, "done": done}
    if len(members) > 1:
        out["linked_threads"] = members
    return out


def _parse_until(value: str) -> int:
    try:
        dt = datetime.fromisoformat(str(value).strip())
    except ValueError:
        raise ValueError("until must be an ISO date like 2026-01-31") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


def snooze(conn: sqlite3.Connection, thread_id: str, until: str) -> dict[str, Any]:
    if not _thread_exists(conn, thread_id):
        return {"error": f"no thread with id {thread_id!r}"}
    ts = _parse_until(until)
    if ts <= time.time():
        return {"error": "until must be in the future"}
    members = members_of(conn, thread_id)  # a linked item: snooze applies to all its threads
    with conn:
        conn.executemany(
            "UPDATE threads SET snoozed_until = ? WHERE id = ?", [(ts, m) for m in members]
        )
    return {
        "ok": True,
        "id": thread_id,
        "snoozed_until": datetime.fromtimestamp(ts, UTC).isoformat(),
    }


def normalize_pattern(sender: str) -> str:
    """'Bob <Bob@Acme.com>' -> 'bob@acme.com'; '@acme.com' / 'acme.com' -> '@acme.com'."""
    m = re.search(r"[\w.+'-]+@[\w.-]+", sender or "")
    if m:
        pat = m.group(0).lower()
        return pat if not pat.startswith("@") else pat
    dom = (sender or "").strip().lower().lstrip("@")
    if re.fullmatch(r"[\w-]+(\.[\w-]+)+", dom):
        return "@" + dom
    raise ValueError("sender must be an email address or a domain like example.com")


def set_sender_rule(conn: sqlite3.Connection, sender: str, rule: str) -> dict[str, Any]:
    """rule: 'vip', 'noise', or 'clear' (remove any rule). Noise also demotes existing threads."""
    if rule not in (*RULES, "clear"):
        raise ValueError("rule must be vip, noise or clear")
    pattern = normalize_pattern(sender)
    affected = 0
    with conn:
        if rule == "clear":
            conn.execute("DELETE FROM sender_rules WHERE pattern = ?", (pattern,))
        else:
            conn.execute(
                "INSERT INTO sender_rules (pattern, rule, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(pattern) DO UPDATE SET rule = excluded.rule",
                (pattern, rule, int(time.time())),
            )
        if rule == "noise":
            for t in conn.execute("SELECT id FROM threads").fetchall():
                if is_vip(latest_sender(conn, t["id"]), (pattern,)):
                    conn.execute(
                        "UPDATE threads SET category='noise', priority=1, needs_reply=0, "
                        "needs_action=0, action=NULL WHERE id = ?",
                        (t["id"],),
                    )
                    affected += 1
    return {"ok": True, "pattern": pattern, "rule": rule, "existing_threads_updated": affected}
