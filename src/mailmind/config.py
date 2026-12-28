"""Settings: TOML file for options, environment variables for secrets only."""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, time
from pathlib import Path

from .links import DEFAULT_SHARED_DOMAINS

CONFIG_ENV = "MAILMIND_CONFIG"
DEFAULT_CONFIG_PATH = Path("~/.config/mailmind/config.toml")
DEFAULT_DATA_DIR = Path("~/.local/share/mailmind")

MCP_CAPABILITIES = ("state", "gmail")


def parse_mcp_allow(values) -> tuple[str, ...]:
    """Validate MCP capability names (state, gmail); returns them de-duplicated, in order."""
    if isinstance(values, str):
        values = [values]
    out: list[str] = []
    for v in values:
        name = str(v).strip().lower()
        if name not in MCP_CAPABILITIES:
            raise ValueError(
                f"unknown MCP capability {v!r}, expected one of: {', '.join(MCP_CAPABILITIES)}"
            )
        if name not in out:
            out.append(name)
    return tuple(out)


MAILBOX_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")


def parse_mailboxes(raw: object) -> tuple[str, ...]:
    """Names of the `[[mailboxes]]` tables: extra Gmail accounts next to the main one."""
    if not isinstance(raw, list) or not all(isinstance(m, dict) for m in raw):
        raise ValueError("invalid mailboxes, expected [[mailboxes]] tables with a name")
    names: list[str] = []
    for m in raw:
        name = m.get("name")
        if not isinstance(name, str) or not MAILBOX_NAME.fullmatch(name):
            raise ValueError(f"invalid [[mailboxes]] name {name!r}, expected e.g. 'flats'")
        if name in names:
            raise ValueError(f"duplicate [[mailboxes]] name {name!r}")
        names.append(name)
    return tuple(names)


EXAMPLE_CONFIG = """\
# mailmind configuration. Secrets do NOT go here; set them as environment variables or in the
# env file next to this file (KEY=value lines; `mailmind init` writes it):
#   ANTHROPIC_API_KEY, MAILMIND_TELEGRAM_TOKEN, MAILMIND_TELEGRAM_CHAT_ID

# Where the SQLite database and Gmail token live.
# data_dir = "~/.local/share/mailmind"

[models]
# triage = "claude-haiku-4-5-20251001"
# assistant = "claude-sonnet-5-5"

[llm]
# backend = "auto"       # "auto" (API key, else `claude` login), "api" or "claude-code"
# claude_path = "claude" # path to the Claude Code CLI if it is not on PATH; may be a full command
#                        # with env, e.g. "CLAUDE_CONFIG_DIR=~/.claude-personal claude"

[triage]
# about_me = "I am a CTO; my co-founder is alice@example.com"
# vip_senders = ["boss@example.com", "@important-client.com"]
# batch_limit = 20

[sync]
# interval_minutes = 10
# backfill_days = 30
# credentials_path = "<data_dir>/credentials.json"   # OAuth client file from Google Cloud

# Extra Gmail accounts, synced into a database of their own. They are never triaged, alerted or
# put in the digest; other agents read them over MCP (`mailbox` argument). Authorize each one with
# `mailmind auth --mailbox NAME`.
# [[mailboxes]]
# name = "flats"

[digest]
# time = "08:00"   # local time of the daily digest
# max_items = 15   # items sent as their own message; the rest go into one "N more" message

[notify]
# min_priority = 4              # alert on threads with priority >= this (or from a VIP)
# max_alerts_per_run = 5        # more alerts than this at once: the rest go in one message
# quiet_hours = "22:00-07:00"   # hold alerts for the digest during this local-time window
# remind_later_hours = 4        # the "Remind later" button snoozes the thread this long

[telegram]
# hub_project = "mailmind"   # use the bot of a local telegram-hub instead of a bot of its own

[chat]
# thread_idle_hours = 24   # a chat thread idle longer expires; replying to it starts a new one

[links]
# Follow-ups in a new Gmail thread: threads sharing a sender identity (domain, address, display
# name, Reply-To) within the window are each checked by Claude and merged when related.
# window_days = 90       # only link threads whose latest mail is this close in time
# max_candidates = 5     # candidate threads checked per triaged thread (0 turns linking off)
# shared_domains = ["mycorp-mail.com"]  # added to the built-in free-mail/ATS/bulk-mail list
# llm_candidates = false  # experiment: triage also names which open request a new mail settles
# auto_close = true             # mark a request done when a later mail settles it (local only)
# auto_close_confidence = 0.85  # minimum confidence of Claude's "resolves" verdict to close
# auto_close_window_days = 30   # only close requests at most this much older than the later mail

[mcp]
# Extra capabilities for `mailmind mcp` (the read-only base is always on). `--allow` replaces this.
# "state": mark_done, snooze, set_sender_rule, unlink_thread, reopen_thread (local state only)
# "gmail": search_gmail (read-only live Gmail fetch; needs `mailmind auth`)
# allow = ["state"]
"""


@dataclass(frozen=True)
class Secrets:
    anthropic_api_key: str | None = None
    telegram_token: str | None = None
    telegram_chat_id: str | None = None

    def __repr__(self) -> str:  # never leak values into logs
        return "Secrets(<redacted>)"


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(default_factory=lambda: DEFAULT_DATA_DIR.expanduser())
    triage_model: str = "claude-haiku-4-5-20251001"
    assistant_model: str = "claude-sonnet-5-5"
    sync_interval_minutes: int = 10
    backfill_days: int = 30
    credentials_path: Path | None = None
    digest_time: str = "08:00"
    secrets: Secrets = field(default_factory=Secrets)
    about_me: str = ""
    vip_senders: tuple[str, ...] = ()
    triage_batch_limit: int = 20
    notify_min_priority: int = 4
    notify_max_alerts_per_run: int = 5
    remind_later_hours: float = 4
    digest_max_items: int = 15
    quiet_hours: str | None = None
    llm_backend: str = "auto"
    claude_path: str | None = None
    mcp_allow: tuple[str, ...] = ()
    chat_thread_idle_hours: float = 24
    telegram_hub_project: str | None = None  # set: Telegram goes through telegram-hub
    link_window_days: int = 90
    link_max_candidates: int = 5
    link_shared_domains: tuple[str, ...] = DEFAULT_SHARED_DOMAINS
    link_llm_candidates: bool = False
    link_auto_close: bool = True
    link_auto_close_confidence: float = 0.85
    link_auto_close_window_days: int = 30
    mailboxes: tuple[str, ...] = ()  # extra Gmail accounts, see `for_mailbox`
    env_file: Path = field(default_factory=lambda: DEFAULT_CONFIG_PATH.expanduser().parent / "env")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "mailmind.db"

    @property
    def token_path(self) -> Path:
        return self.data_dir / "token.json"

    @property
    def credentials_file(self) -> Path:
        return self.credentials_path or self.data_dir / "credentials.json"

    def for_mailbox(self, name: str) -> Settings:
        """These settings pointed at an extra mailbox: own database and token, same OAuth client."""
        if name not in self.mailboxes:
            known = ", ".join(self.mailboxes) or "none configured"
            raise ValueError(f"unknown mailbox {name!r} ({known}); add it under [[mailboxes]]")
        return replace(
            self,
            data_dir=self.data_dir / "mailboxes" / name,
            credentials_path=self.credentials_file,
            mailboxes=(),
        )


def parse_clock(value: str) -> time:
    """Parse 'HH:MM' into a time of day."""
    try:
        return datetime.strptime(value.strip(), "%H:%M").time()
    except ValueError:
        raise ValueError(f"invalid time {value!r}, expected HH:MM") from None


def parse_quiet_hours(spec: str) -> tuple[time, time]:
    """Parse 'HH:MM-HH:MM' (the window may wrap past midnight)."""
    start, sep, end = spec.partition("-")
    if not sep:
        raise ValueError(f"invalid quiet_hours {spec!r}, expected HH:MM-HH:MM")
    return parse_clock(start), parse_clock(end)


def resolve_config_path(cli_path: str | os.PathLike[str] | None, env: Mapping[str, str]) -> Path:
    """Precedence: --config, then MAILMIND_CONFIG, then the default location."""
    raw = cli_path or env.get(CONFIG_ENV) or DEFAULT_CONFIG_PATH
    return Path(raw).expanduser()


def env_file_path(config_path: Path) -> Path:
    """The secrets env file sits next to the config file (default ~/.config/mailmind/env)."""
    return config_path.parent / "env"


def parse_env_file(text: str) -> dict[str, str]:
    """Parse simple KEY=value lines: skips blanks and #comments, strips `export ` and quotes."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key] = value
    return out


def read_env_file(path: Path) -> dict[str, str]:
    try:
        return parse_env_file(path.read_text())
    except (FileNotFoundError, NotADirectoryError):
        return {}


def update_env_file(path: Path, updates: Mapping[str, str]) -> None:
    """Set KEY=value lines, keeping all other lines; atomic, created with mode 0600."""
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        lines = []
    remaining = dict(updates)
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].lstrip()
        key = stripped.partition("=")[0].strip()
        if not stripped.startswith("#") and key in remaining:
            out.append(f"{key}={remaining.pop(key)}")
        else:
            out.append(line)
    out.extend(f"{k}={v}" for k, v in remaining.items())
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write("\n".join(out) + "\n")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


class ConfigError(ValueError):
    """The config file is not valid TOML or holds an unusable value."""


def load_settings(
    path: str | os.PathLike[str] | None = None, env: Mapping[str, str] | None = None
) -> Settings:
    env = os.environ if env is None else env
    cfg_path = resolve_config_path(path, env)
    try:
        return _parse_settings(cfg_path, env)
    except (ValueError, TypeError, AttributeError, OverflowError) as exc:
        raise ConfigError(f"invalid config {cfg_path}: {exc}") from exc


def _parse_settings(cfg_path: Path, env: Mapping[str, str]) -> Settings:
    data: dict = {}
    if cfg_path.is_file():
        with cfg_path.open("rb") as fh:
            data = tomllib.load(fh)
    defaults = Settings()
    models = data.get("models", {})
    sync = data.get("sync", {})
    digest = data.get("digest", {})
    triage = data.get("triage", {})
    notify = data.get("notify", {})
    llm = data.get("llm", {})
    mcp = data.get("mcp", {})
    chat = data.get("chat", {})
    links = data.get("links", {})
    hub_project = data.get("telegram", {}).get("hub_project") or None
    if hub_project is not None and not isinstance(hub_project, str):
        raise ValueError(f"invalid [telegram] hub_project {hub_project!r}, expected a name")
    env_file = env_file_path(cfg_path)
    file_env = read_env_file(env_file)  # fallback only: real environment variables win

    def secret(name: str) -> str | None:
        return env.get(name) or file_env.get(name) or None

    secrets = Secrets(
        anthropic_api_key=secret("ANTHROPIC_API_KEY"),
        telegram_token=secret("MAILMIND_TELEGRAM_TOKEN"),
        telegram_chat_id=secret("MAILMIND_TELEGRAM_CHAT_ID"),
    )
    digest_time = str(digest.get("time", defaults.digest_time))
    quiet_hours = str(notify["quiet_hours"]).strip() if notify.get("quiet_hours") else None
    parse_clock(digest_time)  # fail early on a bad config value
    if quiet_hours:
        parse_quiet_hours(quiet_hours)
    backend = str(llm.get("backend", defaults.llm_backend))
    if backend not in ("auto", "api", "claude-code"):
        raise ValueError(f"invalid [llm] backend {backend!r}, expected auto, api or claude-code")
    claude_path = str(llm["claude_path"]) if llm.get("claude_path") else None
    if claude_path:
        from .llm import parse_claude_command

        parse_claude_command(claude_path)  # fail early on an unusable command
    idle_hours = float(chat.get("thread_idle_hours", defaults.chat_thread_idle_hours))
    if idle_hours <= 0:
        raise ValueError(f"invalid [chat] thread_idle_hours {idle_hours!r}, expected > 0")
    max_alerts = int(notify.get("max_alerts_per_run", defaults.notify_max_alerts_per_run))
    remind_hours = float(notify.get("remind_later_hours", defaults.remind_later_hours))
    if remind_hours <= 0:
        raise ValueError(f"invalid [notify] remind_later_hours {remind_hours!r}, expected > 0")
    max_items = int(digest.get("max_items", defaults.digest_max_items))
    if max_alerts < 1:
        raise ValueError(f"invalid [notify] max_alerts_per_run {max_alerts!r}, expected >= 1")
    if max_items < 1:
        raise ValueError(f"invalid [digest] max_items {max_items!r}, expected >= 1")
    window_days = int(links.get("window_days", defaults.link_window_days))
    max_candidates = int(links.get("max_candidates", defaults.link_max_candidates))
    if window_days < 1:
        raise ValueError(f"invalid [links] window_days {window_days!r}, expected >= 1")
    if max_candidates < 0:
        raise ValueError(f"invalid [links] max_candidates {max_candidates!r}, expected >= 0")
    llm_candidates = links.get("llm_candidates", defaults.link_llm_candidates)
    if not isinstance(llm_candidates, bool):
        raise ValueError(f"invalid [links] llm_candidates {llm_candidates!r}, expected true/false")
    auto_close = links.get("auto_close", defaults.link_auto_close)
    if not isinstance(auto_close, bool):
        raise ValueError(f"invalid [links] auto_close {auto_close!r}, expected true/false")
    close_conf = float(links.get("auto_close_confidence", defaults.link_auto_close_confidence))
    if not 0 < close_conf <= 1:
        raise ValueError(
            f"invalid [links] auto_close_confidence {close_conf!r}, expected > 0 and <= 1"
        )
    close_days = int(links.get("auto_close_window_days", defaults.link_auto_close_window_days))
    if close_days < 1:
        raise ValueError(f"invalid [links] auto_close_window_days {close_days!r}, expected >= 1")
    extra_shared = links.get("shared_domains", ())
    if isinstance(extra_shared, str):
        extra_shared = [extra_shared]
    vip_senders = triage.get("vip_senders", ())
    if isinstance(vip_senders, str):
        vip_senders = [vip_senders]
    creds_raw = sync.get("credentials_path")
    return Settings(
        data_dir=Path(data.get("data_dir", defaults.data_dir)).expanduser(),
        triage_model=models.get("triage", defaults.triage_model),
        assistant_model=models.get("assistant", defaults.assistant_model),
        sync_interval_minutes=int(sync.get("interval_minutes", defaults.sync_interval_minutes)),
        backfill_days=int(sync.get("backfill_days", defaults.backfill_days)),
        credentials_path=Path(creds_raw).expanduser() if creds_raw else None,
        digest_time=digest_time,
        secrets=secrets,
        about_me=str(triage.get("about_me", defaults.about_me)),
        vip_senders=tuple(str(v).lower() for v in vip_senders),
        triage_batch_limit=int(triage.get("batch_limit", defaults.triage_batch_limit)),
        notify_min_priority=int(notify.get("min_priority", defaults.notify_min_priority)),
        notify_max_alerts_per_run=max_alerts,
        remind_later_hours=remind_hours,
        digest_max_items=max_items,
        quiet_hours=quiet_hours,
        llm_backend=backend,
        claude_path=claude_path,
        mcp_allow=parse_mcp_allow(mcp.get("allow", ())),
        chat_thread_idle_hours=idle_hours,
        telegram_hub_project=hub_project,
        link_window_days=window_days,
        link_max_candidates=max_candidates,
        link_shared_domains=DEFAULT_SHARED_DOMAINS
        + tuple(str(d).strip().lower().lstrip("@") for d in extra_shared if str(d).strip()),
        link_llm_candidates=llm_candidates,
        link_auto_close=auto_close,
        link_auto_close_confidence=close_conf,
        link_auto_close_window_days=close_days,
        mailboxes=parse_mailboxes(data.get("mailboxes", [])),
        env_file=env_file,
    )
