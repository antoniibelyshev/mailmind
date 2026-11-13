"""Command line entry point."""

from __future__ import annotations

import argparse
import getpass
import html
import logging
import os
import re
import signal
import sys
import time
from collections.abc import Sequence
from datetime import datetime

from . import __version__, assistant, db, gmail, notify, runner, triage
from .bot import Bot
from .config import (
    EXAMPLE_CONFIG,
    Settings,
    load_settings,
    parse_mcp_allow,
    resolve_config_path,
    update_env_file,
)
from .llm import LLM, LLMError, make_llm
from .telegram import TelegramClient, TelegramError


def cmd_init(args: argparse.Namespace) -> int:
    cfg_path = resolve_config_path(args.config, os.environ)
    if not cfg_path.exists():
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(EXAMPLE_CONFIG)
        print(f"Wrote example config: {cfg_path}")
    else:
        print(f"Config exists: {cfg_path}")
    settings = load_settings(cfg_path)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(settings.db_path)
    version = db.schema_version(conn)
    conn.close()
    print(f"Database ready: {settings.db_path} (schema v{version})")
    return 0


def cmd_auth(args: argparse.Namespace) -> int:
    from .gmail import AuthError, load_credentials

    settings = load_settings(resolve_config_path(args.config, os.environ))
    try:
        load_credentials(settings.credentials_file, settings.token_path, interactive=True)
    except AuthError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"Authorized (read-only). Token saved: {settings.token_path}")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    from .gmail import AuthError, RestGmailClient, load_credentials
    from .sync import run_backfill, run_sync

    if args.backfill is not None and args.backfill < 1:
        print("error: --backfill must be a positive number of days", file=sys.stderr)
        return 2
    settings = load_settings(resolve_config_path(args.config, os.environ))
    try:
        creds = load_credentials(settings.credentials_file, settings.token_path, interactive=False)
    except AuthError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    conn = db.connect(settings.db_path)
    try:
        client = RestGmailClient.from_credentials(creds)
        if args.backfill is not None:
            result = run_backfill(conn, client, args.backfill)
        else:
            result = run_sync(conn, client, settings.backfill_days)
    finally:
        conn.close()
    if args.backfill is not None:
        print(
            f"Backfill ({args.backfill} days): {result.fetched} messages fetched, "
            f"{result.changed_threads} new threads (never alerted)"
        )
        print(
            f"Triage handles {settings.triage_batch_limit} threads per run: use "
            "`mailmind triage --limit N` or the run loop to drain the rest."
        )
        return 0
    print(
        f"Sync ({result.mode}): {result.fetched} messages fetched, "
        f"{result.changed_threads} threads changed, {result.deleted} deleted"
    )
    return 0


def cmd_triage(args: argparse.Namespace, llm: LLM | None = None) -> int:
    settings = load_settings(args.config)
    conn = db.connect(settings.db_path)
    try:
        if llm is None:
            llm = make_llm(settings)
        run = triage.triage_pending(conn, llm, settings, args.limit, stop_after_identical=2)
    except LLMError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(f"Triaged {run.done} thread(s), {run.failed} failed.")
    for reason, n in run.reasons():
        print(f"  {n}x {reason}", file=sys.stderr)
    return 1 if run.failed and not run.done else 0


def cmd_ask(args: argparse.Namespace, llm: LLM | None = None) -> int:
    settings = load_settings(args.config)
    conn = db.connect(settings.db_path)
    try:
        if llm is None:
            llm = make_llm(settings, max_tokens=2000)
        client = gmail.try_client(settings)
        search = assistant.make_gmail_search(conn, client, settings) if client else None
        print(assistant.ask(conn, llm, settings, args.question, gmail_search=search))
    except LLMError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    conn = db.connect(settings.db_path)
    sql = "SELECT * FROM threads WHERE triaged_at IS NOT NULL AND category IS NOT NULL"
    params: list[str] = []
    if args.category:
        sql += " AND category = ?"
        params.append(args.category)
    sql += " ORDER BY priority DESC, last_message_at DESC"
    for r in conn.execute(sql, params):
        print(f"[P{r['priority']}] {r['category']:<12} {r['subject'] or '(no subject)'}")
        print(f"    {r['summary']}")
        if r["action"]:
            print(f"    action: {r['action']}")
    conn.close()
    return 0


def _telegram_client(settings: Settings, need_chat: bool = True) -> TelegramClient | None:
    """Client from MAILMIND_TELEGRAM_TOKEN; None (with a message) if it or the chat id is unset."""
    sec = settings.secrets
    if not sec.telegram_token or (need_chat and not sec.telegram_chat_id):
        needed = "MAILMIND_TELEGRAM_TOKEN" + (" and MAILMIND_TELEGRAM_CHAT_ID" if need_chat else "")
        print(f"error: {needed} must be set (see README, Telegram setup)", file=sys.stderr)
        return None
    return TelegramClient(sec.telegram_token)


def _plain(html_text: str) -> str:
    return html.unescape(re.sub(r"</?b>", "", html_text))


def cmd_digest(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    conn = db.connect(settings.db_path)
    try:
        now = datetime.now().astimezone()
        if args.send:
            client = _telegram_client(settings)
            if client is None:
                return 1
            notify.send_digest(conn, settings, client, settings.secrets.telegram_chat_id, now)
            print("Digest sent.")
        else:
            print(_plain(notify.build_digest(conn, settings, now)[0]))
    except TelegramError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


def _pick_chat(chats: dict[int, str]) -> int | None:
    """Choose one of the seen chats; None when several and not interactive or invalid choice."""
    ids = list(chats)
    if len(ids) == 1:
        return ids[0]
    if not sys.stdin.isatty():
        return None
    for n, cid in enumerate(ids, 1):
        print(f"  {n}) {cid}  {chats[cid]}".rstrip())
    try:
        choice = int(input(f"Which chat should mailmind use? [1-{len(ids)}]: ").strip())
    except (ValueError, EOFError):
        return None
    return ids[choice - 1] if 1 <= choice <= len(ids) else None


def cmd_telegram_setup(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    token = settings.secrets.telegram_token
    if not token:
        try:
            token = getpass.getpass("Telegram bot token (input hidden): ").strip()
        except (EOFError, KeyboardInterrupt):
            print(file=sys.stderr)
            token = ""
        if not token:
            print("error: no bot token given (see README, Telegram setup)", file=sys.stderr)
            return 1
    client = TelegramClient(token)
    try:
        bot = client.get_me()
    except TelegramError as exc:
        print(f"error: the bot token was not accepted ({exc})", file=sys.stderr)
        return 1
    if bot.get("username"):
        print(f"Bot: @{bot['username']}")
    print(f"Send any message to your bot now (waiting up to {args.wait}s; Ctrl-C to stop)...")
    deadline = time.monotonic() + args.wait
    seen: dict[int, str] = {}
    offset = None
    try:
        while time.monotonic() < deadline:
            for upd in client.get_updates(offset, timeout=min(10, args.wait)):
                offset = upd.get("update_id", 0) + 1
                chat = (upd.get("message") or {}).get("chat") or {}
                if chat.get("id") is not None and chat["id"] not in seen:
                    who = chat.get("title") or chat.get("username") or chat.get("first_name") or ""
                    seen[chat["id"]] = f"({chat.get('type', '?')} {who})".replace(" )", ")")
                    print(f"chat id: {chat['id']}  {seen[chat['id']]}".rstrip())
    except KeyboardInterrupt:
        pass
    except TelegramError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not seen:
        print("No messages received.")
        return 1
    chat_id = _pick_chat(seen)
    if chat_id is None:
        print("Several chats seen; set MAILMIND_TELEGRAM_CHAT_ID to the one to use.")
        return 0
    env_file = settings.env_file
    if sys.stdin.isatty():
        answer = input(f"Save the token and chat id {chat_id} to {env_file}? [Y/n] ")
        if answer.strip().lower() not in ("", "y", "yes"):
            print(f"Not saved. Set MAILMIND_TELEGRAM_CHAT_ID={chat_id} yourself.")
            return 0
    update_env_file(
        env_file, {"MAILMIND_TELEGRAM_TOKEN": token, "MAILMIND_TELEGRAM_CHAT_ID": str(chat_id)}
    )
    print(f"Saved MAILMIND_TELEGRAM_TOKEN and MAILMIND_TELEGRAM_CHAT_ID to {env_file} (mode 0600).")
    return 0


def cmd_tick(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    conn = db.connect(settings.db_path)
    try:
        client = _telegram_client(settings) if settings.secrets.telegram_token else None
        if client is None:
            print("warning: Telegram not configured; alerts and digest skipped", file=sys.stderr)
        chat_id = settings.secrets.telegram_chat_id if client else None
        result = runner.build_pipeline(settings, conn, client, chat_id).tick()
    finally:
        conn.close()
    print(result.summary())
    return 1 if result.failed else 0


def cmd_run(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    client = _telegram_client(settings)
    if client is None:
        return 1
    chat_id = settings.secrets.telegram_chat_id
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    conn = db.connect(settings.db_path)
    try:
        llm = None
        try:
            llm = make_llm(settings, max_tokens=2000)
        except LLMError:
            pass  # the bot tells the user the assistant is unavailable
        pipeline = runner.build_pipeline(settings, conn, client, chat_id)
        gmail_client = gmail.try_client(settings)
        search = assistant.make_gmail_search(conn, gmail_client, settings) if gmail_client else None
        bot = Bot(
            settings,
            conn,
            client,
            chat_id,
            llm,
            pipeline.sync_now,
            gmail_search=search,
        )

        def _terminate(signum, frame):  # systemd/launchd stop: same clean path as Ctrl-C
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, _terminate)
        logging.getLogger("mailmind.run").info(
            "mailmind running; chat is live, the first sync runs in the background; Ctrl-C to stop"
        )
        try:
            runner.run_loop(bot, pipeline, client, settings)
        except KeyboardInterrupt:
            logging.getLogger("mailmind.run").info("stopping")
    finally:
        conn.close()
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import McpError, serve

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,  # stdout carries the MCP protocol
    )
    settings = load_settings(args.config)
    try:
        allow = parse_mcp_allow(args.allow) if args.allow is not None else settings.mcp_allow
        serve(settings, allow)
    except (McpError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mailmind", description="Personal Gmail triage assistant."
    )
    parser.add_argument("--version", action="version", version=f"mailmind {__version__}")
    parser.add_argument("--config", help="path to config.toml (env: MAILMIND_CONFIG)")
    sub = parser.add_subparsers(dest="command", required=True)
    p_init = sub.add_parser("init", help="create data dir, database and example config")
    p_init.set_defaults(func=cmd_init)
    p_auth = sub.add_parser("auth", help="authorize read-only Gmail access (opens a browser)")
    p_auth.set_defaults(func=cmd_auth)
    p_sync = sub.add_parser("sync", help="sync Gmail into the local database")
    p_sync.add_argument(
        "--backfill",
        type=int,
        metavar="DAYS",
        help="also pull not-yet-stored mail of the last DAYS days for triage (no alerts)",
    )
    p_sync.set_defaults(func=cmd_sync)
    p_triage = sub.add_parser("triage", help="classify untriaged threads with Claude")
    p_triage.add_argument("--limit", type=int, help="max threads this run (default: config)")
    p_triage.set_defaults(func=cmd_triage)
    p_ask = sub.add_parser("ask", help="ask a question about your stored mail")
    p_ask.add_argument("question")
    p_ask.set_defaults(func=cmd_ask)
    p_list = sub.add_parser("list", help="print triaged threads")
    p_list.add_argument("--category", choices=triage.CATEGORIES)
    p_list.set_defaults(func=cmd_list)
    p_digest = sub.add_parser("digest", help="print the daily digest (or send it to Telegram)")
    p_digest.add_argument("--send", action="store_true", help="send it to the Telegram chat")
    p_digest.set_defaults(func=cmd_digest)
    p_setup = sub.add_parser(
        "telegram-setup",
        help="set up the Telegram bot: check the token, find the chat id, save both",
    )
    p_setup.add_argument("--wait", type=int, default=60, help="seconds to wait (default 60)")
    p_setup.set_defaults(func=cmd_telegram_setup)
    p_tick = sub.add_parser("tick", help="one-shot run for cron: sync, triage, alerts, digest")
    p_tick.set_defaults(func=cmd_tick)
    p_run = sub.add_parser("run", help="long-running: sync loop, alerts, digest, Telegram chat")
    p_run.set_defaults(func=cmd_run)
    p_mcp = sub.add_parser("mcp", help="serve your mail to other agents as an MCP server (stdio)")
    p_mcp.add_argument(
        "--allow",
        action="append",
        metavar="CAPABILITY",
        help="enable a capability on top of the read-only base: state or gmail (repeatable; "
        "replaces [mcp] allow from the config)",
    )
    p_mcp.set_defaults(func=cmd_mcp)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
