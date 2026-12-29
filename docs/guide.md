# mailmind guide

Reference for configuration, setup details, running and behaviour. Commands and MCP: [cli.md](cli.md).
A full `mailmind init` transcript: [setup-walkthrough.md](setup-walkthrough.md).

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
6. Run `mailmind auth` (`mailmind init` does this for you); approve access in the browser. The token is cached in
   `<data_dir>/token.json` (mode 0600) and refreshed automatically.
7. `mailmind run` (or `mailmind sync`) syncs. The first run backfills `[sync] backfill_days` (default 30)
   days; later runs are incremental via the Gmail history API, falling back to a bounded
   re-list if the stored history id has expired.

To classify older mail later, run `mailmind sync --backfill 60` (any positive number of
days). It stores mail of that window that is not stored yet, skips everything already stored
(triage and alert state are kept), and leaves the incremental history id alone. Backfilled
threads are triaged like any other, but are marked as notified so they never trigger alerts.
Triage handles `[triage] batch_limit` (default 20) threads per run, so
`mailmind run` works through it.


**Revoked or expired token:** run `mailmind auth` again; it repeats the browser sign-in and replaces `token.json`. `mailmind run` logs the failure and keeps retrying until you do.

### Extra mailboxes

mailmind can sync more Gmail accounts, for example one that only receives alerts from a portal:

```toml
[[mailboxes]]
name = "flats"
```

1. In the Google Cloud Console, add the new address as a test user of the same project.
2. Run `mailmind auth --mailbox flats` and sign in with the new account. It prints the address it
   was given access to; the token is separate from the main one.
3. Run `mailmind restart`. Every cycle now syncs it too, after the main mailbox.

Each extra mailbox has its own database in `<data_dir>/mailboxes/<name>/`. Its mail is only stored:
no triage, alerts, digest or chat, and no Claude calls. Other agents read it over MCP with the
`mailbox` argument. If its login expires, the main mailbox keeps working; `/sync` and the log say so.

## Telegram setup

mailmind uses its own dedicated bot; do not reuse a token from anything else.

1. In Telegram, talk to [@BotFather](https://t.me/BotFather): `/newbot`, pick a name, and copy
   the token.
2. Run `mailmind init` (it skips finished steps). Its Telegram step asks for the token (hidden input; if
   `MAILMIND_TELEGRAM_TOKEN` is already set it is used without asking) and checks it with
   Telegram (if Telegram rejects the saved token, it asks for a new one). Then send any message to your new bot: the command prints the chat id of each
   incoming message (not the text). On a terminal it asks before saving (and lets you pick if
   several chats wrote); it then writes `MAILMIND_TELEGRAM_TOKEN` and
   `MAILMIND_TELEGRAM_CHAT_ID` to the env file `~/.config/mailmind/env` (mode 0600, other
   lines kept). Without a terminal it saves only when exactly one chat was seen.
   `run` and `digest --send` read that file themselves, so nothing needs exporting.
3. Only that chat is served; messages from every other chat are ignored silently.

Options in `config.toml`: `[digest] time = "08:00"` (local time), `[notify] min_priority = 4`
and `quiet_hours = "22:00-07:00"`. Alerts are sent once per thread with priority >=
`min_priority` or from a VIP sender; during quiet hours they are held and included in the next
digest instead. A snoozed thread ("Remind later", or asked in chat) is alerted once more when
the snooze ends, whatever its priority. If new mail arrives in it (or in a linked thread)
before that, the reminder comes right away instead; your own reply leaves it at its time.

### One bot for all your projects (telegram-hub)

Instead of a bot of its own, mailmind can share the bot of a local telegram-hub, where it gets its
own topic. With the hub set up and running:

1. Register mailmind: `telegram-hub project add mailmind`.
2. In `config.toml`, set `[telegram] hub_project = "mailmind"`.
3. `mailmind restart`.

The token and chat id variables are then not used; remove the line to go back to them. Chat,
commands, buttons, alerts and the digest work as described below, with these differences:

- Outside its topic, name mailmind: `/mailmind what needs a reply?`. The answer comes back there;
  the digest always goes to the topic.
- Each new message starts a thread, also inside the topic.
- While Telegram is unreachable, alerts wait in the hub. A reply to one that waited longer than a
  minute starts a new thread; its buttons work.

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
If sending the daily digest fails partway, mailmind retries it the same day with growing pauses
(1 minute, doubling up to 1 hour) and sends only the messages that did not get through.

Auto-close: when a later mail settles an earlier request (for example a payment receipt for
an invoice request), mailmind closes the request on its own and says so right after the cycle,
in one short message: what was closed (subject, who asked) and why (the reason it found), with
an **↩ Undo** button. Several closes in one cycle share one message with one Undo button each.
Undo reopens the item, edits the message to say so and stops mailmind from closing that pair
again. Reply to the message (for example "why?") to ask about it. The mail that caused the
close sends no alert of its own, unless it also asks you for something new: then only the earlier
request is closed, and the new one stays open and alerts as usual. During `[notify] quiet_hours` nothing is sent; the next digest
lists the closes under "Closed automatically" (with the reason and an Undo button). `mailmind run` sends announcements; buttons and replies work while it is live.
`mailmind run` sends announcements; buttons and replies work while it is live.

CLI equivalents: `mailmind digest [--send]`, `mailmind sync`, `mailmind ask`.


## Running

`mailmind init` installs `mailmind run` as the background service (step 5), so there is one way
to run it. It needs a Claude backend (an `ANTHROPIC_API_KEY` or a `claude` login, see Claude
access), the Telegram variables and a prior `mailmind auth` (init does all three). Run it as the
same user that did the `claude` login, with a `PATH` that finds `claude`. mailmind reads
`~/.config/mailmind/env` itself, so service files need no secrets.

`mailmind run` is one long-running process. Every `sync.interval_minutes` it runs
sync → triage → alerts, sends the digest when due, and answers the chat. The cycle runs in
the background (starting right away), so the chat answers while a sync or triage is in
progress; each cycle logs `cycle started` and `cycle finished: <summary>`. A `/sync` (or
"sync now") during a running cycle replies that a sync is already running instead of
starting a second one. Errors are logged and retried with backoff; Ctrl-C / SIGTERM stops
it cleanly without waiting for a running cycle.

The former `mailmind tick` (one-shot, for cron) is gone; `run` replaces it. A service installed earlier that runs
`mailmind --config ... run` (launchd `com.mailmind`, systemd `mailmind.service`) needs no
change; `mailmind restart` after `git pull` is enough. A cron line that called `tick` must be
replaced by `mailmind init` (installs the service) or a foreground `mailmind run`.

By hand, the units `init` writes look like this. Use the full path of `mailmind` and, with the
`claude` backend, put the directory of `claude` on `PATH`.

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
(`launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.mailmind.plist`; stop:
`launchctl bootout gui/$(id -u)/com.mailmind`):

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
   (`linked_threads` lists the others). Done/snooze apply to all of them (except to a request
   that auto-close already closed, see 6). Gmail thread ids are
   not changed. A new follow-up thread alerts once, like any new thread.
5. Undo: `mailmind unlink THREAD [OTHER]` (or ask the assistant; MCP `unlink_thread` with the
   `state` capability) splits a wrong link; an unlinked pair is never linked again automatically.
6. Auto-close: Claude also says whether the later mail *resolves* the earlier one (settles what
   it asked of you: a calendar acceptance, a payment receipt, a "fixed" notice; never a reminder,
   "still waiting", postponement, decline or another order/role). When the earlier thread is an
   open needs-action/needs-reply item at most `[links] auto_close_window_days` (30) older, the
   later mail is not yours and not noise, and the confidence is at least
   `[links] auto_close_confidence` (0.85), the earlier item is marked done locally (Gmail is not
   touched) and linked to the later mail. If the later mail itself needs action or a reply, only
   the earlier request (with older threads of the item) is closed: the later mail stays open for
   its new request, and Done, Snooze and Undo then act on the two separately (the closed
   request must be reopened before it can be snoozed). New mail in the closed
   request's thread reopens that thread and never closes the new request. Nothing is closed
   when the linked item holds another open request besides these two (needs-action/needs-reply,
   snoozed ones included). `[links] auto_close = false` turns this off. Undo:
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

