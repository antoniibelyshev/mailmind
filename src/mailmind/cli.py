"""Command line entry point."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence

from . import __version__, db
from .config import EXAMPLE_CONFIG, load_settings, resolve_config_path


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
    from .sync import run_sync

    settings = load_settings(resolve_config_path(args.config, os.environ))
    try:
        creds = load_credentials(settings.credentials_file, settings.token_path, interactive=False)
    except AuthError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    conn = db.connect(settings.db_path)
    try:
        result = run_sync(conn, RestGmailClient.from_credentials(creds), settings.backfill_days)
    finally:
        conn.close()
    print(
        f"Sync ({result.mode}): {result.fetched} messages fetched, "
        f"{result.changed_threads} threads changed, {result.deleted} deleted"
    )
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
    p_sync.set_defaults(func=cmd_sync)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
