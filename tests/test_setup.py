import json
import plistlib
import stat
import tomllib
from pathlib import Path

import pytest

from mailmind import setup
from mailmind.config import EXAMPLE_CONFIG
from mailmind.llm import LLMError
from mailmind.telegram import TelegramError

SECRET = "sk-ant-secret-value"
TG_ENV = {"MAILMIND_TELEGRAM_TOKEN": "1:tok", "MAILMIND_TELEGRAM_CHAT_ID": "42"}


class FakeIO(setup.IO):
    def __init__(self, answers=(), tty=True):
        self.answers = list(answers)
        self.out: list[str] = []
        self.prompts: list[str] = []
        self.tty = tty
        super().__init__(
            input=self._input, getpass=self._input, print=self.out.append, isatty=lambda: self.tty
        )

    def _input(self, prompt):
        self.prompts.append(prompt)
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)

    @property
    def text(self):
        return "\n".join(self.out)


class FakeLLM:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def complete_json(self, **kw):
        self.calls.append(kw)
        if self.error:
            raise LLMError(self.error)
        return {"ok": True}


class FakeClock:
    """Every reading advances 10s, so waiting loops end without sleeping."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 10
        return self.now


class FakeTelegram:
    token_ok = True
    updates = [{"update_id": 1, "message": {"chat": {"id": 42, "type": "private"}}}]
    send_error = None
    sent: list = []
    tokens: list = []

    def __init__(self, token):
        self.tokens.append(token)
        self.token = token

    def get_me(self):
        if not self.token_ok:
            raise TelegramError("getMe rejected: Unauthorized")
        return {"username": "mybot"}

    def get_updates(self, offset=None, timeout=25):
        return list(self.updates)

    def send_message(self, chat_id, text, **kw):
        if self.send_error:
            raise TelegramError(self.send_error)
        self.sent.append((chat_id, text))
        return [1]


def fake_telegram(**attrs):
    return type("FT", (FakeTelegram,), {"sent": [], "tokens": [], **attrs})


class FakeRunner:
    """Records commands; answers (code, output) by the longest matching argv prefix.

    A rule's value may be a list: each call pops the next answer (the last one repeats)."""

    def __init__(self, rules=None):
        self.rules = dict(rules or {})
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        for n in range(len(argv), 0, -1):
            ans = self.rules.get(tuple(argv[:n]))
            if ans is not None:
                if isinstance(ans, list):
                    return ans.pop(0) if len(ans) > 1 else ans[0]
                return ans
        return 0, ""

    def ran(self, *prefix):
        return [c for c in self.calls if tuple(c[: len(prefix)]) == prefix]


def make_ctx(
    tmp_path,
    answers=(),
    tty=True,
    env=None,
    which=None,
    llm=None,
    gmail=None,
    telegram=None,
    runner=None,
    platform="linux",
):
    cfg = tmp_path / "conf" / "config.toml"
    io = FakeIO(answers, tty)
    return setup.Context(
        config_path=cfg,
        io=io,
        env=env if env is not None else {},
        make_llm=llm or (lambda s: FakeLLM()),
        which=which or (lambda name: None),
        gmail_profile=gmail or (lambda s, interactive: "me@example.com"),
        telegram_client=telegram or FakeTelegram,
        clock=FakeClock(),
        telegram_wait=30,
        run_cmd=runner or FakeRunner(),
        platform=platform,
        home=tmp_path / "home",
        uid=501,
        sleep=lambda s: None,
    )


def write_config(ctx, tmp_path, text=None):
    ctx.config_path.parent.mkdir(parents=True, exist_ok=True)
    body = f'data_dir = "{tmp_path / "data"}"\n' + (EXAMPLE_CONFIG if text is None else text)
    ctx.config_path.write_text(body)
    return body


# --- config editing --------------------------------------------------------------------------


def test_set_toml_keys_keeps_comments_and_other_keys():
    text = (
        '# top\nx = 1\n[llm]\n# backend = "auto"  # comment\nclaude_path = "old"\n\n[sync]\ny = 2\n'
    )
    out = setup.set_toml_keys(text, "llm", {"backend": "api", "claude_path": "new"})
    assert out.startswith('# top\nx = 1\n[llm]\n# backend = "auto"  # comment\n')
    data = tomllib.loads(out)
    assert data == {"x": 1, "llm": {"backend": "api", "claude_path": "new"}, "sync": {"y": 2}}
    assert out.index('backend = "api"') < out.index("[sync]")


def test_set_toml_keys_adds_missing_section_and_rejects_invalid():
    out = setup.set_toml_keys('data_dir = "/d"\n', "llm", {"claude_path": 'A="b c" claude'})
    assert tomllib.loads(out)["llm"]["claude_path"] == 'A="b c" claude'
    with pytest.raises(ValueError):
        setup.set_toml_keys("llm = 1\n", "llm", {"backend": "api"})  # would redefine llm


# --- config step -----------------------------------------------------------------------------


def test_config_step_creates_config_and_db_then_is_done(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = make_ctx(tmp_path)
    step = setup.ConfigStep()
    assert not step.is_done(ctx)
    assert step.run(ctx).ok
    assert "[models]" in ctx.config_path.read_text()
    assert (tmp_path / ".local/share/mailmind/mailmind.db").is_file()
    assert step.is_done(ctx)


def test_config_step_keeps_existing_config(tmp_path):
    ctx = make_ctx(tmp_path)
    body = write_config(ctx, tmp_path, '[triage]\nabout_me = "me"\n')
    outcome = setup.ConfigStep().run(ctx)
    assert outcome.ok and ctx.config_path.read_text() == body
    assert (tmp_path / "data" / "mailmind.db").is_file()


def test_config_step_fails_on_invalid_config(tmp_path):
    ctx = make_ctx(tmp_path)
    write_config(ctx, tmp_path, '[llm]\nbackend = "nope"\n')
    step = setup.ConfigStep()
    assert not step.is_done(ctx)
    outcome = step.run(ctx)
    assert not outcome.ok and "backend" in outcome.message and "fix" in outcome.fix


# --- Claude step -----------------------------------------------------------------------------


def _llm_working_for(*backends):
    made = []

    def factory(settings):
        if settings.llm_backend not in backends:
            raise LLMError("no Claude backend")
        llm = FakeLLM()
        made.append((settings, llm))
        return llm

    factory.made = made
    return factory


def test_claude_step_done_when_probe_works(tmp_path):
    llm = FakeLLM()
    ctx = make_ctx(tmp_path, llm=lambda s: llm)
    write_config(ctx, tmp_path)
    assert setup.ClaudeStep().is_done(ctx)
    assert llm.calls[0]["schema"] == setup.PROBE_SCHEMA


def test_claude_step_offers_both_and_writes_choice(tmp_path):
    factory = _llm_working_for("claude-code")
    ctx = make_ctx(
        tmp_path,
        answers=["9", "2"],  # invalid answer is rejected at once, then claude-code
        env={"ANTHROPIC_API_KEY": SECRET},
        which=lambda name: "/usr/bin/claude",
        llm=factory,
    )
    write_config(ctx, tmp_path)
    step = setup.ClaudeStep()
    assert not step.is_done(ctx)
    outcome = step.run(ctx)
    assert outcome.ok, outcome
    text = ctx.io.text
    assert "API key (ANTHROPIC_API_KEY is set)" in text and "`claude` found on PATH" in text
    assert "Please answer with a number" in text
    assert SECRET not in text and SECRET not in outcome.message
    cfg = ctx.config_path.read_text()
    assert tomllib.loads(cfg)["llm"] == {"backend": "claude-code"}
    assert "# mailmind configuration" in cfg and '# about_me = "I am a CTO' in cfg
    assert factory.made[-1][1].calls  # one tiny real call proved it
    assert step.is_done(ctx)


def test_claude_step_custom_command_written_as_claude_path(tmp_path):
    factory = _llm_working_for("claude-code")
    cmd = "CLAUDE_CONFIG_DIR=~/.claude-personal claude"
    ctx = make_ctx(tmp_path, answers=["", cmd], llm=factory)  # nothing found: default is custom
    write_config(ctx, tmp_path)
    assert setup.ClaudeStep().run(ctx).ok
    assert tomllib.loads(ctx.config_path.read_text())["llm"] == {
        "backend": "claude-code",
        "claude_path": cmd,
    }
    assert factory.made[-1][0].claude_path == cmd


def test_claude_step_failure_prints_cause_and_keeps_config(tmp_path):
    ctx = make_ctx(
        tmp_path,
        answers=["1"],
        which=lambda name: "/usr/bin/claude",
        llm=lambda s: FakeLLM(error="Claude Code is not logged in (run `claude` once and log in)"),
    )
    body = write_config(ctx, tmp_path)
    outcome = setup.ClaudeStep().run(ctx)
    assert not outcome.ok
    assert "not logged in" in outcome.message and "log in" in outcome.fix
    assert ctx.config_path.read_text() == body


def test_claude_step_fails_when_nothing_available(tmp_path):
    ctx = make_ctx(tmp_path, answers=["", ""])
    write_config(ctx, tmp_path)
    outcome = setup.ClaudeStep().run(ctx)
    assert not outcome.ok and "ANTHROPIC_API_KEY" in outcome.fix


# --- Gmail step ------------------------------------------------------------------------------


def _client_file(path, kind="installed"):
    path.write_text(json.dumps({kind: {"client_id": "abc.apps.googleusercontent.com"}}))
    return path


def test_gmail_step_done_when_token_and_profile_work(tmp_path):
    calls = []
    ctx = make_ctx(tmp_path, gmail=lambda s, i: calls.append(i) or "me@example.com")
    write_config(ctx, tmp_path)
    assert setup.GmailStep().is_done(ctx)
    assert calls == [False] and "me@example.com" in ctx.io.text


def test_gmail_step_walkthrough_copies_json_and_authorizes(tmp_path):
    good = _client_file(tmp_path / "client_secret_1.json")
    web = _client_file(tmp_path / "web.json", kind="web")
    calls = []

    def gmail(settings, interactive):
        calls.append(interactive)
        if not interactive:
            raise RuntimeError("not authorized")
        assert settings.credentials_file.read_text() == good.read_text()
        return "me@example.com"

    ctx = make_ctx(tmp_path, answers=[str(tmp_path / "missing.json"), str(web), f"'{good}'"])
    ctx.gmail_profile = gmail
    write_config(ctx, tmp_path)
    step = setup.GmailStep()
    assert not step.is_done(ctx)
    outcome = step.run(ctx)
    assert outcome.ok and "me@example.com" in outcome.message
    text = ctx.io.text
    for needle in (
        "Gmail API",
        "OAuth consent screen",
        "Test users",
        "Desktop app",
        "Download JSON",
        "gmail.readonly",
    ):
        assert needle in text
    assert "no file at" in text and "Web application" in text
    dest = tmp_path / "data" / "credentials.json"
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert calls == [False, True]


def test_gmail_step_auth_failure_gives_fix(tmp_path):
    good = _client_file(tmp_path / "c.json")

    def gmail(settings, interactive):
        raise RuntimeError("access_denied")

    ctx = make_ctx(tmp_path, answers=[str(good)], gmail=gmail)
    write_config(ctx, tmp_path)
    outcome = setup.GmailStep().run(ctx)
    assert not outcome.ok and "access_denied" in outcome.message
    assert "test user" in outcome.fix


def test_gmail_step_reuses_existing_client_file(tmp_path):
    ctx = make_ctx(tmp_path, answers=[""])
    write_config(ctx, tmp_path)
    (tmp_path / "data").mkdir()
    _client_file(tmp_path / "data" / "credentials.json")
    assert setup.GmailStep().run(ctx).ok
    assert "Google Cloud" not in ctx.io.text and "console.cloud.google.com" not in ctx.io.text


# --- wizard ----------------------------------------------------------------------------------


def test_wizard_rerun_when_all_done_changes_nothing_without_tty(tmp_path):
    bins = {"mailmind": MAILMIND_BIN}
    ctx = make_ctx(tmp_path, answers=["y"], tty=False, env=TG_ENV, which=bins.get)
    write_config(ctx, tmp_path)
    assert setup.ConfigStep().run(ctx).ok
    assert setup.ServiceStep().run(ctx).ok
    ctx.io.prompts.clear()
    before = ctx.config_path.read_text()
    assert setup.run_wizard(ctx) == 0
    assert ctx.config_path.read_text() == before
    assert ctx.io.text.count("skipped (already done)") == 5
    assert not ctx.io.prompts


def test_wizard_without_tty_fails_clearly_instead_of_prompting(tmp_path):
    ctx = make_ctx(tmp_path, tty=False, llm=_llm_working_for())
    write_config(ctx, tmp_path)
    assert setup.run_wizard(ctx) == 1
    text = ctx.io.text
    assert "needs a terminal" in text
    assert "Claude backend: failed (no terminal)" in text
    assert "Gmail access: not reached" in text
    assert not ctx.io.prompts
    assert (tmp_path / "data" / "mailmind.db").is_file()  # non-interactive step still ran


def test_wizard_stops_at_first_failure_and_rerun_continues(tmp_path):
    gmail_calls = []
    ctx = make_ctx(
        tmp_path,
        answers=["1"],
        which=lambda name: "/usr/bin/claude",
        llm=lambda s: FakeLLM(error="claude timed out after 180s"),
        gmail=lambda s, i: gmail_calls.append(i) or "me@example.com",
        env=TG_ENV,
    )
    write_config(ctx, tmp_path)
    assert setup.run_wizard(ctx) == 1
    assert "error: the Claude check failed: claude timed out" in ctx.io.text
    assert "fix: run `claude` once" in ctx.io.text
    assert gmail_calls == []  # never reached

    ctx.make_llm = lambda s: FakeLLM()
    ctx.io.out.clear()
    assert setup.run_wizard(ctx) == 0
    assert "Config, data directory and database: skipped" in ctx.io.text
    assert "Claude backend: skipped" in ctx.io.text
    assert gmail_calls == [False]


# --- telegram step ---------------------------------------------------------------------------


def tg_ctx(tmp_path, answers=(), env=None, **attrs):
    fake = fake_telegram(**attrs)
    ctx = make_ctx(tmp_path, answers=answers, env=env, telegram=fake)
    write_config(ctx, tmp_path)
    return ctx, fake


def test_telegram_step_skips_when_configured_and_getme_ok(tmp_path):
    ctx, _ = tg_ctx(tmp_path, env=TG_ENV)
    assert setup.TelegramStep().is_done(ctx)


def test_telegram_step_not_done_when_unset_or_token_rejected(tmp_path):
    ctx, _ = tg_ctx(tmp_path)
    assert not setup.TelegramStep().is_done(ctx)
    ctx, _ = tg_ctx(tmp_path, env=TG_ENV, token_ok=False)
    assert not setup.TelegramStep().is_done(ctx)
    ctx, _ = tg_ctx(tmp_path, env={"MAILMIND_TELEGRAM_TOKEN": "1:tok"})
    assert not setup.TelegramStep().is_done(ctx)


def test_telegram_step_success_saves_token_and_chat_privately(tmp_path):
    ctx, fake = tg_ctx(tmp_path, answers=["1:secret-token", "y"])
    out = setup.TelegramStep().run(ctx)
    assert out.ok
    assert "/newbot" in ctx.io.text and "end in" in ctx.io.text
    assert fake.tokens[0] == "1:secret-token"
    assert fake.sent and fake.sent[0][0] == 42
    env_file = ctx.settings().env_file
    assert env_file.read_text() == (
        "MAILMIND_TELEGRAM_TOKEN=1:secret-token\nMAILMIND_TELEGRAM_CHAT_ID=42\n"
    )
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert "secret-token" not in ctx.io.text + out.message
    assert setup.TelegramStep().is_done(ctx)


def test_telegram_step_bad_token(tmp_path):
    ctx, fake = tg_ctx(tmp_path, answers=["bad"], token_ok=False)
    out = setup.TelegramStep().run(ctx)
    assert not out.ok and "not accepted" in out.message and "BotFather" in out.fix
    assert not ctx.settings().env_file.exists()


def test_telegram_step_rejected_saved_token_asks_for_a_new_one(tmp_path):
    def get_me(self):
        if self.token == "1:old":
            raise TelegramError("getMe rejected: Unauthorized")
        return {"username": "mybot"}

    saved = "MAILMIND_TELEGRAM_TOKEN=1:old\nMAILMIND_TELEGRAM_CHAT_ID=42\n"

    # no new token given: the saved one stays
    ctx, _ = tg_ctx(tmp_path, get_me=get_me)
    env_file = ctx.settings().env_file
    env_file.write_text(saved)
    out = setup.TelegramStep().run(ctx)
    assert not out.ok and "no bot token given" in out.message
    assert env_file.read_text() == saved

    ctx, fake = tg_ctx(tmp_path, answers=["2:new", "y"], get_me=get_me)
    assert not setup.TelegramStep().is_done(ctx)
    assert setup.TelegramStep().run(ctx).ok
    assert "saved bot token was not accepted" in ctx.io.text
    assert "2:new" in fake.tokens
    assert env_file.read_text() == saved.replace("1:old", "2:new")


def test_telegram_step_network_error_keeps_saved_token_without_asking(tmp_path):
    def get_me(self):
        raise TelegramError("getMe failed (ConnectionError)", network=True)

    ctx, _ = tg_ctx(tmp_path, env=TG_ENV, get_me=get_me)
    out = setup.TelegramStep().run(ctx)
    assert not out.ok and "ConnectionError" in out.message
    assert not ctx.io.prompts


def test_telegram_step_times_out_waiting_for_message(tmp_path):
    ctx, _ = tg_ctx(tmp_path, answers=["1:tok"], updates=[])
    out = setup.TelegramStep().run(ctx)
    assert not out.ok and "no message reached the bot" in out.message and "Start" in out.fix
    assert not ctx.settings().env_file.exists()


def test_telegram_step_send_failure_and_unconfirmed_do_not_save(tmp_path):
    ctx, _ = tg_ctx(tmp_path, answers=["1:tok"], send_error="sendMessage rejected: Forbidden")
    out = setup.TelegramStep().run(ctx)
    assert not out.ok and "Forbidden" in out.message and out.fix
    ctx, _ = tg_ctx(tmp_path, answers=["1:tok", "n"])
    out = setup.TelegramStep().run(ctx)
    assert not out.ok and "did not arrive" in out.message and out.fix
    assert not ctx.settings().env_file.exists()


def test_default_steps_telegram_after_gmail():
    names = [type(s).__name__ for s in setup.default_steps()]
    assert names[-3:-1] == ["GmailStep", "TelegramStep"]


# --- background service step -----------------------------------------------------------------

MAILMIND_BIN = "/home/me/.local/bin/mailmind"
CLAUDE_BIN = "/opt/claude/bin/claude"


def svc_ctx(tmp_path, answers=("y",), platform="linux", rules=None, config=None, env=None):
    runner = FakeRunner(rules)
    bins = {"mailmind": MAILMIND_BIN, "claude": CLAUDE_BIN}
    ctx = make_ctx(
        tmp_path,
        answers=answers,
        env=env if env is not None else dict(TG_ENV),
        which=bins.get,
        runner=runner,
        platform=platform,
    )
    write_config(
        ctx, tmp_path, config if config is not None else '[llm]\nbackend = "claude-code"\n'
    )
    return ctx, runner


LINUX_NOT_RUNNING = {("systemctl", "--user", "is-active"): (3, "")}


def test_service_linux_installs_unit_and_starts_it(tmp_path):
    ctx, runner = svc_ctx(tmp_path)
    step = setup.ServiceStep()
    assert not step.is_done(ctx)
    out = step.run(ctx)
    assert out.ok and not out.skipped
    unit = tmp_path / "home" / ".config" / "systemd" / "user" / "mailmind.service"
    text = unit.read_text()
    config = str(ctx.config_path.resolve())
    assert f'ExecStart="{MAILMIND_BIN}" "--config" "{config}" "run"' in text
    assert 'Environment="PATH=/opt/claude/bin:/home/me/.local/bin:' in text
    assert "WantedBy=default.target" in text
    assert "1:tok" not in text and "EnvironmentFile" not in text
    assert runner.ran("systemctl", "--user", "daemon-reload")
    assert runner.ran("systemctl", "--user", "enable", "--now", "mailmind")
    assert runner.calls.index(["systemctl", "--user", "daemon-reload"]) < runner.calls.index(
        ["systemctl", "--user", "enable", "--now", "mailmind"]
    )
    assert "journalctl --user -u mailmind -f" in ctx.io.text
    assert "systemctl --user stop mailmind" in ctx.io.text
    assert "loginctl enable-linger" in ctx.io.text  # linger not reported as on
    assert not runner.ran("sudo")
    assert step.is_done(ctx)


def test_service_linux_no_linger_note_when_linger_on(tmp_path):
    rules = {("loginctl", "show-user"): (0, "yes\n")}
    ctx, _ = svc_ctx(tmp_path, rules=rules)
    assert setup.ServiceStep().run(ctx).ok
    assert "enable-linger" not in ctx.io.text


def test_service_linux_done_needs_unit_enabled_and_active(tmp_path):
    ctx, _ = svc_ctx(tmp_path)
    step = setup.ServiceStep()
    assert not step.is_done(ctx)  # no unit file
    assert step.run(ctx).ok
    assert step.is_done(ctx)
    ctx.run_cmd = FakeRunner({("systemctl", "--user", "is-enabled"): (1, "disabled")})
    assert not step.is_done(ctx)
    ctx.run_cmd = FakeRunner(LINUX_NOT_RUNNING)
    assert not step.is_done(ctx)


def _append(path, text):
    path.write_text((path.read_text() if path.exists() else "") + text)


@pytest.mark.parametrize("platform", ["linux", "darwin"])
@pytest.mark.parametrize("change", ["llm", "env", "other config", "unit"])
def test_service_rerun_after_a_change_reinstalls_the_running_service(tmp_path, platform, change):
    rules = {("launchctl", "print"): (0, "state = running")}
    ctx, runner = svc_ctx(tmp_path, answers=["y", "y"], platform=platform, rules=rules)
    step = setup.ServiceStep()
    installed = step._plist_file(ctx) if platform == "darwin" else step._unit_file(ctx)
    assert step.run(ctx).ok
    assert step.is_done(ctx)  # nothing changed: skipped

    if change == "llm":
        setup.update_config(ctx.config_path, "llm", {"backend": "api"})
    elif change == "env":
        _append(ctx.settings().env_file, "ANTHROPIC_API_KEY=new\n")
    elif change == "other config":
        other = ctx.config_path.with_name("other.toml")
        other.write_text(ctx.config_path.read_text())
        ctx.config_path = other
    else:
        installed.write_text("edited")
    assert not step.is_done(ctx)
    assert "reinstalled and restarted" in ctx.io.text

    runner.calls.clear()
    assert setup.run_wizard(ctx, [step]) == 0
    if platform == "darwin":
        assert runner.ran("launchctl", "bootout") and runner.ran("launchctl", "bootstrap")
    else:
        assert runner.ran("systemctl", "--user", "restart", "mailmind")
    assert step.is_done(ctx)


def test_service_restart_applies_changed_settings_so_init_skips(tmp_path):
    ctx, _ = svc_ctx(tmp_path)
    step = setup.ServiceStep()
    assert step.run(ctx).ok
    _append(ctx.config_path, "\n# edited\n")
    assert not step.is_done(ctx)
    assert step.restart(ctx).ok
    assert step.is_done(ctx)


def test_service_declined_reinstall_says_old_settings_stay(tmp_path):
    ctx, runner = svc_ctx(tmp_path, answers=["y", "n"])
    step = setup.ServiceStep()
    assert step.run(ctx).ok
    _append(ctx.config_path, "\n# edited\n")
    runner.calls.clear()
    out = step.run(ctx)
    assert out.skipped and "keeps its old settings" in out.message
    assert not runner.ran("systemctl", "--user", "restart")


def test_service_linux_not_running_shows_logs_and_fix(tmp_path):
    rules = {
        **LINUX_NOT_RUNNING,
        ("journalctl",): (0, "mailmind[1]: error: MAILMIND_TELEGRAM_TOKEN must be set\n"),
    }
    ctx, runner = svc_ctx(tmp_path, rules=rules)
    out = setup.ServiceStep().run(ctx)
    assert not out.ok and "not running" in out.message
    assert "MAILMIND_TELEGRAM_TOKEN must be set" in ctx.io.text
    assert "rerun mailmind init" in out.fix
    assert runner.ran("journalctl", "--user", "-u", "mailmind")


def test_service_linux_systemctl_failure(tmp_path):
    rules = {("systemctl", "--user", "daemon-reload"): (1, "Failed to connect to bus")}
    ctx, _ = svc_ctx(tmp_path, rules=rules)
    out = setup.ServiceStep().run(ctx)
    assert not out.ok and "Failed to connect to bus" in out.message and out.fix


def test_service_api_backend_path_has_no_claude_dir(tmp_path):
    ctx, _ = svc_ctx(tmp_path, config='[llm]\nbackend = "api"\n')
    assert setup.ServiceStep().run(ctx).ok
    text = setup.ServiceStep()._unit_file(ctx).read_text()
    assert "/opt/claude/bin" not in text and "/home/me/.local/bin" in text


def test_service_claude_path_with_env_uses_program_dir(tmp_path):
    cfg = '[llm]\nbackend = "claude-code"\nclaude_path = "CLAUDE_CONFIG_DIR=/x /srv/c/claude"\n'
    ctx, _ = svc_ctx(tmp_path, config=cfg)
    settings = ctx.settings()
    assert setup.service_path(ctx, settings, MAILMIND_BIN).startswith("/srv/c:/home/me/.local/bin")


def test_service_declined_is_skipped_and_wizard_prints_it(tmp_path):
    ctx, runner = svc_ctx(tmp_path, answers=["n"])
    out = setup.ServiceStep().run(ctx)
    assert out.ok and out.skipped and "mailmind --config" in out.message
    assert not setup.ServiceStep()._unit_file(ctx).exists()
    assert not runner.ran("systemctl", "--user", "enable", "--now", "mailmind")

    ctx, _ = svc_ctx(tmp_path, answers=["n"])
    assert setup.run_wizard(ctx, [setup.ServiceStep()]) == 0
    assert "Background service: skipped" in ctx.io.text


def test_service_fails_without_installed_mailmind(tmp_path):
    ctx, _ = svc_ctx(tmp_path)
    ctx.which = lambda name: None
    out = setup.ServiceStep().run(ctx)
    assert not out.ok and "uv tool install" in out.fix


def test_service_macos_writes_plist_without_secrets_and_bootstraps(tmp_path):
    rules = {("launchctl", "print"): [(113, "not found"), (0, "\tstate = running\n")]}
    ctx, runner = svc_ctx(tmp_path, platform="darwin", rules=rules)
    step = setup.ServiceStep()
    assert not step.is_done(ctx)
    out = step.run(ctx)
    assert out.ok
    plist_file = tmp_path / "home" / "Library" / "LaunchAgents" / "com.mailmind.plist"
    raw = plist_file.read_bytes()
    data = plistlib.loads(raw)
    assert data["Label"] == "com.mailmind"
    assert data["ProgramArguments"] == [
        MAILMIND_BIN,
        "--config",
        str(ctx.config_path.resolve()),
        "run",
    ]
    assert set(data["EnvironmentVariables"]) == {"PATH"}
    assert data["EnvironmentVariables"]["PATH"].startswith("/opt/claude/bin:")
    assert data["RunAtLoad"] and data["KeepAlive"]
    assert b"1:tok" not in raw and b"TELEGRAM" not in raw
    assert runner.ran("launchctl", "bootstrap", "gui/501", str(plist_file))
    assert not runner.ran("launchctl", "load")
    assert not runner.ran("launchctl", "bootout")
    assert "tail -f" in ctx.io.text and "launchctl bootout gui/501/com.mailmind" in ctx.io.text
    assert step.is_done(ctx)


def test_service_macos_falls_back_to_load(tmp_path):
    rules = {
        ("launchctl", "print"): [(113, ""), (0, "state = running")],
        ("launchctl", "bootstrap"): (5, "Bootstrap failed: 5: Input/output error"),
    }
    ctx, runner = svc_ctx(tmp_path, platform="darwin", rules=rules)
    assert setup.ServiceStep().run(ctx).ok
    plist_file = setup.ServiceStep()._plist_file(ctx)
    assert runner.ran("launchctl", "load", "-w", str(plist_file))


def test_service_macos_not_running_shows_log_tail(tmp_path):
    rules = {("launchctl", "print"): (0, "state = spawn scheduled")}
    ctx, runner = svc_ctx(tmp_path, platform="darwin", rules=rules)
    log = setup.ServiceStep()._log_file(ctx)
    log.parent.mkdir(parents=True)
    log.write_text("".join(f"line {i}\n" for i in range(30)) + "error: no Gmail token\n")
    out = setup.ServiceStep().run(ctx)
    assert not out.ok and "not running" in out.message and out.fix
    assert "error: no Gmail token" in ctx.io.text and "line 5\n" not in ctx.io.text
    assert runner.ran("launchctl", "bootout", "gui/501/com.mailmind")  # was loaded: reloaded


def test_service_unsupported_platform_prints_manual_instructions(tmp_path):
    ctx, runner = svc_ctx(tmp_path, platform="win32")
    step = setup.ServiceStep()
    assert not step.is_done(ctx)
    out = step.run(ctx)
    assert out.ok and out.skipped
    assert "run" in ctx.io.text and "--config" in ctx.io.text
    assert runner.calls == []


def test_default_steps_service_is_last():
    assert type(setup.default_steps()[-1]).__name__ == "ServiceStep"


# --- end to end: clean machine ---------------------------------------------------------------


def clean_machine_ctx(tmp_path, monkeypatch, answers, tty=True):
    """A context for a clean home: nothing exists yet, every external system is a fake."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    authorized = []

    def gmail(settings, interactive):
        if not authorized and not interactive:
            raise RuntimeError("no token yet")
        assert settings.credentials_file.is_file()
        authorized.append(True)
        return "me@example.com"

    bins = {"mailmind": MAILMIND_BIN, "claude": CLAUDE_BIN}
    ctx = make_ctx(
        tmp_path,
        answers=answers,
        tty=tty,
        which=bins.get,
        llm=_llm_working_for("claude-code"),  # fails until the wizard saves a backend
        gmail=gmail,
        telegram=fake_telegram(),
    )
    return ctx, authorized


def test_wizard_end_to_end_from_clean_home_then_rerun_skips_everything(tmp_path, monkeypatch):
    client = _client_file(tmp_path / "client_secret_1.json")
    answers = [
        "1",  # Claude Code login
        str(client),  # downloaded OAuth client JSON
        "1234:bot-secret",  # BotFather token (hidden prompt)
        "y",  # test message arrived
        "y",  # install the service
    ]
    ctx, authorized = clean_machine_ctx(tmp_path, monkeypatch, answers)
    assert not ctx.config_path.exists()

    assert setup.run_wizard(ctx) == 0
    text = ctx.io.text
    for name in ("Config, data directory and database", "Claude backend", "Gmail access"):
        assert f"  {name}: done" in text
    for name in ("Telegram bot", "Background service"):
        assert f"  {name}: done" in text
    assert "skipped" not in text.split("Summary:")[1]
    assert text.rstrip().endswith("All set.")
    assert not ctx.io.answers  # every scripted answer was consumed by a prompt
    assert authorized
    data = tmp_path / "home" / ".local" / "share" / "mailmind"
    assert (data / "mailmind.db").is_file()
    assert stat.S_IMODE((data / "credentials.json").stat().st_mode) == 0o600
    assert tomllib.loads(ctx.config_path.read_text())["llm"] == {"backend": "claude-code"}
    env_file = ctx.settings().env_file
    assert "MAILMIND_TELEGRAM_CHAT_ID=42" in env_file.read_text()
    assert setup.ServiceStep()._unit_file(ctx).is_file()

    # A rerun (even without a terminal) finds everything working and changes nothing.
    ctx.io.tty = False
    ctx.io.out.clear()
    ctx.io.prompts.clear()
    before = [p.read_bytes() for p in (ctx.config_path, env_file)]
    assert setup.run_wizard(ctx) == 0
    assert ctx.io.text.count("skipped (already done)") == 5
    assert not ctx.io.prompts
    assert [p.read_bytes() for p in (ctx.config_path, env_file)] == before


def test_walkthrough_doc_quotes_the_wizard_text():
    doc = (Path(__file__).parent.parent / "docs" / "setup-walkthrough.md").read_text()
    intro = setup.CLAUDE_INTRO.split("{env_file}")[0]
    for text in (intro, setup.GMAIL_WALKTHROUGH, setup.BOTFATHER_WALKTHROUGH):
        assert text.strip() in doc
    for step in setup.default_steps():
        assert f"] {step.name}" in doc
    for prompt in (
        "Which one should mailmind use? [1-2, default 1]: ",
        "Path of the downloaded JSON file (empty to stop): ",
        "Telegram bot token (input hidden): ",
        "Did the message 'mailmind test message' arrive in Telegram? [Y/n] ",
        "Install and start it now? [Y/n] ",
    ):
        assert prompt in doc


def test_set_toml_keys_replaces_multiline_values():
    text = (
        'data_dir = "/d"\n[llm]\nbackend = """multi\n[not a header]\nline"""\n'
        "x = [\n  1,\n]\n[other]\na = 1\n"
    )
    out = setup.set_toml_keys(text, "llm", {"backend": "api"})
    assert tomllib.loads(out) == {
        "data_dir": "/d",
        "llm": {"backend": "api", "x": [1]},
        "other": {"a": 1},
    }


def test_set_toml_keys_inline_table_fails_clearly():
    text = 'llm = {backend = "x"}\n'
    with pytest.raises(ValueError, match="inline tables and dotted keys"):
        setup.set_toml_keys(text, "llm", {"backend": "api"})


# --- restart ---------------------------------------------------------------------------------


def test_restart_linux_restarts_unit(tmp_path):
    ctx, runner = svc_ctx(tmp_path, rules={("journalctl",): (0, "started ok\n")})
    step = setup.ServiceStep()
    unit = step._unit_file(ctx)
    unit.parent.mkdir(parents=True)
    unit.write_text("[Service]\n")
    out = step.restart(ctx)
    assert out.ok and "restarted" in out.message
    assert runner.ran("systemctl", "--user", "restart", "mailmind")
    assert "started ok" in ctx.io.text


def test_restart_linux_not_running_fails_with_logs(tmp_path):
    rules = {**LINUX_NOT_RUNNING, ("journalctl",): (0, "boom\n")}
    ctx, _ = svc_ctx(tmp_path, rules=rules)
    step = setup.ServiceStep()
    unit = step._unit_file(ctx)
    unit.parent.mkdir(parents=True)
    unit.write_text("[Service]\n")
    out = step.restart(ctx)
    assert not out.ok and "not running" in out.message
    assert "boom" in ctx.io.text


def test_restart_without_service_points_to_init(tmp_path):
    for platform in ("linux", "darwin"):
        ctx, runner = svc_ctx(tmp_path, platform=platform)
        out = setup.ServiceStep().restart(ctx)
        assert not out.ok and "mailmind init" in out.fix and "mailmind run" in out.fix
        assert runner.calls == []


def _mac_plist(ctx):
    plist = setup.ServiceStep()._plist_file(ctx)
    plist.parent.mkdir(parents=True)
    plist.write_text("<plist/>")
    return plist


def test_restart_macos_not_loaded_bootstraps(tmp_path):
    rules = {("launchctl", "print"): [(113, ""), (0, "state = running")]}
    ctx, runner = svc_ctx(tmp_path, platform="darwin", rules=rules)
    plist = _mac_plist(ctx)
    out = setup.ServiceStep().restart(ctx)
    assert out.ok
    assert runner.ran("launchctl", "bootstrap", "gui/501", str(plist))
    assert not runner.ran("launchctl", "bootout")
    assert not runner.ran("launchctl", "kickstart")


def test_restart_macos_loaded_boots_out_then_bootstraps(tmp_path):
    rules = {("launchctl", "print"): (0, "state = running")}
    ctx, runner = svc_ctx(tmp_path, platform="darwin", rules=rules)
    plist = _mac_plist(ctx)
    assert setup.ServiceStep().restart(ctx).ok
    assert runner.calls.index(["launchctl", "bootout", "gui/501/com.mailmind"]) < (
        runner.calls.index(["launchctl", "bootstrap", "gui/501", str(plist)])
    )


def test_restart_macos_load_failure_and_not_running(tmp_path):
    rules = {
        ("launchctl", "print"): (113, ""),
        ("launchctl", "bootstrap"): (5, "nope"),
        ("launchctl", "load"): (5, "nope2"),
    }
    ctx, _ = svc_ctx(tmp_path, platform="darwin", rules=rules)
    _mac_plist(ctx)
    out = setup.ServiceStep().restart(ctx)
    assert not out.ok and "nope2" in out.message
    ctx, _ = svc_ctx(tmp_path / "b", platform="darwin", rules={("launchctl", "print"): (0, "")})
    _mac_plist(ctx)
    out = setup.ServiceStep().restart(ctx)
    assert not out.ok and "not running" in out.message


def test_restart_unsupported_platform(tmp_path):
    ctx, runner = svc_ctx(tmp_path, platform="win32")
    assert not setup.ServiceStep().restart(ctx).ok
    assert runner.calls == []
