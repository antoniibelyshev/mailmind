"""Backfill and incremental history sync from Gmail into SQLite."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .gmail import GmailClient, HistoryExpired
from .mime import parse_message

HISTORY_KEY = "history_id"
CONTENT_FIELDS = ("from_addr", "to_addrs", "cc_addrs", "subject", "body_text", "label_ids")
COLUMNS = (
    "id",
    "thread_id",
    "from_addr",
    "to_addrs",
    "cc_addrs",
    "date",
    "subject",
    "snippet",
    "body_text",
    "label_ids",
    "internal_date",
)


@dataclass
class SyncResult:
    mode: str  # "backfill" | "incremental" | "fallback"
    fetched: int = 0
    changed_threads: int = 0
    deleted: int = 0


def get_history_id(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (HISTORY_KEY,)).fetchone()
    return row["value"] if row else None


def _set_history_id(conn: sqlite3.Connection, value: str) -> None:
    conn.execute(
        "INSERT INTO sync_state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (HISTORY_KEY, value),
    )


def upsert_message(conn: sqlite3.Connection, rec: dict) -> bool:
    """Insert/update a message and its thread. Returns True if content changed."""
    old = conn.execute("SELECT * FROM messages WHERE id = ?", (rec["id"],)).fetchone()
    changed = old is None or any(old[f] != rec[f] for f in CONTENT_FIELDS)
    conn.execute(
        "INSERT OR IGNORE INTO threads (id, subject, last_message_at) VALUES (?, ?, ?)",
        (rec["thread_id"], rec["subject"], rec["internal_date"]),
    )
    cols = ", ".join(COLUMNS)
    marks = ", ".join("?" for _ in COLUMNS)
    updates = ", ".join(f"{c} = excluded.{c}" for c in COLUMNS if c != "id")
    conn.execute(
        f"INSERT INTO messages ({cols}) VALUES ({marks}) ON CONFLICT(id) DO UPDATE SET {updates}",
        [rec[c] for c in COLUMNS],
    )
    latest = conn.execute(
        "SELECT subject, internal_date FROM messages WHERE thread_id = ? "
        "ORDER BY internal_date DESC LIMIT 1",
        (rec["thread_id"],),
    ).fetchone()
    conn.execute(
        "UPDATE threads SET subject = ?, last_message_at = ? WHERE id = ?",
        (latest["subject"], latest["internal_date"], rec["thread_id"]),
    )
    if changed:  # let triage pick the thread up again
        conn.execute("UPDATE threads SET triaged_at = NULL WHERE id = ?", (rec["thread_id"],))
    return changed


def _fetch_and_store(conn: sqlite3.Connection, client: GmailClient, ids) -> tuple[int, set[str]]:
    fetched = 0
    threads: set[str] = set()
    for mid in ids:
        msg = client.get_message(mid)
        if msg is None:
            continue
        fetched += 1
        rec = parse_message(msg)
        with conn:
            if upsert_message(conn, rec):
                threads.add(rec["thread_id"])
    return fetched, threads


def _delete_messages(conn: sqlite3.Connection, ids: set[str]) -> int:
    count = 0
    for mid in ids:
        with conn:
            row = conn.execute("SELECT thread_id FROM messages WHERE id = ?", (mid,)).fetchone()
            if row is None:
                continue
            conn.execute("DELETE FROM messages WHERE id = ?", (mid,))
            conn.execute(
                "DELETE FROM threads WHERE id = ? "
                "AND NOT EXISTS (SELECT 1 FROM messages WHERE thread_id = ?)",
                (row["thread_id"], row["thread_id"]),
            )
            count += 1
    return count


def _relist(conn, client: GmailClient, backfill_days: int, mode: str) -> SyncResult:
    # Capture the history id first so mail arriving during the listing is not missed.
    history_id = client.profile_history_id()
    query = f"newer_than:{backfill_days}d"
    fetched, threads = _fetch_and_store(conn, client, client.list_message_ids(query))
    with conn:
        _set_history_id(conn, history_id)
    return SyncResult(mode, fetched, len(threads))


def run_sync(conn: sqlite3.Connection, client: GmailClient, backfill_days: int = 30) -> SyncResult:
    start = get_history_id(conn)
    if start is None:
        return _relist(conn, client, backfill_days, "backfill")
    try:
        changed, deleted, latest = client.list_history(start)
    except HistoryExpired:
        return _relist(conn, client, backfill_days, "fallback")
    fetched, threads = _fetch_and_store(conn, client, sorted(changed))
    removed = _delete_messages(conn, deleted)
    with conn:
        _set_history_id(conn, latest)
    return SyncResult("incremental", fetched, len(threads), removed)
