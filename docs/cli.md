# Commands and MCP

Global options: `--config PATH` (env `MAILMIND_CONFIG`), `--version`. One command per job:

| Job | Command |
| --- | --- |
| Install / set up everything (config, Claude, Gmail, Telegram, service); rerun to repair | `mailmind init` |
| Run (sync, triage, alerts, digest, Telegram chat) | `mailmind run` (the service `init` installs) |
| Upgrade after `git pull` | `mailmind restart` |
| Recover a revoked Gmail token | `mailmind auth` (browser sign-in) |
| Load older mail | `mailmind sync --backfill DAYS` (`run` triages it) |
| Add another Gmail account ([guide](guide.md#extra-mailboxes)) | `mailmind auth --mailbox NAME`, `mailmind sync --mailbox NAME` |
| Ask a question | `mailmind ask "question"` |
| Print or send the digest | `mailmind digest [--send]` |
| Undo a wrong merge / an automatic close | `mailmind unlink THREAD [OTHER]` / `mailmind reopen THREAD` |
| Serve mail to other agents | `mailmind mcp [--allow CAPABILITY]` |

Removed: `tick` (use `run`), `triage` (`run` triages every cycle), `list` (use `ask`, `digest`
or MCP `search_threads`), `telegram-setup` (use `mailmind init`, which skips finished steps).

## `mailmind init`

Runs these steps in order, skips any that already work (so it is safe to rerun) and stops at
the first failure with how to fix it:

1. Config, data dir and SQLite DB: writes the commented example config only if there is none;
   an existing config is edited in place, never replaced.
2. Claude backend: offers the API key (if `ANTHROPIC_API_KEY` is set), the `claude` CLI or a
   `claude_path` command, proves the choice with one tiny call and saves `[llm] backend`.
3. Gmail: walks through the Google Cloud Console (see [guide.md](guide.md), Gmail setup), copies the
   downloaded client JSON to the credentials path (mode 0600), runs the browser sign-in and
   shows the authorized address.
4. Telegram: walks through creating a bot with BotFather, finds your chat, sends a test
   message and saves the token and chat id to the env file (mode 0600).
5. Background service: asks first, then installs `mailmind run` as a systemd user service
   (Linux, `~/.config/systemd/user/mailmind.service`) or a launchd agent (macOS,
   `~/Library/LaunchAgents/com.mailmind.plist`), starts it, checks a few seconds later that it
   is still running (else shows the last log lines) and prints how to see its logs and stop it.
   Declining is fine (shown as skipped). On Linux, a user service stops when you log out
   unless linger is on: `sudo loginctl enable-linger $USER` (init only prints this).
   A rerun skips this step only if the running service matches the unit init would write and the
   config and env file are unchanged since init or `mailmind restart` last started it; otherwise
   it asks to reinstall and restart.


It needs an interactive terminal unless every step is already done.

## Upgrading

```sh
git pull
mailmind restart
```

`mailmind restart` restarts the background service (systemd user unit or launchd agent; it
loads the launchd agent if it is not loaded) and shows the last log lines. Only when
dependencies changed, run `uv tool install --editable . --reinstall` first. Without an
installed service it points you to `mailmind init`.

## MCP server

`mailmind mcp` runs an [MCP](https://modelcontextprotocol.io) server over stdio so other agents
(Claude Code, Claude Desktop, ...) can query your mail. It uses the normal config and data dir
(`--config` / `MAILMIND_CONFIG`), needs no `ANTHROPIC_API_KEY` or Telegram variables, calls neither
Claude nor Telegram, and never changes anything in Gmail (the Gmail scope is read-only). stdout
carries the protocol; logs (including the active capabilities) go to stderr.

Access is a read-only base plus opt-in capabilities, with the same tools and schemas as the
assistant:

| Capability | Tools | Notes |
| --- | --- | --- |
| base (always) | `search_threads`, `get_thread`, `stats` | local database only (`search_threads` with `open_for=reply|action` lists open items) |
| `state` | + `mark_done`, `snooze`, `set_sender_rule`, `unlink_thread`, `reopen_thread` | mailmind's local state only |
| `gmail` | + `search_gmail` | read-only fetch of older mail into the local DB; needs a prior `mailmind auth`, otherwise the server refuses to start |

Never exposed: `sync_now`, `send_digest`, triage, or anything that calls Claude or Telegram.
Select capabilities with `mailmind mcp --allow state --allow gmail` (repeatable) or in the config
(`[mcp] allow = ["state"]`); the flag replaces the config value. The default is the read-only base,
and unknown capability names are an error. Tool failures (unknown thread id, bad input) come back
as MCP tool errors. Results contain untrusted email text: agents should treat it as data.

`get_thread` with `include_links: true` adds each message's links (`text`, `url`) from its HTML part.
Mail stored before this feature has none. When `[[mailboxes]]` are configured, `search_threads` and
`get_thread` also take `mailbox`; without it they read the main mailbox only.

Claude Code:

```sh
claude mcp add mailmind -- /path/to/mailmind mcp --allow state
```

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "mailmind": {
      "command": "/path/to/mailmind",
      "args": ["mcp", "--allow", "state"]
    }
  }
}
```

`mailmind run` may write the same database at the same time; the server waits briefly on a busy
database and commits its writes immediately.


## Development and publishing check

```
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

Scan the full git history for secrets (exits non-zero on a finding; also runs gitleaks if installed):

```
uv run python scripts/check_publishable.py
```

`tests/test_publishable.py` fails when a tracked doc or fixture holds an email address outside
`.example` / `example.com` / `example.org` (short allowlist in the test).

## MCP tool changes

Removed duplicates: `list_open_items(kind)` → `search_threads(open_for=reply|action)`;
`mark_done(done=false)` → `reopen_thread` (the `done` parameter is gone). The Telegram assistant
shares these definitions.
