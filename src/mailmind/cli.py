"""Command line entry point."""

from __future__ import annotations

import argparse
import html
import logging
import os
import re
import signal
import sys
from collections.abc import Sequence
from datetime import datetime

from . import __version__, assistant, db, gmail, links, notify, runner, state
from .bot import Bot
from .config import (
    ConfigError,
    Settings,
    load_settings,
    parse_mcp_allow,
    resolve_config_path,
)
from .hub import CHAT_ID, HubTelegram
from .llm import LLM, LLMError, make_llm
from .telegram import TelegramClient, TelegramError


def cmd_init(args: argparse.Namespace) -> int:
    from .setup import Context, run_wizard

    return run_wizard(Context(resolve_config_path(args.config, os.environ)))


def cmd_restart(args: argparse.Namespace) -> int:
    from .setup import Context, ServiceStep

    ctx = Context(resolve_config_path(args.config, os.environ))
    out = ServiceStep().restart(ctx)
    ctx.say(out.message + (f"\n  fix: {out.fix}" if out.fix else ""))
    return 0 if out.ok else 1


def _mailbox_settings(args: argparse.Namespace) -> Settings:
    settings = load_settings(resolve_config_path(args.config, os.environ))
    return settings.for_mailbox(args.mailbox) if args.mailbox else settings


def cmd_auth(args: argparse.Namespace) -> int:
    from .gmail import AuthError, RestGmailClient, load_credentials, try_client

    try:
        settings = _mailbox_settings(args)
        creds = load_credentials(
            settings.credentials_file,
            settings.token_path,
            interactive=True,
            choose_account=bool(args.mailbox),
        )
    except (AuthError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.mailbox:  # the browser may be signed in to several accounts: show which one it was
        email = RestGmailClient.from_credentials(creds).profile_email()
        main = try_client(load_settings(resolve_config_path(args.config, os.environ)))
        if main is not None and main.profile_email() == email:
            settings.token_path.unlink(missing_ok=True)
            print(
                f"error: {email} is the main mailbox; nothing saved. Run this again and choose "
                "the other account.",
                file=sys.stderr,
            )
            return 1
        print(f"Mailbox {args.mailbox}: {email}")
    print(f"Authorized (read-only). Token saved: {settings.token_path}")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    from .gmail import AuthError, RestGmailClient, load_credentials
    from .sync import run_backfill, run_sync

    if args.backfill is not None and args.backfill < 1:
        print("error: --backfill must be a positive number of days", file=sys.stderr)
        return 2
    try:
        settings = _mailbox_settings(args)
        creds = load_credentials(settings.credentials_file, settings.token_path, interactive=False)
    except (AuthError, ValueError) as exc:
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
        if args.mailbox:
            print(f"Backfill ({args.backfill} days): {result.fetched} messages fetched")
            return 0
        print(
            f"Backfill ({args.backfill} days): {result.fetched} messages fetched, "
            f"{result.changed_threads} new threads (never alerted)"
        )
        print(
            f"Triage handles {settings.triage_batch_limit} threads per cycle: "
            "`mailmind run` drains the rest."
        )
        return 0
    print(
        f"Sync ({result.mode}): {result.fetched} messages fetched, "
        f"{result.changed_threads} threads changed, {result.deleted} deleted"
    )
    return 0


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


def cmd_unlink(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    conn = db.connect(settings.db_path)
    try:
        result = links.unlink(conn, args.thread_id, args.other_id)
    finally:
        conn.close()
    if "error" in result:
        print(f"error: {result['error']}", file=sys.stderr)
        return 1
    for item in result["items"]:
        print("item: " + ", ".join(item))
    print("Unlinked; affected items are re-triaged on the next run.")
    return 0


def cmd_reopen(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    conn = db.connect(settings.db_path)
    try:
        result = state.reopen(conn, args.thread_id)
    finally:
        conn.close()
    if "error" in result:
        print(f"error: {result['error']}", file=sys.stderr)
        return 1
    if result.get("unlinked"):
        for tid, by in result["unlinked"]:
            print(f"reopened {tid} (no longer closed by {by})")
        print("Reopened; affected items are re-triaged on the next run.")
    else:
        print(f"reopened {args.thread_id}")
    return 0


def _telegram_client(
    settings: Settings, need_chat: bool = True
) -> TelegramClient | HubTelegram | None:
    """telegram-hub if configured, else a client from MAILMIND_TELEGRAM_TOKEN.

    None (with a message) if that is not possible or the token or chat id is unset."""
    if settings.telegram_hub_project:
        try:
            return HubTelegram.connect(settings.telegram_hub_project)
        except TelegramError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return None
    sec = settings.secrets
    if not sec.telegram_token or (need_chat and not sec.telegram_chat_id):
        needed = "MAILMIND_TELEGRAM_TOKEN" + (" and MAILMIND_TELEGRAM_CHAT_ID" if need_chat else "")
        print(f"error: {needed} must be set (run `mailmind init`)", file=sys.stderr)
        return None
    return TelegramClient(sec.telegram_token)


def _chat_id(settings: Settings) -> str | None:
    return CHAT_ID if settings.telegram_hub_project else settings.secrets.telegram_chat_id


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
            notify.send_digest(conn, settings, client, _chat_id(settings), now)
            print("Digest sent.")
        else:
            print(_plain(notify.build_digest(conn, settings, now)[0]))
    except TelegramError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    client = _telegram_client(settings)
    if client is None:
        return 1
    chat_id = _chat_id(settings)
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
    p_init = sub.add_parser(
        "init",
        help="guided setup: config, database, Claude, Gmail, Telegram and background service"
        " (safe to rerun)",
    )
    p_init.set_defaults(func=cmd_init)
    p_restart = sub.add_parser(
        "restart", help="restart the background service (after git pull) so new code takes effect"
    )
    p_restart.set_defaults(func=cmd_restart)
    p_auth = sub.add_parser("auth", help="authorize read-only Gmail access (opens a browser)")
    p_auth.add_argument("--mailbox", metavar="NAME", help="authorize an extra mailbox")
    p_auth.set_defaults(func=cmd_auth)
    p_sync = sub.add_parser("sync", help="sync Gmail into the local database")
    p_sync.add_argument(
        "--backfill",
        type=int,
        metavar="DAYS",
        help="also pull not-yet-stored mail of the last DAYS days for triage (no alerts)",
    )
    p_sync.add_argument("--mailbox", metavar="NAME", help="sync an extra mailbox instead")
    p_sync.set_defaults(func=cmd_sync)
    p_ask = sub.add_parser("ask", help="ask a question about your stored mail")
    p_ask.add_argument("question")
    p_ask.set_defaults(func=cmd_ask)
    p_unlink = sub.add_parser(
        "unlink", help="undo a wrong merge of linked follow-up threads (never re-linked)"
    )
    p_unlink.add_argument("thread_id", help="thread to detach from its linked item")
    p_unlink.add_argument("other_id", nargs="?", help="only split it from this thread")
    p_unlink.set_defaults(func=cmd_unlink)
    p_reopen = sub.add_parser(
        "reopen", help="undo an automatic close (never repeated for that pair) or reopen a thread"
    )
    p_reopen.add_argument("thread_id", help="the closed thread (or its linked item)")
    p_reopen.set_defaults(func=cmd_reopen)
    p_digest = sub.add_parser("digest", help="print the daily digest (or send it to Telegram)")
    p_digest.add_argument("--send", action="store_true", help="send it to the Telegram chat")
    p_digest.set_defaults(func=cmd_digest)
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
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
