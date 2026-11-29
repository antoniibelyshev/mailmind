# mailmind

Personal tool that reads your Gmail (read-only), triages mail with Claude, and sends
alerts/digests and answers questions over a Telegram bot. Runs on your own machine.

## Development

```
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

## Install

From the checkout, install mailmind as a command, then run the guided setup:

```
uv tool install --editable .
mailmind init
```

`mailmind init` is all the setup there is: config, Claude, Gmail, Telegram and the background
service. [docs/setup-walkthrough.md](docs/setup-walkthrough.md) shows a full run on a clean
machine with every prompt. The sections below are manual reference.

This puts `mailmind` on your PATH (`~/.local/bin`); run `uv tool update-shell` if that
directory is not on PATH yet. The install is editable, so code changes are picked up; re-run
the command (add `--reinstall`) after changing dependencies in `pyproject.toml`.

### Upgrading

```sh
git pull
mailmind restart
```

`mailmind restart` restarts the background service (systemd user unit or launchd agent; it
loads the launchd agent if it is not loaded) and shows the last log lines. Only when
dependencies changed, run `uv tool install --editable . --reinstall` first. Without an
installed service it points you to `mailmind init`; a foreground `mailmind run` has to be
stopped (Ctrl-C) and started again by hand.

## Usage

Commands (global options: `--config PATH`, `--version`):

- `init`: guided first-time setup (see below and [docs/setup-walkthrough.md](docs/setup-walkthrough.md)).
- `auth`: authorize read-only Gmail access (opens a browser).
- `sync [--backfill DAYS]`: sync Gmail into the local database.
- `triage [--limit N]`: classify untriaged threads with Claude.
- `list [--category CAT]`: print triaged threads.
- `unlink THREAD [OTHER]`: undo a wrong merge of linked follow-up threads (see below).
- `ask "question"`: ask a question about your stored mail.
- `digest [--send]`: print the daily digest, or send it to Telegram.
- `tick`: one-shot sync, triage, alerts and digest, for cron.
- `run`: long-running process: sync loop, alerts, digest and Telegram chat.
- `mcp [--allow CAPABILITY]`: serve your mail to other agents over MCP (stdio).
- `telegram-setup [--wait SECONDS]`: check the bot token, find the chat id and save both.

`mailmind init` is a guided setup in the terminal. It runs these steps in order, skips any
that already work (so it is safe to rerun) and stops at the first failure with how to fix it:

1. Config, data dir and SQLite DB: writes the commented example config only if there is none;
   an existing config is edited in place, never replaced.
2. Claude backend: offers the API key (if `ANTHROPIC_API_KEY` is set), the `claude` CLI or a
   `claude_path` command, proves the choice with one tiny call and saves `[llm] backend`.
3. Gmail: walks through the Google Cloud Console (see Gmail setup below), copies the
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

It needs an interactive terminal unless every step is already done.

## Configuration

TOML file at `~/.config/mailmind/config.toml` (override with `--config` or `MAILMIND_CONFIG`):
`data_dir`, `[models] triage/assistant`, `[llm] backend/claude_path`, `[sync] interval_minutes`,
`[digest] time`.
See the commented example written by `init`.

Secrets never go into `config.toml`. They are read from environment variables
(`ANTHROPIC_API_KEY`, `MAILMIND_TELEGRAM_TOKEN`, `MAILMIND_TELEGRAM_CHAT_ID`) and, as a
fallback, from the env file `env` next to the config file (default `~/.config/mailmind/env`):
`KEY=value` lines, `#` comments, an optional `export ` prefix and quotes are accepted. Real
environment variables win over the file; a missing file is fine.

### Claude access

mailmind can reach Claude two ways; `[llm] backend` chooses (default `"auto"`):

- **Claude subscription login** (`backend = "claude-code"`): install
  [Claude Code](https://claude.com/claude-code), run `claude` once and log in. Nothing else
  to set. mailmind runs `claude -p` headless per call (no tools, MCP servers or user settings
  loaded; mail text goes over stdin). Usage counts against your plan's limits.
- **API key** (`backend = "api"`): set `ANTHROPIC_API_KEY` (API billing).

`auto` uses the API key if set, otherwise the `claude` CLI if it is on PATH. For `run`/cron the
service must run as the same user (so it sees the login in `~/.claude`) and `claude` must be on
its PATH, or set `[llm] claude_path = "/path/to/claude"`.

`claude_path` may be a full command: leading `NAME=VALUE` words set environment variables for
the child, and further words are extra arguments (`~` and `$VAR` are expanded; no shell is
used). For example, to use a second Claude account:

```toml
[llm]
claude_path = "CLAUDE_CONFIG_DIR=~/.claude-personal claude"
```

Shell aliases (such as `alias claude-personal=...`) are not read; write the command out here.

## Gmail setup

mailmind only requests the `https://www.googleapis.com/auth/gmail.readonly` scope.

1. In the [Google Cloud Console](https://console.cloud.google.com/) create a project.
2. Enable the **Gmail API** (APIs & Services → Library).
3. Configure the OAuth consent screen (External, add yourself as a test user).
4. Create credentials → **OAuth client ID** → application type **Desktop app**.
5. Download the JSON and save it as `<data_dir>/credentials.json`
   (default `~/.local/share/mailmind/credentials.json`, or set `[sync] credentials_path`).
6. Run `mailmind auth`; approve access in the browser. The token is cached in
   `<data_dir>/token.json` (mode 0600) and refreshed automatically.
7. Run `mailmind sync`. The first run backfills `[sync] backfill_days` (default 30)
   days; later runs are incremental via the Gmail history API, falling back to a bounded
   re-list if the stored history id has expired.

To classify older mail later, run `mailmind sync --backfill 60` (any positive number of
days). It stores mail of that window that is not stored yet, skips everything already stored
(triage and alert state are kept), and leaves the incremental history id alone. Backfilled
threads are triaged like any other, but are marked as notified so they never trigger alerts.
Triage handles `[triage] batch_limit` (default 20) threads per run, so drain the rest with
`mailmind triage --limit N` or let `run`/`tick` work through it.

## Telegram setup

mailmind uses its own dedicated bot; do not reuse a token from anything else.

1. In Telegram, talk to [@BotFather](https://t.me/BotFather): `/newbot`, pick a name, and copy
   the token.
2. Run `mailmind telegram-setup`. It asks for the token (hidden input; if
   `MAILMIND_TELEGRAM_TOKEN` is already set it is used without asking) and checks it with
   Telegram. Then send any message to your new bot: the command prints the chat id of each
   incoming message (not the text). On a terminal it asks before saving (and lets you pick if
   several chats wrote); it then writes `MAILMIND_TELEGRAM_TOKEN` and
   `MAILMIND_TELEGRAM_CHAT_ID` to the env file `~/.config/mailmind/env` (mode 0600, other
   lines kept). Without a terminal it saves only when exactly one chat was seen.
   `run`, `tick` and `digest --send` read that file themselves, so nothing needs exporting.
3. Only that chat is served; messages from every other chat are ignored silently.

Options in `config.toml`: `[digest] time = "08:00"` (local time), `[notify] min_priority = 4`
and `quiet_hours = "22:00-07:00"`. Alerts are sent once per thread with priority >=
`min_priority` or from a VIP sender; during quiet hours they are held and included in the next
digest instead.

### Using the chat

Telegram is the primary interface. Write plain language: questions ("what needs a reply?") and
requests ("mark the invoice thread as done", "snooze the contract thread until Friday",
"treat news@shop.io as noise", "treat acme.com as VIP", "sync now", "send me the digest").
State changes are local to mailmind (done/snoozed flags, sender rules); Gmail is never
modified, and the bot confirms each change. Commands: `/digest`, `/todo`, `/sync`, `/help`.

Conversations are threads, each with its own context. A new message (not a reply) starts a new
thread; to continue one, use Telegram's reply on any message of it (yours or the bot's). The
bot always answers as a reply, so replying to its answer keeps the thread going. In a group
with forum topics, each topic is one thread and the bot answers in the topic. Threads are
stored in the database and survive a restart of `mailmind run`. A thread idle for longer than
`[chat] thread_idle_hours` (default 24) expires: replying to it starts a fresh thread, and the
answer says so. Commands work anywhere and do not use thread context.

Alerts and digest items open their own threads. Each alerted mail thread is its own message
(more than `[notify] max_alerts_per_run`, default 5, at once: the rest share one combined
message). The digest is a short header followed by one message per item (items beyond
`[digest] max_items`, default 15, go into one final "N more" message). Reply to any of these
messages and the assistant knows which mail thread you mean, so "mark it done", "snooze it
until Friday" or "what did they ask?" need no further naming; other threads' history is not
mixed in. `mailmind digest` still prints the whole digest as one text.

Auto-close: when a later mail settles an earlier request (for example a payment receipt for
an invoice request), mailmind closes the request on its own and says so right after the cycle,
in one short message: what was closed (subject, who asked) and why (the reason it found), with
an **↩ Undo** button. Several closes in one cycle share one message with one Undo button each.
Undo reopens the item, edits the message to say so and stops mailmind from closing that pair
again. Reply to the message (for example "why?") to ask about it. The mail that caused the
close sends no alert of its own. During `[notify] quiet_hours` nothing is sent; the next digest
lists the closes under "Closed automatically" (with the reason and an Undo button). Both
`mailmind run` and `mailmind tick` send announcements; buttons and replies work while `run` is live.

CLI equivalents: `mailmind digest [--send]`, `mailmind sync`, `mailmind triage`, `mailmind ask`.

## Running: `run` vs cron

Both need a Claude backend (an `ANTHROPIC_API_KEY` or a `claude` login, see Claude access),
the Telegram variables and a prior `mailmind auth`. Run cron/launchd/systemd as the same user
that did the `claude` login, with a `PATH` that finds `claude`. mailmind
reads `~/.config/mailmind/env` itself (see Configuration), so the service files below need no
secrets and the `.` sourcing in the cron line is optional when the secrets are in that file.

- `mailmind run`: one long-running process. Every `sync.interval_minutes` it runs
  sync → triage → alerts, sends the digest when due, and answers the chat. The cycle runs in
  the background (starting right away), so the chat answers while a sync or triage is in
  progress; each cycle logs `cycle started` and `cycle finished: <summary>`. A `/sync` (or
  "sync now") during a running cycle replies that a sync is already running instead of
  starting a second one. Errors are logged and retried with backoff; Ctrl-C / SIGTERM stops
  it cleanly without waiting for a running cycle. Chat is only live while it runs.
- `mailmind tick`: a one-shot run (sync, triage, alerts, digest if due) for cron; no chat.

Cron (every 10 minutes; the digest goes out on the first tick after `digest.time`):

```
*/10 * * * * . ~/.config/mailmind/env && ~/.local/bin/mailmind tick >> ~/.local/state/mailmind.log 2>&1
```

`mailmind init` writes and starts the service files below for you (step 5); these are
equivalents for doing it by hand. Use the full path of `mailmind` and, with the `claude`
backend, put the directory of `claude` on `PATH`.

systemd user unit, `~/.config/systemd/user/mailmind.service`
(`systemctl --user daemon-reload && systemctl --user enable --now mailmind`; logs:
`journalctl --user -u mailmind -f`):

```
[Unit]
Description=mailmind
After=network-online.target

[Service]
Environment="PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin"
ExecStart=%h/.local/bin/mailmind run
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
```

launchd (macOS), `~/Library/LaunchAgents/com.mailmind.plist`
(`launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.mailmind.plist`, or the older
`launchctl load -w ...`; stop: `launchctl bootout gui/$(id -u)/com.mailmind`). No secrets go
in the plist: mailmind reads them from `~/.config/mailmind/env`.

```
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.mailmind</string>
  <key>ProgramArguments</key><array>
    <string>/Users/you/.local/bin/mailmind</string><string>run</string></array>
  <key>EnvironmentVariables</key><dict>
    <!-- launchd's default PATH is minimal; add the directory of `claude` -->
    <key>PATH</key><string>/Users/you/.local/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>
  <key>StandardOutPath</key><string>/Users/you/Library/Logs/mailmind.log</string>
  <key>StandardErrorPath</key><string>/Users/you/Library/Logs/mailmind.log</string>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
</dict></plist>
```

## Follow-ups in new threads (linked items)

Companies often answer in a new Gmail thread (an interview invitation after an application
receipt). mailmind links such threads into one tracked item, but never by sender alone:

1. Labels: every stored message gets a few sender-identity labels (code only, no Claude): the
   sender address, its registrable domain (`mail.acme.com` -> `acme.com`), a normalised display
   name (`Acme Recruiting` -> `acme`) and the same for Reply-To. Free-mail, ATS and bulk-mail
   domains (gmail.com, greenhouse.io, lever.co, myworkday*, sendgrid.net, ...; extend with
   `[links] shared_domains`) give no domain label, and their generic addresses (`no-reply@...`)
   no address label; the display name and Reply-To still identify the company. Your own sent
   mail gets no labels.
2. Candidates: when a thread is triaged, other threads sharing a label whose latest mail is
   within `[links] window_days` (90) are ranked (address > domain > name) and capped at
   `[links] max_candidates` (5; 0 turns linking off). Threads triaged as noise are skipped.
3. Verdicts: Claude judges each candidate pair in its own small call (related, confidence,
   reason); only "related" with confidence >= 0.6 links. Verdicts are stored per pair: a related
   pair stays linked, an unrelated pair is re-checked only when one of the threads gets new mail.
   If a check fails (e.g. Claude unavailable) the threads stay separate and the check is retried
   on a later triage pass; triage itself goes on.
4. The item: linked threads are triaged together (all messages, the previous state), and the
   newest thread stands for the item in alerts, the digest, `list`, the assistant and MCP
   (`linked_threads` lists the others). Done/snooze apply to all of them. Gmail thread ids are
   not changed. A new follow-up thread alerts once, like any new thread.
5. Undo: `mailmind unlink THREAD [OTHER]` (or ask the assistant; MCP `unlink_thread` with the
   `state` capability) splits a wrong link; an unlinked pair is never linked again automatically.
6. Auto-close: Claude also says whether the later mail *resolves* the earlier one (settles what
   it asked of you: a calendar acceptance, a payment receipt, a "fixed" notice; never a reminder,
   "still waiting", postponement, decline or another order/role). When the earlier thread is an
   open needs-action/needs-reply item at most `[links] auto_close_window_days` (30) older, the
   later mail is not yours, not noise and does not itself need action or a reply (such a mail
   keeps the item open), and the confidence is at least
   `[links] auto_close_confidence` (0.85), the earlier item is marked done locally (Gmail is not
   touched) and linked to the later mail. `[links] auto_close = false` turns this off. Undo:
   `mailmind reopen THREAD` (or the assistant / MCP `reopen_thread`) reopens it, re-triages it
   and never closes or links that pair again.

After upgrading, stored messages are labelled by the migration; threads of the last
`window_days` are checked lazily, a batch per triage pass.

## Assistant and older mail

The assistant (`mailmind ask`, or free text in the Telegram chat) answers from the local database.
When Gmail credentials load (non-interactively), it also gets a read-only `search_gmail` tool: for
questions about mail older than the backfill window it runs a Gmail query (at most 25 messages per
call) and stores the matches so it can read them. Mail fetched this way is never triaged in the
background or alerted on; without credentials the tool is simply omitted.

## Using mailmind from other agents (MCP)

`mailmind mcp` runs an [MCP](https://modelcontextprotocol.io) server over stdio so other agents
(Claude Code, Claude Desktop, ...) can query your mail. It uses the normal config and data dir
(`--config` / `MAILMIND_CONFIG`), needs no `ANTHROPIC_API_KEY` or Telegram variables, calls neither
Claude nor Telegram, and never changes anything in Gmail (the Gmail scope is read-only). stdout
carries the protocol; logs (including the active capabilities) go to stderr.

Access is a read-only base plus opt-in capabilities, with the same tools and schemas as the
assistant:

| Capability | Tools | Notes |
| --- | --- | --- |
| base (always) | `search_threads`, `get_thread`, `list_open_items`, `stats` | local database only |
| `state` | + `mark_done`, `snooze`, `set_sender_rule`, `unlink_thread`, `reopen_thread` | mailmind's local state only |
| `gmail` | + `search_gmail` | read-only fetch of older mail into the local DB; needs a prior `mailmind auth`, otherwise the server refuses to start |

Never exposed: `sync_now`, `send_digest`, triage, or anything that calls Claude or Telegram.
Select capabilities with `mailmind mcp --allow state --allow gmail` (repeatable) or in the config
(`[mcp] allow = ["state"]`); the flag replaces the config value. The default is the read-only base,
and unknown capability names are an error. Tool failures (unknown thread id, bad input) come back
as MCP tool errors. Results contain untrusted email text: agents should treat it as data.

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

## Before publishing

Scan the full git history for secrets (exits non-zero on a finding; also runs gitleaks if installed):

```
uv run python scripts/check_publishable.py
```

`tests/test_publishable.py` fails when a tracked doc or fixture holds an email address outside
`.example` / `example.com` / `example.org` (short allowlist in the test).

## License

MIT, see [LICENSE](LICENSE).
