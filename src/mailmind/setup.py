"""`mailmind init`: a guided setup wizard made of small, rerunnable steps.

Each step knows whether it is already done (then it is skipped, so rerunning init changes
nothing that works) and how to run itself; it returns ok, or failed with a fix hint. All
prompts go through an injectable IO object so tests drive them without a terminal.
"""

from __future__ import annotations

import dataclasses
import getpass
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from . import db
from .config import EXAMPLE_CONFIG, Settings, load_settings, update_env_file
from .llm import LLMError, make_llm, parse_claude_command
from .telegram import TelegramClient, TelegramError


@dataclass
class IO:
    """Terminal access; tests replace the callables."""

    input: Callable[[str], str] = input
    getpass: Callable[[str], str] = getpass.getpass
    print: Callable[[str], None] = print
    isatty: Callable[[], bool] = lambda: sys.stdin.isatty() and sys.stdout.isatty()


def _default_gmail_profile(settings: Settings, interactive: bool) -> str:
    """Load (or, if interactive, create) the Gmail token and return the account's address."""
    from .gmail import RestGmailClient, load_credentials

    creds = load_credentials(settings.credentials_file, settings.token_path, interactive)
    return RestGmailClient.from_credentials(creds).profile_email()


@dataclass
class Context:
    config_path: Path
    io: IO = field(default_factory=IO)
    env: Mapping[str, str] = field(default_factory=lambda: os.environ)
    # make_llm(settings) -> LLM; tests pass a fake so no real claude/API is used
    make_llm: Callable[[Settings], Any] = make_llm
    which: Callable[[str], str | None] = shutil.which
    # gmail_profile(settings, interactive) -> email address; raises on any failure
    gmail_profile: Callable[[Settings, bool], str] = _default_gmail_profile
    # telegram_client(token) -> TelegramClient-like; tests pass a fake
    telegram_client: Callable[[str], Any] = TelegramClient
    clock: Callable[[], float] = time.monotonic
    telegram_wait: int = 120  # seconds to wait for the owner's first message to the bot

    def settings(self) -> Settings:
        return load_settings(self.config_path, self.env)

    def say(self, text: str = "") -> None:
        self.io.print(text)

    def ask(self, prompt: str) -> str:
        try:
            return self.io.input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            self.io.print("")
            return ""


@dataclass(frozen=True)
class Outcome:
    ok: bool
    message: str = ""
    fix: str = ""


def ok(message: str = "") -> Outcome:
    return Outcome(True, message)


def failed(message: str, fix: str = "") -> Outcome:
    return Outcome(False, message, fix)


class Step(Protocol):
    name: str
    interactive: bool  # needs prompts (so a terminal) when it has to run

    def is_done(self, ctx: Context) -> bool: ...

    def run(self, ctx: Context) -> Outcome: ...


# --- config file editing ---------------------------------------------------------------------

_HEADER = re.compile(r"^\s*\[([^\[\]]+)\]\s*(#.*)?$")


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)  # a JSON string is a valid TOML basic string


def set_toml_keys(text: str, section: str, values: Mapping[str, str]) -> str:
    """Set string keys in one [section] of TOML text, keeping every other line and comment.

    Replaces an existing `key = ...` line in the section, else adds the key after the
    section's last non-blank line; adds the section at the end if it is missing. Raises
    ValueError if the result is not valid TOML (the caller then leaves the file alone).
    """
    lines = text.splitlines()
    remaining = dict(values)
    start = next(
        (
            i
            for i, line in enumerate(lines)
            if (m := _HEADER.match(line)) and m.group(1).strip() == section
        ),
        None,
    )
    if start is None:
        while lines and not lines[-1].strip():
            lines.pop()
        if lines:
            lines.append("")
        lines.append(f"[{section}]")
        lines.extend(f"{k} = {_toml_string(v)}" for k, v in remaining.items())
    else:
        end = next(
            (i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")),
            len(lines),
        )
        for i in range(start + 1, end):
            m = re.match(r"^\s*([A-Za-z0-9_-]+)\s*=", lines[i])
            if m and m.group(1) in remaining:
                key = m.group(1)
                lines[i] = f"{key} = {_toml_string(remaining.pop(key))}"
        last = start
        for i in range(start + 1, end):
            if lines[i].strip():
                last = i
        new = [f"{k} = {_toml_string(v)}" for k, v in remaining.items()]
        lines[last + 1 : last + 1] = new
    out = "\n".join(lines) + "\n"
    try:
        tomllib.loads(out)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"could not update [{section}] in the config: {exc}") from None
    return out


def _write_private(path: Path, data: bytes, mode: int | None = None) -> None:
    """Atomic write; keeps the existing file mode unless `mode` is given (new files: 0600)."""
    if mode is None:
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def update_config(path: Path, section: str, values: Mapping[str, str]) -> None:
    text = path.read_text() if path.exists() else ""
    _write_private(path, set_toml_keys(text, section, values).encode())


# --- step 1: config, data dir, database ------------------------------------------------------


class ConfigStep:
    name = "Config, data directory and database"
    interactive = False

    def is_done(self, ctx: Context) -> bool:
        if not ctx.config_path.is_file():
            return False
        try:
            settings = ctx.settings()
            if not settings.db_path.is_file():
                return False
            conn = sqlite3.connect(f"{settings.db_path.as_uri()}?mode=ro", uri=True)
            try:
                return db.schema_version(conn) == len(db.MIGRATIONS)
            finally:
                conn.close()
        except (ValueError, OSError, sqlite3.Error):
            return False

    def run(self, ctx: Context) -> Outcome:
        cfg = ctx.config_path
        if not cfg.exists():
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(EXAMPLE_CONFIG)
            ctx.say(f"Wrote example config: {cfg}")
        else:
            ctx.say(f"Config exists: {cfg} (kept as is)")
        try:
            settings = ctx.settings()
        except (ValueError, tomllib.TOMLDecodeError) as exc:
            return failed(
                f"the config file is invalid: {exc}", f"fix {cfg} and rerun mailmind init"
            )
        try:
            settings.data_dir.mkdir(parents=True, exist_ok=True)
            conn = db.connect(settings.db_path)
            version = db.schema_version(conn)
            conn.close()
        except (OSError, sqlite3.Error) as exc:
            return failed(
                f"could not create the database {settings.db_path}: {exc}",
                "check that data_dir in the config points to a writable directory",
            )
        return ok(f"Database ready: {settings.db_path} (schema v{version})")


# --- step 2: Claude backend ------------------------------------------------------------------

PROBE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
}


def probe_llm(ctx: Context, settings: Settings) -> None:
    """One tiny structured call; raises LLMError with the cause on failure."""
    llm = ctx.make_llm(settings)
    out = llm.complete_json(
        model=settings.triage_model,
        system="You are a connectivity check. Answer with ok = true.",
        user="Reply with ok = true.",
        tool_name="record_check",
        schema=PROBE_SCHEMA,
    )
    if not isinstance(out, dict) or "ok" not in out:
        raise LLMError("the model answered, but not in the expected format")


CLAUDE_INTRO = """\
mailmind needs Claude to triage mail and answer questions. Two ways to reach it:
  - Claude subscription login: install Claude Code (https://claude.com/claude-code), run
    `claude` once in a terminal and log in. Usage counts against your plan's limits.
  - API key: set ANTHROPIC_API_KEY (API billing; create one at
    https://console.anthropic.com/ under API keys) in your environment or in {env_file}.
"""

API_FIX = (
    "check ANTHROPIC_API_KEY (console.anthropic.com -> API keys), your network and API "
    "credit, then rerun mailmind init"
)
CLAUDE_FIX = (
    "run `{cmd}` once in a terminal and log in (or fix [llm] claude_path), then rerun mailmind init"
)


class ClaudeStep:
    name = "Claude backend"
    interactive = True

    def is_done(self, ctx: Context) -> bool:
        try:
            probe_llm(ctx, ctx.settings())
        except (LLMError, ValueError):
            return False
        return True

    def _options(self, ctx: Context, settings: Settings) -> list[tuple[str, str, str | None]]:
        """(label, backend, claude_path to write or None) for each backend found."""
        opts: list[tuple[str, str, str | None]] = []
        if settings.secrets.anthropic_api_key:
            opts.append(("API key (ANTHROPIC_API_KEY is set)", "api", None))
        if settings.claude_path:
            opts.append((f"Claude Code login via `{settings.claude_path}`", "claude-code", None))
        elif ctx.which("claude"):
            opts.append(("Claude Code login (`claude` found on PATH)", "claude-code", None))
        return opts

    def run(self, ctx: Context) -> Outcome:
        settings = ctx.settings()
        ctx.say(CLAUDE_INTRO.format(env_file=settings.env_file))
        opts = self._options(ctx, settings)
        for n, (label, _, _) in enumerate(opts, 1):
            ctx.say(f"  {n}) {label}")
        custom = len(opts) + 1
        ctx.say(
            f"  {custom}) Enter a Claude Code command ([llm] claude_path), e.g. "
            '"CLAUDE_CONFIG_DIR=~/.claude-personal claude"'
        )
        default = "1" if opts else str(custom)
        while True:
            answer = ctx.ask(f"Which one should mailmind use? [1-{custom}, default {default}]: ")
            answer = answer or default
            if answer.isdigit() and 1 <= int(answer) <= custom:
                break
            ctx.say(f"Please answer with a number from 1 to {custom}.")
        choice = int(answer)
        if choice == custom:
            cmd = ctx.ask("Claude Code command: ")
            if not cmd:
                return failed(
                    "no Claude backend chosen",
                    "set ANTHROPIC_API_KEY or install Claude Code and log in, then rerun "
                    "mailmind init",
                )
            try:
                parse_claude_command(cmd)
            except ValueError as exc:
                return failed(str(exc), "enter the command as you would type it in a shell")
            backend, claude_path = "claude-code", cmd
        else:
            _, backend, claude_path = opts[choice - 1]
        trial = dataclasses.replace(
            settings, llm_backend=backend, claude_path=claude_path or settings.claude_path
        )
        ctx.say("Checking with one tiny Claude call...")
        try:
            probe_llm(ctx, trial)
        except LLMError as exc:
            fix = (
                API_FIX
                if backend == "api"
                else CLAUDE_FIX.format(cmd=trial.claude_path or "claude")
            )
            return failed(f"the Claude check failed: {exc}", fix)
        values = {"backend": backend}
        if claude_path:
            values["claude_path"] = claude_path
        try:
            update_config(ctx.config_path, "llm", values)
        except (ValueError, OSError) as exc:
            return failed(
                str(exc), f"set [llm] backend = {backend!r} in {ctx.config_path} yourself"
            )
        return ok(f"Claude works; saved [llm] backend = {backend!r} to {ctx.config_path}")


# --- step 3: Gmail ---------------------------------------------------------------------------

GMAIL_WALKTHROUGH = """\
mailmind reads your Gmail read-only (scope https://www.googleapis.com/auth/gmail.readonly).
Google needs an OAuth client that belongs to you. In a browser:

 1. Open https://console.cloud.google.com/ and sign in with the Gmail account to triage.
    Top bar project picker -> "New project" -> any name (e.g. mailmind) -> "Create";
    then select that project in the picker.
 2. Menu -> "APIs & Services" -> "Library" -> search "Gmail API" -> open it -> "Enable".
 3. Menu -> "APIs & Services" -> "OAuth consent screen" (newer consoles: "Google Auth
    Platform" -> "Branding") -> "Get started": app name mailmind, your address as support
    and contact email, Audience "External", agree and "Create".
    Then "Audience" -> "Test users" -> "Add users" -> add your own Gmail address -> "Save".
    (While the app is in "Testing", only test users can authorize it.)
 4. "Data Access" -> "Add or remove scopes" -> tick ".../auth/gmail.readonly" -> "Update"
    -> "Save" (optional: mailmind asks for this scope anyway).
 5. Menu -> "APIs & Services" -> "Credentials" (or "Clients") -> "Create credentials" ->
    "OAuth client ID" -> Application type "Desktop app" -> name mailmind -> "Create".
 6. In the dialog click "Download JSON" (or the download icon next to the client later).
    The file is named like client_secret_....json.
"""


def check_client_json(path: Path) -> str | None:
    """None if `path` is a Desktop-app OAuth client file, else what is wrong with it."""
    if not path.is_file():
        return f"no file at {path}"
    try:
        data = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, ValueError):
        return f"{path} is not a JSON file"
    if not isinstance(data, dict):
        return f"{path} is not an OAuth client file"
    if "web" in data:
        return (
            f"{path} is a 'Web application' client; create an OAuth client ID of type "
            "'Desktop app' instead (step 5)"
        )
    if "installed" not in data or not isinstance(data["installed"], dict):
        return f"{path} is not an OAuth client file (expected the 'Download JSON' file of step 6)"
    if not data["installed"].get("client_id"):
        return f"{path} has no client_id"
    return None


def copy_private(src: Path, dest: Path) -> None:
    _write_private(dest, src.read_bytes(), mode=0o600)


class GmailStep:
    name = "Gmail access"
    interactive = True

    def is_done(self, ctx: Context) -> bool:
        try:
            email = ctx.gmail_profile(ctx.settings(), False)
        except Exception:  # no/invalid token, refresh or network failure
            return False
        ctx.say(f"Authorized as {email}")
        return True

    def _get_client_file(self, ctx: Context, dest: Path) -> Outcome | None:
        if dest.is_file() and check_client_json(dest) is None:
            answer = ctx.ask(f"Found an OAuth client file at {dest}. Use it? [Y/n] ")
            if answer.lower() in ("", "y", "yes"):
                return None
        ctx.say(GMAIL_WALKTHROUGH)
        while True:
            raw = ctx.ask("Path of the downloaded JSON file (empty to stop): ")
            if not raw:
                return failed(
                    "no OAuth client file given",
                    "download the Desktop app client JSON (steps above), then rerun mailmind init",
                )
            src = Path(raw.strip("'\"")).expanduser()
            problem = check_client_json(src)
            if problem is None:
                break
            ctx.say(f"That does not work: {problem}")
        try:
            if src.resolve() != dest.resolve():
                copy_private(src, dest)
            else:
                os.chmod(dest, 0o600)
        except OSError as exc:
            return failed(f"could not copy it to {dest}: {exc}", "check the data_dir permissions")
        ctx.say(f"Copied to {dest} (mode 0600).")
        return None

    def run(self, ctx: Context) -> Outcome:
        settings = ctx.settings()
        dest = settings.credentials_file
        problem = self._get_client_file(ctx, dest)
        if problem is not None:
            return problem
        ctx.say(
            "Opening the browser for Google sign-in. Choose your account; Google warns that the "
            'app is not verified: click "Continue" (it is your own app), then allow read access.'
        )
        try:
            email = ctx.gmail_profile(settings, True)
        except Exception as exc:
            detail = str(exc) or type(exc).__name__
            return failed(
                f"Gmail authorization failed: {detail}",
                "make sure your address is a test user (step 3) and the Gmail API is enabled "
                f"(step 2); if an old token is stale, delete {settings.token_path}; then rerun "
                "mailmind init",
            )
        return ok(f"Authorized as {email} (read-only). Token saved: {settings.token_path}")


# --- step 4: Telegram ------------------------------------------------------------------------

BOTFATHER_WALKTHROUGH = """\
mailmind talks to you through a Telegram bot that belongs to you. Create it in the
Telegram app (phone or desktop):

 1. Search for "BotFather" (the official bot has a blue check mark) and open the chat.
 2. Send /newbot
 3. BotFather asks for a name: this is the display name, anything you like (e.g. mailmind).
 4. BotFather asks for a username: it must be unique and end in "bot" (for example
    jane_mailmind_bot). If it is taken, BotFather says so; just try another one.
 5. BotFather replies "Done! ..." with a line "Use this token to access the HTTP API:"
    followed by a token like 123456789:ABCdef... Copy that token (tap it to copy).
    Treat it like a password: anyone who has it controls the bot.
"""

MESSAGE_FIX = (
    "open your bot in Telegram (the link BotFather gave you), press Start or send any "
    "message, then rerun mailmind init"
)


@dataclass
class TelegramLink:
    token: str
    chat_id: int | None  # None: several chats were seen and none could be chosen
    username: str = ""


def _pick_chat(ctx: Context, chats: dict[int, str]) -> int | None:
    ids = list(chats)
    if len(ids) == 1:
        return ids[0]
    if not ctx.io.isatty():
        return None
    for n, cid in enumerate(ids, 1):
        ctx.say(f"  {n}) {cid}  {chats[cid]}".rstrip())
    answer = ctx.ask(f"Which chat should mailmind use? [1-{len(ids)}]: ")
    if answer.isdigit() and 1 <= int(answer) <= len(ids):
        return ids[int(answer) - 1]
    return None


def find_telegram_chat(ctx: Context, settings: Settings, wait: int) -> TelegramLink | Outcome:
    """Get the bot token (env/env file, else asked hidden), check it with getMe, wait for a
    message to the bot and return the token with the chat it came from. Saves nothing."""
    token = settings.secrets.telegram_token
    if not token:
        try:
            token = ctx.io.getpass("Telegram bot token (input hidden): ").strip()
        except (EOFError, KeyboardInterrupt):
            ctx.say("")
            token = ""
        if not token:
            return failed(
                "no bot token given",
                "get a token from BotFather in Telegram (/newbot, or /token for an existing "
                "bot), then rerun",
            )
    client = ctx.telegram_client(token)
    try:
        bot = client.get_me()
    except TelegramError as exc:
        return failed(
            f"the bot token was not accepted ({exc})",
            "copy the whole token from BotFather again (digits, a colon, then letters), with "
            "no spaces, or ask BotFather for /token; then rerun",
        )
    username = bot.get("username") or ""
    if username:
        ctx.say(f"Bot: @{username}")
    ctx.say(
        f"Now open your bot in Telegram{f' (t.me/{username})' if username else ''}, press "
        f"Start and send it any message, e.g. hello. Waiting up to {wait}s (Ctrl-C to stop)..."
    )
    deadline = ctx.clock() + wait
    seen: dict[int, str] = {}
    offset = None
    try:
        while ctx.clock() < deadline:
            for upd in client.get_updates(offset, timeout=min(10, wait)):
                offset = upd.get("update_id", 0) + 1
                chat = (upd.get("message") or {}).get("chat") or {}
                if chat.get("id") is not None and chat["id"] not in seen:
                    who = chat.get("title") or chat.get("username") or chat.get("first_name") or ""
                    seen[chat["id"]] = f"({chat.get('type', '?')} {who})".replace(" )", ")")
                    ctx.say(f"chat id: {chat['id']}  {seen[chat['id']]}".rstrip())
    except KeyboardInterrupt:
        pass
    except TelegramError as exc:
        return failed(f"could not read messages from Telegram: {exc}", "check your network, rerun")
    if not seen:
        return failed(
            f"no message reached the bot within {wait}s",
            MESSAGE_FIX + " (a bot only sees messages sent to it after it exists)",
        )
    return TelegramLink(token, _pick_chat(ctx, seen), username)


def save_telegram(settings: Settings, link: TelegramLink) -> None:
    update_env_file(
        settings.env_file,
        {"MAILMIND_TELEGRAM_TOKEN": link.token, "MAILMIND_TELEGRAM_CHAT_ID": str(link.chat_id)},
    )


class TelegramStep:
    name = "Telegram bot"
    interactive = True

    def is_done(self, ctx: Context) -> bool:
        try:
            sec = ctx.settings().secrets
            if not sec.telegram_token or not sec.telegram_chat_id:
                return False
            bot = ctx.telegram_client(sec.telegram_token).get_me()
        except (ValueError, TelegramError, OSError):
            return False
        ctx.say(f"Telegram bot @{bot.get('username', '?')}, chat {sec.telegram_chat_id}")
        return True

    def run(self, ctx: Context) -> Outcome:
        settings = ctx.settings()
        if not settings.secrets.telegram_token:
            ctx.say(BOTFATHER_WALKTHROUGH)
        link = find_telegram_chat(ctx, settings, ctx.telegram_wait)
        if isinstance(link, Outcome):
            return link
        if link.chat_id is None:
            return failed(
                "several chats wrote to the bot and none was chosen",
                "rerun mailmind init and answer with the number of the chat to use",
            )
        ctx.say("Sending a test message to that chat...")
        try:
            ctx.telegram_client(link.token).send_message(
                link.chat_id, "mailmind test message: Telegram is set up."
            )
        except TelegramError as exc:
            return failed(
                f"could not send the test message: {exc}",
                "make sure you pressed Start in the chat with your bot (and, in a group, that "
                "the bot is a member), then rerun mailmind init",
            )
        answer = ctx.ask("Did the message 'mailmind test message' arrive in Telegram? [Y/n] ")
        if answer.lower() not in ("", "y", "yes"):
            return failed(
                "the test message did not arrive",
                "check you are looking at the right bot and chat, that the chat is not muted "
                "or blocked, then rerun mailmind init",
            )
        try:
            save_telegram(settings, link)
        except OSError as exc:
            return failed(
                f"could not save to {settings.env_file}: {exc}",
                f"add MAILMIND_TELEGRAM_CHAT_ID={link.chat_id} and your token as "
                f"MAILMIND_TELEGRAM_TOKEN to {settings.env_file} (mode 0600) yourself",
            )
        return ok(f"Telegram works; saved token and chat id to {settings.env_file} (mode 0600).")


# --- runner ----------------------------------------------------------------------------------


def default_steps() -> list[Step]:
    return [ConfigStep(), ClaudeStep(), GmailStep(), TelegramStep()]


def run_wizard(ctx: Context, steps: Sequence[Step] | None = None) -> int:
    """Run steps in order, skipping done ones; stop at the first failure. Returns exit code."""
    steps = default_steps() if steps is None else steps
    status: list[tuple[str, str]] = []
    code = 0
    for n, step in enumerate(steps, 1):
        ctx.say(f"\n[{n}/{len(steps)}] {step.name}")
        if step.is_done(ctx):
            ctx.say("Already set up; skipping.")
            status.append((step.name, "skipped (already done)"))
            continue
        if step.interactive and not ctx.io.isatty():
            ctx.say(
                f"error: `mailmind init` needs a terminal to set up {step.name.lower()}; "
                "run it in an interactive terminal."
            )
            status.append((step.name, "failed (no terminal)"))
            code = 1
            break
        outcome = step.run(ctx)
        if outcome.message:
            ctx.say(outcome.message if outcome.ok else f"error: {outcome.message}")
        if not outcome.ok:
            if outcome.fix:
                ctx.say(f"fix: {outcome.fix}")
            status.append((step.name, "failed"))
            code = 1
            break
        status.append((step.name, "done"))
    status.extend((s.name, "not reached") for s in steps[len(status) :])
    ctx.say("\nSummary:")
    for name, state in status:
        ctx.say(f"  {name}: {state}")
    if code:
        ctx.say("Fix the problem above and rerun `mailmind init`; finished steps are kept.")
    else:
        ctx.say("All set.")
    return code
