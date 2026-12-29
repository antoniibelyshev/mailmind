"""Backfill and incremental history sync from Gmail into SQLite."""

from __future__ import annotations

import itertools
import sqlite3
import time
from dataclasses import dataclass

from .gmail import GmailClient, HistoryExpired
from .links import _seconds, store_header_labels, store_labels
from .mime import parse_message

HISTORY_KEY = "history_id"
CONTENT_FIELDS = (
    "from_addr",
    "to_addrs",
    "cc_addrs",
    "reply_to",
    "attachments",
    "subject",
    "body_text",
)  # not label_ids: reading, starring or archiving must not re-triage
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
    "reply_to",
    "attachments",
    "links",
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
    changed = old is None or any((old[f] or "") != (rec.get(f) or "") for f in CONTENT_FIELDS)
    conn.execute(
        "INSERT OR IGNORE INTO threads (id, subject, last_message_at) VALUES (?, ?, ?)",
        (rec["thread_id"], rec["subject"], rec["internal_date"]),
    )
    cols = ", ".join(COLUMNS)
    marks = ", ".join("?" for _ in COLUMNS)
    updates = ", ".join(f"{c} = excluded.{c}" for c in COLUMNS if c != "id")
    conn.execute(
        f"INSERT INTO messages ({cols}) VALUES ({marks}) ON CONFLICT(id) DO UPDATE SET {updates}",
        [rec.get(c) for c in COLUMNS],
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
    store_labels(
        conn,
        rec["id"],
        rec["thread_id"],
        rec.get("from_addr"),
        rec.get("reply_to"),
        rec.get("label_ids"),
    )
    if "rfc822_msgid" in rec:  # only records parsed from Gmail carry the reply headers
        store_header_labels(
            conn,
            rec["id"],
            rec["thread_id"],
            rec.get("rfc822_msgid"),
            rec.get("in_reply_to"),
            rec.get("references"),
        )
    if changed:  # let triage pick the thread up again
        conn.execute(
            "UPDATE threads SET triaged_at = NULL, keep_state = 0 WHERE id = ?", (rec["thread_id"],)
        )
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


def _apply_label_changes(
    conn: sqlite3.Connection,
    client: GmailClient,
    changes: dict[str, dict[str, bool]],
    backfill_days: int,
) -> tuple[int, set[str]]:
    """Update stored labels in place, keeping triage state. Messages not stored yet are
    fetched; in a known thread they keep its triage/alert state too (e.g. archiving a thread
    also relabels its messages older than the backfill window). In an unknown thread, trashed
    mail and mail older than the backfill window is not stored."""
    cutoff = time.time() - backfill_days * 86400
    fetched = 0
    threads: set[str] = set()
    for mid, delta in sorted(changes.items()):
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (mid,)).fetchone()
        if row is not None:
            old = set(filter(None, (row["label_ids"] or "").split(",")))
            new = {x for x in old | set(delta) if delta.get(x, True)}
            label_ids = ",".join(sorted(new))
            with conn:
                conn.execute("UPDATE messages SET label_ids = ? WHERE id = ?", (label_ids, mid))
                if ("SENT" in old) != ("SENT" in new):  # own mail carries no sender labels
                    store_labels(
                        conn, mid, row["thread_id"], row["from_addr"], row["reply_to"], label_ids
                    )
            continue
        msg = client.get_message(mid)
        if msg is None:
            continue
        fetched += 1
        rec = parse_message(msg)
        tid = rec["thread_id"]
        with conn:
            prior = conn.execute(
                "SELECT triaged_at, notified_at, keep_state FROM threads WHERE id = ?", (tid,)
            ).fetchone()
            if prior is None and (
                "TRASH" in rec["label_ids"].split(",") or _seconds(rec["internal_date"]) < cutoff
            ):
                continue
            upsert_message(conn, rec)
            if prior is None:
                threads.add(tid)
            else:
                conn.execute(
                    "UPDATE threads SET triaged_at = ?, notified_at = ?, keep_state = ? "
                    "WHERE id = ?",
                    (*prior, tid),
                )
    return fetched, threads


def _delete_messages(conn: sqlite3.Connection, ids: set[str]) -> int:
    count = 0
    for mid in ids:
        with conn:
            row = conn.execute("SELECT thread_id FROM messages WHERE id = ?", (mid,)).fetchone()
            if row is None:
                continue
            conn.execute("DELETE FROM messages WHERE id = ?", (mid,))
            conn.execute("DELETE FROM message_labels WHERE message_id = ?", (mid,))
            conn.execute(
                "DELETE FROM threads WHERE id = ? "
                "AND NOT EXISTS (SELECT 1 FROM messages WHERE thread_id = ?)",
                (row["thread_id"], row["thread_id"]),
            )
            # a linked item whose canonical thread vanished: its members are regrouped/retriaged
            conn.execute(
                "UPDATE threads SET canonical_id = NULL, triaged_at = NULL WHERE canonical_id = ? "
                "AND NOT EXISTS (SELECT 1 FROM threads WHERE id = ?)",
                (row["thread_id"], row["thread_id"]),
            )
            # an auto-close whose settling thread vanished no longer stands
            conn.execute(
                "UPDATE threads SET auto_closed_by = NULL, auto_closed_at = NULL, "
                "auto_close_reason = NULL, auto_close_notified_at = NULL WHERE auto_closed_by = ? "
                "AND NOT EXISTS (SELECT 1 FROM threads WHERE id = ?)",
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
        added, deleted, latest, label_changes = client.list_history(start)
    except HistoryExpired:
        return _relist(conn, client, backfill_days, "fallback")
    fetched, threads = _fetch_and_store(conn, client, sorted(added))
    relabeled, new_threads = _apply_label_changes(conn, client, label_changes, backfill_days)
    fetched, threads = fetched + relabeled, threads | new_threads
    removed = _delete_messages(conn, deleted)
    with conn:
        _set_history_id(conn, latest)
    return SyncResult("incremental", fetched, len(threads), removed)


def run_backfill(
    conn: sqlite3.Connection, client: GmailClient, days: int, now: float | None = None
) -> SyncResult:
    """Pull mail of the last `days` days that is not stored yet, for triage but never alerts.

    Never touches the history id. Stored messages are skipped (no fetch, no upsert). New threads
    stay untriaged but are marked notified, so alerts ignore them; existing threads keep their
    triage/alert state even when an older message of theirs is added.
    """
    if days < 1:
        raise ValueError("backfill days must be a positive integer")
    # thread id -> (triaged_at, notified_at, keep_state) before; None if the thread is new.
    prior: dict[str, tuple[int | None, int | None, int] | None] = {}
    fetched = 0
    for mid in client.list_message_ids(f"newer_than:{days}d"):
        if conn.execute("SELECT 1 FROM messages WHERE id = ?", (mid,)).fetchone():
            continue
        msg = client.get_message(mid)
        if msg is None:
            continue
        fetched += 1
        rec = parse_message(msg)
        tid = rec["thread_id"]
        if tid not in prior:
            t = conn.execute(
                "SELECT triaged_at, notified_at, keep_state FROM threads WHERE id = ?", (tid,)
            ).fetchone()
            prior[tid] = tuple(t) if t else None
        with conn:
            upsert_message(conn, rec)
    stamp = int(now if now is not None else time.time())
    new_threads = 0
    with conn:
        for tid, old in prior.items():
            if old is None:
                new_threads += 1
                conn.execute("UPDATE threads SET notified_at = ? WHERE id = ?", (stamp, tid))
            else:  # upsert may have reset triage: restore
                conn.execute(
                    "UPDATE threads SET triaged_at = ?, notified_at = ?, keep_state = ? "
                    "WHERE id = ?",
                    (*old, tid),
                )
    return SyncResult("backfill", fetched, new_threads)


ON_DEMAND_MAX = 25


def fetch_on_demand(
    conn: sqlite3.Connection,
    client: GmailClient,
    query: str,
    backfill_days: int,
    limit: int = ON_DEMAND_MAX,
    now: float | None = None,
) -> list[str]:
    """Fetch up to `limit` messages matching a Gmail query into the DB; return their thread ids.

    Read-only and independent of sync: never touches the history id. Threads that are new and
    whose latest message predates the backfill window are marked triaged and notified so the
    background triage and alerts ignore them. Existing threads keep their triage/alert state.
    """
    limit = max(1, min(limit, ON_DEMAND_MAX))
    ids_iter = client.list_message_ids(query)
    try:
        ids = list(itertools.islice(ids_iter, limit))  # stop early: do not drain the pages
    finally:
        close = getattr(ids_iter, "close", None)
        if close:
            close()
    # thread id -> (triaged_at, notified_at, keep_state) before; None if the thread is new.
    prior: dict[str, tuple[int | None, int | None, int] | None] = {}
    thread_ids: list[str] = []
    for mid in ids:
        row = conn.execute("SELECT thread_id FROM messages WHERE id = ?", (mid,)).fetchone()
        if row is not None:  # already stored: nothing to fetch
            tid = row["thread_id"]
        else:
            msg = client.get_message(mid)
            if msg is None:
                continue
            rec = parse_message(msg)
            tid = rec["thread_id"]
            if tid not in prior:
                t = conn.execute(
                    "SELECT triaged_at, notified_at, keep_state FROM threads WHERE id = ?", (tid,)
                ).fetchone()
                prior[tid] = tuple(t) if t else None
            with conn:
                upsert_message(conn, rec)
        if tid not in thread_ids:
            thread_ids.append(tid)
    stamp = int(now if now is not None else time.time())
    cutoff = stamp - backfill_days * 86400
    with conn:
        for tid, old in prior.items():
            if old is not None:  # existing thread: restore its state (upsert may reset triage)
                conn.execute(
                    "UPDATE threads SET triaged_at = ?, notified_at = ?, keep_state = ? "
                    "WHERE id = ?",
                    (*old, tid),
                )
                continue
            last = conn.execute(
                "SELECT last_message_at FROM threads WHERE id = ?", (tid,)
            ).fetchone()
            if _seconds(last["last_message_at"]) < cutoff:
                conn.execute(
                    "UPDATE threads SET triaged_at = ?, notified_at = ? WHERE id = ?",
                    (stamp, stamp, tid),
                )
    return thread_ids
