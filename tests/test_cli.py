import sqlite3

from mailmind.cli import main
from mailmind.telegram import TelegramError


def _config_step_only(monkeypatch):
    from mailmind import setup

    monkeypatch.setattr(setup, "default_steps", lambda: [setup.ConfigStep()])


def test_init_creates_everything(tmp_path, capsys, monkeypatch):
    _config_step_only(monkeypatch)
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
    assert "skipping" in capsys.readouterr().out


def test_init_writes_example_config_when_missing(tmp_path, monkeypatch):
    cfg = tmp_path / "c" / "config.toml"
    monkeypatch.setenv("HOME", str(tmp_path))
    _config_step_only(monkeypatch)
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

        def get_me(self):
            return {}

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


class _SetupFake:
    chats = [{"update_id": 1, "message": {"chat": {"id": 42, "type": "private"}}}]
    bad_token = False
    tokens: list = []

    def __init__(self, token):
        self.tokens.append(token)

    def get_me(self):
        if self.bad_token:
            raise TelegramError("getMe rejected: Unauthorized")
        return {"username": "mybot"}

    def get_updates(self, offset, timeout):
        return self.chats


def _setup(monkeypatch, chats=None, bad_token=False):
    fake = type("Fake", (_SetupFake,), {"tokens": [], "bad_token": bad_token})
    if chats is not None:
        fake.chats = chats
    monkeypatch.setattr("mailmind.cli.TelegramClient", fake)
    return fake


def _no_getpass(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not prompt")

    monkeypatch.setattr("mailmind.cli.getpass.getpass", boom)


def test_telegram_setup_prompts_hidden_when_token_unset_and_saves(tmp_path, capsys, monkeypatch):
    _env(tmp_path, monkeypatch, token=False)
    fake = _setup(monkeypatch)
    prompts = []
    monkeypatch.setattr(
        "mailmind.cli.getpass.getpass", lambda p="": prompts.append(p) or " 123:secret "
    )
    assert main(["telegram-setup", "--wait", "1"]) == 0
    assert len(prompts) == 1 and fake.tokens == ["123:secret"]
    env_file = tmp_path / "env"
    assert env_file.read_text() == (
        "MAILMIND_TELEGRAM_TOKEN=123:secret\nMAILMIND_TELEGRAM_CHAT_ID=42\n"
    )
    assert env_file.stat().st_mode & 0o777 == 0o600
    captured = capsys.readouterr()
    assert "123:secret" not in captured.out + captured.err
    assert main(["digest"]) == 0
    # a later load_settings sees the saved secrets without exported variables
    from mailmind.config import load_settings

    assert load_settings(tmp_path / "config.toml").secrets.telegram_chat_id == "42"


def test_telegram_setup_uses_env_token_without_prompt(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    fake = _setup(monkeypatch)
    _no_getpass(monkeypatch)
    assert main(["telegram-setup", "--wait", "1"]) == 0
    assert fake.tokens == ["tok"]


def test_telegram_setup_empty_token_fails(tmp_path, capsys, monkeypatch):
    _env(tmp_path, monkeypatch, token=False)
    _setup(monkeypatch)
    monkeypatch.setattr("mailmind.cli.getpass.getpass", lambda p="": "")
    assert main(["telegram-setup", "--wait", "1"]) == 1
    assert "no bot token" in capsys.readouterr().err
    assert not (tmp_path / "env").exists()


def test_telegram_setup_invalid_token_exits_1(tmp_path, capsys, monkeypatch):
    _env(tmp_path, monkeypatch)
    _setup(monkeypatch, bad_token=True)
    assert main(["telegram-setup", "--wait", "1"]) == 1
    err = capsys.readouterr().err
    assert "not accepted" in err and "Traceback" not in err
    assert not (tmp_path / "env").exists()


def test_telegram_setup_several_chats_non_tty_does_not_save(tmp_path, capsys, monkeypatch):
    _env(tmp_path, monkeypatch)
    _setup(
        monkeypatch,
        chats=[
            {"update_id": 1, "message": {"chat": {"id": 42, "type": "private"}}},
            {"update_id": 2, "message": {"chat": {"id": -7, "type": "group"}}},
        ],
    )
    assert main(["telegram-setup", "--wait", "1"]) == 0
    assert not (tmp_path / "env").exists()


def test_telegram_setup_tty_picks_chat_and_confirms(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    _setup(
        monkeypatch,
        chats=[
            {"update_id": 1, "message": {"chat": {"id": 42, "type": "private"}}},
            {"update_id": 2, "message": {"chat": {"id": -7, "type": "group"}}},
        ],
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    answers = iter(["2", "y"])
    monkeypatch.setattr("builtins.input", lambda p="": next(answers))
    assert main(["telegram-setup", "--wait", "1"]) == 0
    assert "MAILMIND_TELEGRAM_CHAT_ID=-7" in (tmp_path / "env").read_text()


def test_telegram_setup_tty_decline_does_not_save(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    _setup(monkeypatch)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda p="": "n")
    assert main(["telegram-setup", "--wait", "1"]) == 0
    assert not (tmp_path / "env").exists()


def test_restart_command_reports_missing_service(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("MAILMIND_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("HOME", str(tmp_path))
    assert main(["restart"]) == 1
    assert "mailmind init" in capsys.readouterr().out
