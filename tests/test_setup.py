import json
import stat
import tomllib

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


def make_ctx(
    tmp_path, answers=(), tty=True, env=None, which=None, llm=None, gmail=None, telegram=None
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
    ctx = make_ctx(tmp_path, tty=False, env=TG_ENV)
    write_config(ctx, tmp_path)
    assert setup.ConfigStep().run(ctx).ok
    before = ctx.config_path.read_text()
    assert setup.run_wizard(ctx) == 0
    assert ctx.config_path.read_text() == before
    assert ctx.io.text.count("skipped (already done)") == 4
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
    assert names[-2:] == ["GmailStep", "TelegramStep"]
