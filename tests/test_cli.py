import sqlite3

from mailmind.cli import main


def test_init_creates_everything(tmp_path, capsys, monkeypatch):
    data = tmp_path / "data"
    cfg = tmp_path / "conf" / "config.toml"
    monkeypatch.setenv("MAILMIND_CONFIG", str(cfg))
    # first run: example config has everything commented, so point data_dir via a pre-written file
    cfg.parent.mkdir()
    cfg.write_text(f'data_dir = "{data}"\n')
    assert main(["init"]) == 0
    assert (data / "mailmind.db").is_file()
    conn = sqlite3.connect(data / "mailmind.db")
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] >= 1
    assert main(["init"]) == 0  # idempotent


def test_init_writes_example_config_when_missing(tmp_path, monkeypatch):
    cfg = tmp_path / "c" / "config.toml"
    monkeypatch.setenv("HOME", str(tmp_path))
    assert main(["--config", str(cfg), "init"]) == 0
    assert "[models]" in cfg.read_text()
    assert (tmp_path / ".local/share/mailmind/mailmind.db").is_file()
