from pathlib import Path

import pytest

from mailmind.cli import main
from mailmind.config import Settings, load_settings, resolve_config_path


def test_defaults_when_no_file(tmp_path):
    s = load_settings(tmp_path / "missing.toml", env={})
    assert s.triage_model == "claude-haiku-4-5-20251001"
    assert s.assistant_model == "claude-sonnet-5-5"
    assert s.sync_interval_minutes == 10
    assert s.digest_time == "08:00"
    assert s.data_dir == Settings().data_dir
    assert s.secrets.anthropic_api_key is None


def test_file_overrides_defaults(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        'data_dir = "/x/y"\n[models]\ntriage = "t"\n[sync]\ninterval_minutes = 3\n'
        '[digest]\ntime = "07:30"\n'
    )
    s = load_settings(cfg, env={})
    assert s.data_dir == Path("/x/y")
    assert s.triage_model == "t"
    assert s.assistant_model == "claude-sonnet-5-5"
    assert s.sync_interval_minutes == 3
    assert s.digest_time == "07:30"


def test_vip_senders_plain_string_is_one_address(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text('[triage]\nvip_senders = "Boss@Example.com"\n')
    assert load_settings(cfg, env={}).vip_senders == ("boss@example.com",)


def test_secrets_only_from_env(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text('anthropic_api_key = "nope"\n[telegram]\ntoken = "nope"\n')
    s = load_settings(cfg, env={})
    assert s.secrets.anthropic_api_key is None
    assert s.secrets.telegram_token is None
    s = load_settings(
        cfg,
        env={
            "ANTHROPIC_API_KEY": "k",
            "MAILMIND_TELEGRAM_TOKEN": "t",
            "MAILMIND_TELEGRAM_CHAT_ID": "42",
        },
    )
    assert (s.secrets.anthropic_api_key, s.secrets.telegram_token) == ("k", "t")
    assert s.secrets.telegram_chat_id == "42"
    assert "42" not in repr(s.secrets)


def test_config_path_precedence(tmp_path):
    env = {"MAILMIND_CONFIG": str(tmp_path / "env.toml")}
    assert resolve_config_path("cli.toml", env) == Path("cli.toml")
    assert resolve_config_path(None, env) == tmp_path / "env.toml"
    assert resolve_config_path(None, {}).name == "config.toml"


def test_llm_section(tmp_path):
    from mailmind.config import load_settings

    cfg = tmp_path / "c.toml"
    cfg.write_text('[llm]\nbackend = "claude-code"\nclaude_path = "/x/claude"\n')
    s = load_settings(cfg, env={})
    assert (s.llm_backend, s.claude_path) == ("claude-code", "/x/claude")
    cfg.write_text('[llm]\nclaude_path = "A=b"\n')
    with pytest.raises(ValueError, match=r"\[llm\] claude_path"):
        load_settings(cfg, env={})
    cfg.write_text('[llm]\nbackend = "bogus"\n')
    with pytest.raises(ValueError):
        load_settings(cfg, env={})


def test_env_file_fallback_and_precedence(tmp_path):
    from mailmind.config import load_settings

    cfg = tmp_path / "config.toml"
    cfg.write_text("")
    (tmp_path / "env").write_text(
        "# comment\n\nexport MAILMIND_TELEGRAM_TOKEN='file-tok'\n"
        'MAILMIND_TELEGRAM_CHAT_ID="99"\nANTHROPIC_API_KEY=file-key\nbroken line\n'
    )
    s = load_settings(cfg, env={"ANTHROPIC_API_KEY": "real-key"})
    assert s.secrets.telegram_token == "file-tok"
    assert s.secrets.telegram_chat_id == "99"
    assert s.secrets.anthropic_api_key == "real-key"  # real env wins
    assert s.env_file == tmp_path / "env"


def test_env_file_missing_is_fine(tmp_path):
    from mailmind.config import load_settings

    cfg = tmp_path / "config.toml"
    cfg.write_text("")
    assert load_settings(cfg, env={}).secrets.telegram_token is None


def test_update_env_file_updates_keys_keeps_lines_and_is_0600(tmp_path):
    from mailmind.config import update_env_file

    path = tmp_path / "sub" / "env"
    path.parent.mkdir()
    path.write_text("# mine\nFOO=bar\nexport MAILMIND_TELEGRAM_TOKEN=old\n")
    update_env_file(path, {"MAILMIND_TELEGRAM_TOKEN": "new", "MAILMIND_TELEGRAM_CHAT_ID": "5"})
    assert path.read_text() == (
        "# mine\nFOO=bar\nMAILMIND_TELEGRAM_TOKEN=new\nMAILMIND_TELEGRAM_CHAT_ID=5\n"
    )
    assert path.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in path.parent.iterdir()] == ["env"]


def test_chat_thread_idle_hours(tmp_path):
    assert load_settings(tmp_path / "missing.toml", env={}).chat_thread_idle_hours == 24
    cfg = tmp_path / "c.toml"
    cfg.write_text("[chat]\nthread_idle_hours = 6\n")
    assert load_settings(cfg, env={}).chat_thread_idle_hours == 6
    cfg.write_text("[chat]\nthread_idle_hours = 0\n")
    with pytest.raises(ValueError, match="thread_idle_hours"):
        load_settings(cfg, env={})


def test_links_llm_candidates_toggle(tmp_path):
    from mailmind.config import load_settings

    cfg = tmp_path / "config.toml"
    cfg.write_text("")
    assert load_settings(cfg, env={}).link_llm_candidates is False
    cfg.write_text("[links]\nllm_candidates = true\n")
    assert load_settings(cfg, env={}).link_llm_candidates is True
    cfg.write_text('[links]\nllm_candidates = "yes"\n')
    with pytest.raises(ValueError, match="llm_candidates"):
        load_settings(cfg, env={})


@pytest.mark.parametrize(
    ("body", "named"),
    [
        ('[digest]\ntime = "25:00"\n', "'25:00'"),
        ('[sync]\ninterval_minutes = "often"\n', "'often'"),
        ("[digest]\nmax_items = [1]\n", "list"),
        ("[digest\n", "line 1"),
    ],
)
@pytest.mark.parametrize(
    "command",
    [["digest"], ["run"], ["ask", "q"], ["reopen", "t"], ["unlink", "t"], ["mcp"]],
)
def test_cli_reports_invalid_config_in_one_line(tmp_path, capsys, command, body, named):
    cfg = tmp_path / "config.toml"
    cfg.write_text(body)
    assert main(["--config", str(cfg), *command]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith(f"error: invalid config {cfg}: ")
    assert named in err
    assert err.count("\n") == 1
