import sqlite3

from mailmind import db


def test_migrate_is_idempotent():
    conn = sqlite3.connect(":memory:")
    assert db.migrate(conn) == len(db.MIGRATIONS)
    assert db.migrate(conn) == len(db.MIGRATIONS)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"threads", "messages", "sync_state", "schema_version"} <= tables
    assert conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == len(db.MIGRATIONS)


def test_connect_creates_file_and_keeps_data(tmp_path):
    path = tmp_path / "sub" / "m.db"
    conn = db.connect(path)
    conn.execute("INSERT INTO sync_state VALUES ('history_id', '1')")
    conn.commit()
    conn.close()
    conn = db.connect(path)
    assert conn.execute("SELECT value FROM sync_state").fetchone()[0] == "1"


def test_connect_uses_wal_so_the_cycle_thread_does_not_block_chat_reads(conn):
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_connect_makes_private_dir_and_files(tmp_path):
    path = tmp_path / "data" / "m.db"
    conn = db.connect(path)
    conn.execute("INSERT INTO sync_state VALUES ('history_id', '1')")
    conn.commit()
    try:
        assert path.parent.stat().st_mode & 0o777 == 0o700
        for name in ("m.db", "m.db-wal", "m.db-shm"):
            assert (path.parent / name).stat().st_mode & 0o777 == 0o600
    finally:
        conn.close()


def test_connect_tightens_existing_db(tmp_path):
    path = tmp_path / "m.db"
    path.touch()
    path.chmod(0o644)
    db.connect(path).close()
    assert path.stat().st_mode & 0o777 == 0o600
