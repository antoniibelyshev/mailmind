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


def _env(tmp_path, monkeypatch, token=True):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'data_dir = "{tmp_path / "data"}"\n')
    monkeypatch.setenv("MAILMIND_CONFIG", str(cfg))
    monkeypatch.delenv("MAILMIND_TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("MAILMIND_TELEGRAM_CHAT_ID", raising=False)
    if token:
        monkeypatch.setenv("MAILMIND_TELEGRAM_TOKEN", "tok")


def test_digest_prints_plain_text(tmp_path, capsys, monkeypatch):
    _env(tmp_path, monkeypatch, token=False)
    assert main(["digest"]) == 0
    out = capsys.readouterr().out
    assert "Daily digest" in out and "<b>" not in out


def test_digest_send_and_run_require_telegram_config(tmp_path, capsys, monkeypatch):
    _env(tmp_path, monkeypatch, token=False)
    assert main(["digest", "--send"]) == 1
    assert main(["run"]) == 1
    assert "MAILMIND_TELEGRAM_TOKEN" in capsys.readouterr().err


def test_telegram_setup_prints_chat_ids(tmp_path, capsys, monkeypatch):
    _env(tmp_path, monkeypatch)

    class Fake:
        def __init__(self, token):
            self.n = 0

        def get_updates(self, offset, timeout):
            self.n += 1
            return [
                {"update_id": 1, "message": {"chat": {"id": 42, "type": "private"}}},
                {"update_id": 2, "message": {"chat": {"id": 42, "type": "private"}}},
                {"update_id": 3, "message": {"chat": {"id": -7, "type": "group", "title": "G"}}},
            ]

    monkeypatch.setattr("mailmind.cli.TelegramClient", Fake)
    assert main(["telegram-setup", "--wait", "1"]) == 0
    out = capsys.readouterr().out
    assert out.count("chat id: 42") == 1 and "chat id: -7" in out
