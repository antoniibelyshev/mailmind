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
from collections.abc import Sequence
from datetime import datetime

from . import __version__, assistant, db, gmail, links, notify, runner, state, triage
from .bot import Bot
from .config import (
    Settings,
    load_settings,
    parse_mcp_allow,
    resolve_config_path,
)
from .llm import LLM, LLMError, make_llm
from .setup import Outcome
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
    sql = (
        "SELECT * FROM threads WHERE triaged_at IS NOT NULL AND category IS NOT NULL "
        "AND canonical_id IS NULL"  # threads merged into a linked item show as that item
    )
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


def cmd_telegram_setup(args: argparse.Namespace) -> int:
    from .setup import IO, Context, find_telegram_chat, save_telegram

    # lambdas look the functions up at call time (so tests can patch them)
    io = IO(
        input=lambda p: input(p),
        getpass=lambda p: getpass.getpass(p),
        print=lambda t: print(t),
        isatty=lambda: sys.stdin.isatty(),
    )
    ctx = Context(
        resolve_config_path(args.config, os.environ),
        io=io,
        telegram_client=lambda token: TelegramClient(token),
    )
    settings = ctx.settings()
    link = find_telegram_chat(ctx, settings, args.wait)
    if isinstance(link, Outcome):
        print(f"error: {link.message}", file=sys.stderr)
        if link.fix:
            print(f"fix: {link.fix}", file=sys.stderr)
        return 1
    if link.chat_id is None:
        print("Several chats seen; set MAILMIND_TELEGRAM_CHAT_ID to the one to use.")
        return 0
    env_file = settings.env_file
    if sys.stdin.isatty():
        answer = ctx.ask(f"Save the token and chat id {link.chat_id} to {env_file}? [Y/n] ")
        if answer.lower() not in ("", "y", "yes"):
            print(f"Not saved. Set MAILMIND_TELEGRAM_CHAT_ID={link.chat_id} yourself.")
            return 0
    save_telegram(settings, link)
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
