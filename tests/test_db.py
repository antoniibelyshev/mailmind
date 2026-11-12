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
