"""`mailmind init`: a guided setup wizard made of small, rerunnable steps.

Each step knows whether it is already done (then it is skipped, so rerunning init changes
nothing that works) and how to run itself; it returns ok, or failed with a fix hint. All
prompts go through an injectable IO object so tests drive them without a terminal.
"""

from __future__ import annotations

import dataclasses
import getpass
import hashlib
import json
import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from . import db
from .config import EXAMPLE_CONFIG, Settings, load_settings, update_env_file
from .hub import HubTelegram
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


def run_command(argv: Sequence[str]) -> tuple[int, str]:
    """Run a command without a shell; returns (exit code, stdout + stderr)."""
    try:
        proc = subprocess.run(list(argv), capture_output=True, text=True, timeout=60, check=False)
    except FileNotFoundError:
        return 127, f"{argv[0]}: command not found"
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]}: timed out"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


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
    # run_cmd(argv) -> (exit code, output); tests pass a fake so no systemctl/launchctl runs
    run_cmd: Callable[[Sequence[str]], tuple[int, str]] = run_command
    platform: str = sys.platform
    home: Path = field(default_factory=Path.home)
    uid: int = field(default_factory=lambda: os.getuid() if hasattr(os, "getuid") else 0)
    sleep: Callable[[float], None] = time.sleep
    service_wait: float = 5.0  # seconds to let the service start before checking it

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
    skipped: bool = False  # nothing was set up: declined, or the platform is unsupported


def ok(message: str = "") -> Outcome:
    return Outcome(True, message)


def skipped(message: str = "") -> Outcome:
    return Outcome(True, message, skipped=True)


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


_KEY = re.compile(r"^\s*([A-Za-z0-9_-]+)\s*=")


def _value_end(lines: list[str], i: int) -> int:
    """Index of the last line of the (possibly multi-line) value starting on line i."""
    for j in range(i, len(lines)):
        try:
            tomllib.loads("\n".join(lines[i : j + 1]))
        except tomllib.TOMLDecodeError:
            continue
        return j
    return i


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
        i = start + 1
        end = len(lines)
        while i < len(lines):
            if lines[i].lstrip().startswith("["):
                end = i
                break
            m = _KEY.match(lines[i])
            stop = _value_end(lines, i) if m else i
            if m and m.group(1) in remaining:
                key = m.group(1)
                lines[i : stop + 1] = [f"{key} = {_toml_string(remaining.pop(key))}"]
                stop = i
            i = stop + 1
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
        raise ValueError(
            f"could not update [{section}] in the config (inline tables and dotted keys "
            f"are not supported; edit it by hand): {exc}"
        ) from None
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
            cfg.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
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
            settings.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(settings.data_dir, 0o700)
            os.chmod(cfg.parent, 0o700)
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
    message to the bot and return the token with the chat it came from. A saved token that
    Telegram rejects is replaced by asking for a new one. Saves nothing."""
    token = settings.secrets.telegram_token
    saved = bool(token)
    while True:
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
            break
        except TelegramError as exc:
            if saved and not exc.network:
                ctx.say(
                    f"The saved bot token was not accepted ({exc}). Enter a new one (BotFather: "
                    "/token)."
                )
                saved, token = False, None
                continue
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
            settings = ctx.settings()
            if settings.telegram_hub_project:
                bot = HubTelegram.connect(settings.telegram_hub_project).get_me()
                ctx.say(f"Telegram bot @{bot['username']}, through telegram-hub")
                return True
            sec = settings.secrets
            if not sec.telegram_token or not sec.telegram_chat_id:
                return False
            bot = ctx.telegram_client(sec.telegram_token).get_me()
        except (ValueError, TelegramError, OSError):
            return False
        ctx.say(f"Telegram bot @{bot.get('username', '?')}, chat {sec.telegram_chat_id}")
        return True

    def run(self, ctx: Context) -> Outcome:
        settings = ctx.settings()
        if settings.telegram_hub_project:
            try:
                HubTelegram.connect(settings.telegram_hub_project).get_me()
            except TelegramError as exc:
                return failed(
                    str(exc),
                    "check `telegram-hub status`, or remove [telegram] hub_project from the "
                    "config file to use a bot of its own; then rerun mailmind init",
                )
            return ok("Telegram works through telegram-hub.")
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


# --- step 5: background service --------------------------------------------------------------

SERVICE_NAME = "mailmind"
LAUNCHD_LABEL = "com.mailmind"
BASE_PATH = ("/usr/local/bin", "/usr/bin", "/bin")

MANUAL_SERVICE = """\
No background service is set up automatically on this platform ({platform}).
Keep `{cmd}` running yourself (e.g. in a terminal multiplexer or your OS's service manager).
See docs/guide.md, "Running".
"""

LINGER_NOTE = """\
Note: systemd stops user services when you log out, unless "linger" is on for your user.
To keep mailmind running without a login session (e.g. on a server), run once:
  sudo loginctl enable-linger {user}
"""


def _uses_claude_code(settings: Settings) -> bool:
    if settings.llm_backend == "claude-code":
        return True
    return settings.llm_backend == "auto" and not settings.secrets.anthropic_api_key


def service_path(ctx: Context, settings: Settings, mailmind: str) -> str:
    """PATH for the service: the directories of mailmind and, for the claude-code backend,
    of the claude command (launchd's and systemd's default PATH often lack both)."""
    dirs = [os.path.dirname(mailmind)]
    if _uses_claude_code(settings):
        try:
            program = parse_claude_command(settings.claude_path or "claude")[1][0]
        except ValueError:
            program = "claude"
        found = program if os.sep in program else ctx.which(program)
        if found:
            dirs.insert(0, os.path.dirname(os.path.abspath(found)))
    out: list[str] = []
    for d in [*dirs, *BASE_PATH]:
        if d and d not in out:
            out.append(d)
    return os.pathsep.join(out)


def _sd_quote(value: str, *, exec_line: bool) -> str:
    """Quote one systemd unit value; % is a specifier, and $ expands in ExecStart."""
    value = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if exec_line:
        value = value.replace("$", "$$")
    return f'"{value}"'


def systemd_unit(argv: Sequence[str], path: str) -> str:
    exec_start = " ".join(_sd_quote(a, exec_line=True) for a in argv)
    return (
        "# Written by `mailmind init`. Secrets are not here: mailmind reads its env file itself.\n"
        "[Unit]\n"
        "Description=mailmind (Gmail triage assistant)\n"
        "After=network-online.target\n"
        "\n"
        "[Service]\n"
        f"Environment={_sd_quote('PATH=' + path, exec_line=False)}\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "RestartSec=30\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def launchd_plist(argv: Sequence[str], path: str, log_file: Path) -> bytes:
    return plistlib.dumps(
        {
            "Label": LAUNCHD_LABEL,
            "ProgramArguments": list(argv),
            "EnvironmentVariables": {"PATH": path},
            "RunAtLoad": True,
            "KeepAlive": True,
            "StandardOutPath": str(log_file),
            "StandardErrorPath": str(log_file),
        }
    )


class ServiceStep:
    name = "Background service"
    interactive = True

    # --- paths and status ---

    def _unit_file(self, ctx: Context) -> Path:
        return ctx.home / ".config" / "systemd" / "user" / f"{SERVICE_NAME}.service"

    def _plist_file(self, ctx: Context) -> Path:
        return ctx.home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"

    def _log_file(self, ctx: Context) -> Path:
        return ctx.home / "Library" / "Logs" / "mailmind.log"

    def _target(self, ctx: Context) -> str:
        return f"gui/{ctx.uid}/{LAUNCHD_LABEL}"

    def _systemctl(self, ctx: Context, *args: str) -> tuple[int, str]:
        return ctx.run_cmd(["systemctl", "--user", *args])

    def _linux_running(self, ctx: Context) -> bool:
        return self._systemctl(ctx, "is-active", "--quiet", SERVICE_NAME)[0] == 0

    def _mac_running(self, ctx: Context) -> bool:
        code, out = ctx.run_cmd(["launchctl", "print", self._target(ctx)])
        return code == 0 and re.search(r"^\s*state = running\b", out, re.M) is not None

    # --- what the service runs ---

    def _command(self, ctx: Context, settings: Settings, mailmind: str) -> tuple[list[str], str]:
        """The service's argv and PATH."""
        mailmind = os.path.abspath(mailmind)
        argv = [mailmind, "--config", str(ctx.config_path.resolve()), "run"]
        return argv, service_path(ctx, settings, mailmind)

    def _stamp_file(self, settings: Settings) -> Path:
        return settings.data_dir / "service.stamp"

    def _fingerprint(self, ctx: Context, settings: Settings) -> str:
        """Hash of the files the service reads at start."""
        digest = hashlib.sha256()
        for file in (ctx.config_path, settings.env_file):
            data = file.read_bytes() if file.is_file() else b""
            digest.update(hashlib.sha256(data).digest())
        return digest.hexdigest()

    def _record_start(self, ctx: Context) -> None:
        """Remember what the service was (re)started with, for is_done."""
        try:
            settings = ctx.settings()
            stamp = self._stamp_file(settings)
            _write_private(stamp, self._fingerprint(ctx, settings).encode())
        except (ValueError, OSError):
            pass  # without a stamp, the next init just offers to reinstall

    def _is_current(self, ctx: Context) -> bool:
        """True if the installed unit is what init would write now, and the config and env
        file are unchanged since the service was last started by init or restart."""
        mailmind = ctx.which("mailmind")
        if not mailmind:
            return False
        try:
            settings = ctx.settings()
            argv, path = self._command(ctx, settings, mailmind)
            if ctx.platform == "darwin":
                installed = self._plist_file(ctx)
                expected = launchd_plist(argv, path, self._log_file(ctx))
            else:
                installed = self._unit_file(ctx)
                expected = systemd_unit(argv, path).encode()
            return installed.read_bytes() == expected and self._stamp_file(
                settings
            ).read_text() == self._fingerprint(ctx, settings)
        except (ValueError, OSError):
            return False

    def is_done(self, ctx: Context) -> bool:
        if ctx.platform.startswith("linux"):
            done = (
                self._unit_file(ctx).is_file()
                and self._systemctl(ctx, "is-enabled", "--quiet", SERVICE_NAME)[0] == 0
                and self._linux_running(ctx)
            )
        elif ctx.platform == "darwin":
            done = self._plist_file(ctx).is_file() and self._mac_running(ctx)
        else:
            return False
        if done and not self._is_current(ctx):
            ctx.say(
                "mailmind is running, but the service definition, config or env file differs "
                "from what it was started with; it has to be reinstalled and restarted."
            )
            return False
        if done:
            ctx.say("mailmind is running as a background service.")
            self._how_to(ctx)
        return done

    def _how_to(self, ctx: Context) -> None:
        if ctx.platform == "darwin":
            ctx.say(
                f"  logs: tail -f {self._log_file(ctx)}\n"
                f"  stop: launchctl bootout {self._target(ctx)}  (it starts again at login "
                f"while {self._plist_file(ctx)} exists)"
            )
        else:
            ctx.say(
                f"  logs: journalctl --user -u {SERVICE_NAME} -f\n"
                f"  stop: systemctl --user stop {SERVICE_NAME}  (stop for good: "
                f"systemctl --user disable --now {SERVICE_NAME})"
            )

    # --- install ---

    def run(self, ctx: Context) -> Outcome:
        settings = ctx.settings()
        mailmind = ctx.which("mailmind")
        cmd = f"{mailmind or 'mailmind'} --config {ctx.config_path} run"
        if not (ctx.platform.startswith("linux") or ctx.platform == "darwin"):
            ctx.say(MANUAL_SERVICE.format(platform=ctx.platform, cmd=cmd))
            return skipped("unsupported platform; start mailmind yourself (see above)")
        if not mailmind:
            return failed(
                "could not find the installed `mailmind` command on PATH",
                "install it with `uv tool install --editable .` (see the README, Install) and make "
                "sure ~/.local/bin is on PATH, then rerun mailmind init",
            )
        argv, path = self._command(ctx, settings, mailmind)
        kind = "launchd agent" if ctx.platform == "darwin" else "systemd user service"
        ctx.say(
            f"mailmind can run in the background as a {kind}: it starts now and at every login,\n"
            f"syncs mail, sends alerts and the digest, and answers the Telegram chat.\n"
            f"Command: {' '.join(argv)}"
        )
        answer = ctx.ask("Install and start it now? [Y/n] ")
        if answer.lower() not in ("", "y", "yes"):
            installed = self._plist_file(ctx) if ctx.platform == "darwin" else self._unit_file(ctx)
            if installed.is_file():
                return skipped(
                    "service left as is; a running mailmind keeps its old settings until you "
                    "rerun mailmind init and accept"
                )
            return skipped(f"not installed; run `{cmd}` yourself when you want mailmind to work")
        if ctx.platform == "darwin":
            return self._install_mac(ctx, argv, path)
        return self._install_linux(ctx, argv, path)

    def _install_linux(self, ctx: Context, argv: list[str], path: str) -> Outcome:
        unit = self._unit_file(ctx)
        try:
            _write_private(unit, systemd_unit(argv, path).encode(), mode=0o644)
        except OSError as exc:
            return failed(f"could not write {unit}: {exc}", "check the permissions of that folder")
        ctx.say(f"Wrote {unit}")
        for args in (("daemon-reload",), ("enable", "--now", SERVICE_NAME)):
            code, out = self._systemctl(ctx, *args)
            if code != 0:
                return failed(
                    f"`systemctl --user {' '.join(args)}` failed: {out.strip() or code}",
                    "make sure systemd user services work here (`systemctl --user status`; "
                    "over ssh/sudo, log in directly as your user), then rerun mailmind init",
                )
        # A unit that was already running keeps its old command line until restarted.
        self._systemctl(ctx, "restart", SERVICE_NAME)
        ctx.say(f"Started; checking that it keeps running ({ctx.service_wait:g}s)...")
        ctx.sleep(ctx.service_wait)
        if not self._linux_running(ctx):
            _, logs = ctx.run_cmd(
                ["journalctl", "--user", "-u", SERVICE_NAME, "-n", "20", "--no-pager"]
            )
            ctx.say(f"Last log lines:\n{logs.rstrip()}")
            return failed(
                "the service started but is not running",
                f"fix the error in the log lines above (run `{' '.join(argv)}` in a terminal to "
                f"see it directly), then rerun mailmind init; full logs: "
                f"journalctl --user -u {SERVICE_NAME}",
            )
        self._record_start(ctx)
        self._linger_hint(ctx)
        self._how_to(ctx)
        return ok(f"mailmind is running as a systemd user service ({unit}).")

    def _linger_hint(self, ctx: Context) -> None:
        user = ctx.env.get("USER") or getpass.getuser()
        code, out = ctx.run_cmd(["loginctl", "show-user", user, "--property=Linger", "--value"])
        if code == 0 and out.strip() == "yes":
            return
        ctx.say(LINGER_NOTE.format(user=user))

    def _load_mac(self, ctx: Context, plist: Path) -> tuple[int, str]:
        """(Re)load the agent from the plist: bootout if loaded, then bootstrap (or load)."""
        target = self._target(ctx)
        if ctx.run_cmd(["launchctl", "print", target])[0] == 0:
            ctx.run_cmd(["launchctl", "bootout", target])  # reload with the new plist
        code, out = ctx.run_cmd(["launchctl", "bootstrap", f"gui/{ctx.uid}", str(plist)])
        if code != 0:
            code, out2 = ctx.run_cmd(["launchctl", "load", "-w", str(plist)])
            out = f"{out.strip()}\n{out2.strip()}".strip()
        return code, out

    def _install_mac(self, ctx: Context, argv: list[str], path: str) -> Outcome:
        plist, log_file = self._plist_file(ctx), self._log_file(ctx)
        try:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            _write_private(plist, launchd_plist(argv, path, log_file), mode=0o644)
        except OSError as exc:
            return failed(f"could not write {plist}: {exc}", "check the permissions of that folder")
        ctx.say(f"Wrote {plist}")
        code, out = self._load_mac(ctx, plist)
        if code != 0:
            return failed(
                f"launchctl could not load {plist}: {out or code}",
                f"run `launchctl bootstrap gui/{ctx.uid} {plist}` in a terminal to see why, "
                "then rerun mailmind init",
            )
        ctx.say(f"Loaded; checking that it keeps running ({ctx.service_wait:g}s)...")
        ctx.sleep(ctx.service_wait)
        if not self._mac_running(ctx):
            try:
                logs = "\n".join(log_file.read_text(errors="replace").splitlines()[-20:])
            except OSError:
                logs = "(no log file yet)"
            ctx.say(f"Last log lines ({log_file}):\n{logs}")
            return failed(
                "the launchd agent loaded but mailmind is not running",
                f"fix the error in the log lines above (run `{' '.join(argv)}` in a terminal to "
                "see it directly), then rerun mailmind init",
            )
        self._record_start(ctx)
        self._how_to(ctx)
        return ok(f"mailmind is running as a launchd agent ({plist}).")

    # --- restart ---

    def restart(self, ctx: Context) -> Outcome:
        """Restart the installed service so new code takes effect (loads it if not loaded)."""
        mac = ctx.platform == "darwin"
        if not (mac or ctx.platform.startswith("linux")):
            return failed(
                f"no background service on {ctx.platform}",
                "stop `mailmind run` (Ctrl-C) and start it again",
            )
        installed = self._plist_file(ctx) if mac else self._unit_file(ctx)
        if not installed.is_file():
            return failed(
                "no background service is installed",
                "run `mailmind init` to install it; if you run `mailmind run` in a terminal "
                "instead, stop it (Ctrl-C) and start it again",
            )
        if mac:
            code, out = self._load_mac(ctx, installed)
            fix = f"run `launchctl bootstrap gui/{ctx.uid} {installed}` in a terminal to see why"
        else:
            code, out = self._systemctl(ctx, "daemon-reload")
            if code == 0:
                code, out = self._systemctl(ctx, "restart", SERVICE_NAME)
            fix = f"check `systemctl --user status {SERVICE_NAME}`"
        if code != 0:
            return failed(f"could not restart the service: {out.strip() or code}", fix)
        ctx.say(f"Restarted; checking that it keeps running ({ctx.service_wait:g}s)...")
        ctx.sleep(ctx.service_wait)
        if mac:
            running = self._mac_running(ctx)
            try:
                lines = self._log_file(ctx).read_text(errors="replace").splitlines()[-20:]
                logs = "\n".join(lines)
            except OSError:
                logs = "(no log file yet)"
        else:
            running = self._linux_running(ctx)
            _, logs = ctx.run_cmd(
                ["journalctl", "--user", "-u", SERVICE_NAME, "-n", "20", "--no-pager"]
            )
        ctx.say(f"Last log lines:\n{logs.rstrip()}")
        if not running:
            return failed(
                "the service restarted but is not running",
                "fix the error in the log lines above",
            )
        self._record_start(ctx)
        self._how_to(ctx)
        return ok("mailmind restarted and is running.")


# --- runner ----------------------------------------------------------------------------------


def default_steps() -> list[Step]:
    return [ConfigStep(), ClaudeStep(), GmailStep(), TelegramStep(), ServiceStep()]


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
        status.append((step.name, "skipped" if outcome.skipped else "done"))
    status.extend((s.name, "not reached") for s in steps[len(status) :])
    ctx.say("\nSummary:")
    for name, state in status:
        ctx.say(f"  {name}: {state}")
    if code:
        ctx.say("Fix the problem above and rerun `mailmind init`; finished steps are kept.")
    else:
        ctx.say("All set.")
    return code
