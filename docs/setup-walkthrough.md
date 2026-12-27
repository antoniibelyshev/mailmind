# Setup walkthrough: `mailmind init` on a clean machine

This is the whole setup: install the command, then run `mailmind init` and answer its
prompts. Nothing else is needed first. The transcript below is the wizard's real output
(generated from the end-to-end test in `tests/test_setup.py`, with the example user `jane`);
lines after a prompt are what the owner types. `tests/test_setup.py` fails if the wizard's
prompts or instructions drift from this page, so it stays accurate.

You need: Python tooling (`uv`), a Claude subscription (Claude Code) or an API key, a Google
account with Gmail, and the Telegram app.

## 1. Install

```
git clone <repo-url> mailmind && cd mailmind
uv tool install --editable .
mailmind init
```

(If `mailmind` is not found, run `uv tool update-shell` and open a new terminal.)

## 2. What `mailmind init` does

Five steps, each skipped when it already works; it stops at the first failure and prints a
`fix:` line. Rerun `mailmind init` after fixing: finished steps are kept.

| Step | Owner's actions outside the terminal |
| --- | --- |
| 1. Config, data directory and database | none |
| 2. Claude backend | log in once with `claude` (subscription) or set `ANTHROPIC_API_KEY` |
| 3. Gmail access | create an OAuth client in the Google Cloud Console, download its JSON, approve access in the browser |
| 4. Telegram bot | create a bot with BotFather, copy its token, press Start in the bot's chat and send a message |
| 5. Background service | none (answer `y`) |

### Actions in the Google Cloud Console (step 3)

Follow the numbered list the wizard prints (see the transcript): create a project, enable
the Gmail API, configure the OAuth consent screen with yourself as a test user, create an
OAuth client ID of type "Desktop app", click "Download JSON". Give the wizard the path of
that file. It copies it into the data directory (mode 0600) and opens the browser: choose
your account, click "Continue" past Google's "not verified" warning (it is your own app) and
allow read access.

### Actions in BotFather and Telegram (step 4)

In Telegram, open the chat with **BotFather**, send `/newbot`, give a display name and a
username ending in `bot`, and copy the token from the "Done!" message. Paste it at the hidden
prompt. Then open your new bot (the wizard prints the `t.me/...` link), press **Start** and
send any message such as `hello`. The wizard finds your chat id, sends a test message and asks
whether it arrived. Token and chat id are saved to the env file (mode 0600). If Telegram
rejects an already saved token, the wizard asks for a new one and replaces the old one only
after the test message is confirmed.

## 3. Full transcript

```
$ mailmind init


[1/5] Config, data directory and database
Wrote example config: /home/jane/.config/mailmind/config.toml
Database ready: /home/jane/.local/share/mailmind/mailmind.db (schema v5)

[2/5] Claude backend
mailmind needs Claude to triage mail and answer questions. Two ways to reach it:
  - Claude subscription login: install Claude Code (https://claude.com/claude-code), run
    `claude` once in a terminal and log in. Usage counts against your plan's limits.
  - API key: set ANTHROPIC_API_KEY (API billing; create one at
    https://console.anthropic.com/ under API keys) in your environment or in /home/jane/.config/mailmind/env.

  1) Claude Code login (`claude` found on PATH)
  2) Enter a Claude Code command ([llm] claude_path), e.g. "CLAUDE_CONFIG_DIR=~/.claude-personal claude"
Which one should mailmind use? [1-2, default 1]: 1
Checking with one tiny Claude call...
Claude works; saved [llm] backend = 'claude-code' to /home/jane/.config/mailmind/config.toml

[3/5] Gmail access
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

Path of the downloaded JSON file (empty to stop): ~/Downloads/client_secret_1234.json
Copied to /home/jane/.local/share/mailmind/credentials.json (mode 0600).
Opening the browser for Google sign-in. Choose your account; Google warns that the app is not verified: click "Continue" (it is your own app), then allow read access.
Authorized as jane@gmail.com (read-only). Token saved: /home/jane/.local/share/mailmind/token.json

[4/5] Telegram bot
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

Telegram bot token (input hidden): (hidden)
Bot: @jane_mailmind_bot
Now open your bot in Telegram (t.me/jane_mailmind_bot), press Start and send it any message, e.g. hello. Waiting up to 30s (Ctrl-C to stop)...
chat id: 42  (private)
Sending a test message to that chat...
Did the message 'mailmind test message' arrive in Telegram? [Y/n] y
Telegram works; saved token and chat id to /home/jane/.config/mailmind/env (mode 0600).

[5/5] Background service
mailmind can run in the background as a systemd user service: it starts now and at every login,
syncs mail, sends alerts and the digest, and answers the Telegram chat.
Command: /home/jane/.local/bin/mailmind --config /home/jane/.config/mailmind/config.toml run
Install and start it now? [Y/n] y
Wrote /home/jane/.config/systemd/user/mailmind.service
Started; checking that it keeps running (5s)...
Note: systemd stops user services when you log out, unless "linger" is on for your user.
To keep mailmind running without a login session (e.g. on a server), run once:
  sudo loginctl enable-linger jane

  logs: journalctl --user -u mailmind -f
  stop: systemctl --user stop mailmind  (stop for good: systemctl --user disable --now mailmind)
mailmind is running as a systemd user service (/home/jane/.config/systemd/user/mailmind.service).

Summary:
  Config, data directory and database: done
  Claude backend: done
  Gmail access: done
  Telegram bot: done
  Background service: done
All set.
```

## 4. Rerunning

`mailmind init` is safe to rerun: every step that already works prints
`Already set up; skipping.` and the summary shows `skipped (already done)`. Nothing is
rewritten and no prompt appears.

Manual reference for each step (config keys, Gmail and Claude details, `run` vs cron) is in
[guide.md](guide.md).
