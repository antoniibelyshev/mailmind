"""SQLite storage with a minimal versioned-migration mechanism."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable
from pathlib import Path

MIGRATIONS: list[str] = [
    """
    CREATE TABLE threads (
        id TEXT PRIMARY KEY,
        subject TEXT,
        last_message_at INTEGER,
        category TEXT,
        priority INTEGER,
        summary TEXT,
        state_json TEXT,
        needs_reply INTEGER,
        needs_action INTEGER,
        triaged_at INTEGER,
        notified_at INTEGER
    );
    CREATE TABLE messages (
        id TEXT PRIMARY KEY,
        thread_id TEXT NOT NULL REFERENCES threads(id),
        from_addr TEXT,
        to_addrs TEXT,
        cc_addrs TEXT,
        date TEXT,
        subject TEXT,
        snippet TEXT,
        body_text TEXT,
        label_ids TEXT,
        internal_date INTEGER
    );
    CREATE INDEX idx_messages_thread ON messages(thread_id);
    CREATE TABLE sync_state (
        key TEXT PRIMARY KEY,
        value TEXT
    );
    """,
    "ALTER TABLE threads ADD COLUMN action TEXT;",
    """
    CREATE VIRTUAL TABLE messages_fts USING fts5(
        subject, from_addr, body_text, content='messages', content_rowid='rowid'
    );
    INSERT INTO messages_fts(rowid, subject, from_addr, body_text)
        SELECT rowid, subject, from_addr, body_text FROM messages;
    CREATE TRIGGER messages_fts_ai AFTER INSERT ON messages BEGIN
        INSERT INTO messages_fts(rowid, subject, from_addr, body_text)
        VALUES (new.rowid, new.subject, new.from_addr, new.body_text);
    END;
    CREATE TRIGGER messages_fts_ad AFTER DELETE ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, subject, from_addr, body_text)
        VALUES ('delete', old.rowid, old.subject, old.from_addr, old.body_text);
    END;
    CREATE TRIGGER messages_fts_au AFTER UPDATE ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, subject, from_addr, body_text)
        VALUES ('delete', old.rowid, old.subject, old.from_addr, old.body_text);
        INSERT INTO messages_fts(rowid, subject, from_addr, body_text)
        VALUES (new.rowid, new.subject, new.from_addr, new.body_text);
    END;
    """,
    """
    ALTER TABLE threads ADD COLUMN done INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE threads ADD COLUMN snoozed_until INTEGER;
    ALTER TABLE threads ADD COLUMN alert_held INTEGER NOT NULL DEFAULT 0;
    CREATE TABLE sender_rules (
        pattern TEXT PRIMARY KEY,
        rule TEXT NOT NULL CHECK (rule IN ('vip', 'noise')),
        created_at INTEGER NOT NULL
    );
    """,
    """
    CREATE TABLE chat_threads (
        id INTEGER PRIMARY KEY,
        topic_id INTEGER,
        kind TEXT NOT NULL DEFAULT 'chat',
        context_json TEXT,
        history_json TEXT NOT NULL DEFAULT '[]',
        created_at INTEGER NOT NULL,
        last_active_at INTEGER NOT NULL
    );
    CREATE INDEX idx_chat_threads_topic ON chat_threads(topic_id);
    CREATE TABLE chat_messages (
        message_id INTEGER PRIMARY KEY,
        thread_id INTEGER NOT NULL REFERENCES chat_threads(id) ON DELETE CASCADE
    );
    CREATE INDEX idx_chat_messages_thread ON chat_messages(thread_id);
    """,
    """
    ALTER TABLE messages ADD COLUMN reply_to TEXT;
    ALTER TABLE threads ADD COLUMN canonical_id TEXT;
    ALTER TABLE threads ADD COLUMN links_checked_at INTEGER;
    CREATE INDEX idx_threads_canonical ON threads(canonical_id);
    CREATE TABLE message_labels (
        message_id TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        value TEXT NOT NULL,
        PRIMARY KEY (message_id, kind, value)
    );
    CREATE INDEX idx_message_labels_kind_value ON message_labels(kind, value);
    CREATE INDEX idx_message_labels_thread ON message_labels(thread_id);
    CREATE TABLE thread_links (
        thread_id TEXT NOT NULL,
        linked_thread_id TEXT NOT NULL,
        verdict TEXT NOT NULL CHECK (verdict IN ('related', 'unrelated', 'unlinked')),
        confidence REAL,
        reason TEXT,
        sig TEXT,
        assessed_at INTEGER NOT NULL,
        PRIMARY KEY (thread_id, linked_thread_id),
        CHECK (thread_id < linked_thread_id)
    );
    CREATE INDEX idx_thread_links_linked ON thread_links(linked_thread_id);
    """,
    "ALTER TABLE messages ADD COLUMN attachments TEXT;",
    # Auto-close (design note §6): verdict 'resolved' (related + the later mail settles the
    # earlier request) needs a rebuilt CHECK; existing links are copied unchanged.
    """
    CREATE TABLE thread_links_new (
        thread_id TEXT NOT NULL,
        linked_thread_id TEXT NOT NULL,
        verdict TEXT NOT NULL
            CHECK (verdict IN ('related', 'resolved', 'unrelated', 'unlinked')),
        confidence REAL,
        reason TEXT,
        sig TEXT,
        assessed_at INTEGER NOT NULL,
        PRIMARY KEY (thread_id, linked_thread_id),
        CHECK (thread_id < linked_thread_id)
    );
    INSERT INTO thread_links_new (thread_id, linked_thread_id, verdict, confidence, reason, sig,
        assessed_at)
        SELECT thread_id, linked_thread_id, verdict, confidence, reason, sig, assessed_at
        FROM thread_links;
    DROP TABLE thread_links;
    ALTER TABLE thread_links_new RENAME TO thread_links;
    CREATE INDEX idx_thread_links_linked ON thread_links(linked_thread_id);
    ALTER TABLE threads ADD COLUMN auto_closed_by TEXT;
    ALTER TABLE threads ADD COLUMN auto_closed_at INTEGER;
    ALTER TABLE threads ADD COLUMN auto_close_reason TEXT;
    ALTER TABLE threads ADD COLUMN auto_close_notified_at INTEGER;
    """,
    "ALTER TABLE messages ADD COLUMN links TEXT;",  # JSON [{"text", "url"}] of the HTML parts
    # The settling mail of an auto-close: the settling thread's last_message_at at close time.
    # Alerts stay off for that thread only until something newer arrives. Existing closes get
    # the newest of its mails dated before the close.
    """
    ALTER TABLE threads ADD COLUMN auto_closed_by_last INTEGER;
    UPDATE threads SET auto_closed_by_last = (
        SELECT MAX(m.internal_date) FROM messages m
        WHERE m.thread_id = threads.auto_closed_by
        AND (CASE WHEN m.internal_date > 100000000000 THEN m.internal_date / 1000
             ELSE m.internal_date END) <= threads.auto_closed_at
    ) WHERE auto_closed_by IS NOT NULL;
    """,
    # The pending re-triage (triaged_at NULL) has no new mail: done/snooze/held alert stay.
    "ALTER TABLE threads ADD COLUMN keep_state INTEGER NOT NULL DEFAULT 0;",
]


def _backfill_message_labels(conn: sqlite3.Connection) -> None:
    from .links import backfill_labels  # lazy: links imports llm

    backfill_labels(conn)


# Python steps run right after the SQL of the same migration version, in its transaction.
POST_MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {6: _backfill_message_labels}


def schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    return row[0] or 0


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations; safe to call repeatedly. Returns the schema version."""
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)")
    current = schema_version(conn)
    for version, script in enumerate(MIGRATIONS, start=1):
        if version <= current:
            continue
        with conn:
            conn.executescript("BEGIN;" + script)
            if version in POST_MIGRATIONS:
                POST_MIGRATIONS[version](conn)
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
    return schema_version(conn)


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)  # mkdir's mode only applies on creation
    # Private files: pre-create/tighten the DB before WAL so -wal/-shm inherit 0600.
    os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
    os.chmod(path, 0o600)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")  # tolerate a concurrent writer (e.g. `mailmind run`)
    # WAL: in `run` the chat thread and the cycle thread use their own connections; with WAL
    # readers and the writer never block each other, only two writers wait (busy_timeout).
    conn.execute("PRAGMA journal_mode = WAL")
    migrate(conn)
    for suffix in ("-wal", "-shm"):
        side = path.with_name(path.name + suffix)
        if side.exists():
            os.chmod(side, 0o600)
    return conn
