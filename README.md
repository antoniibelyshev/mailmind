# mailmind

Personal tool that reads your Gmail (read-only), triages mail with Claude, and sends
alerts/digests and answers questions over a Telegram bot. Runs on your own machine.

## Development

```
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

## Usage

`uv run mailmind init` creates the data dir, the SQLite DB and an example config.

## Configuration

TOML file at `~/.config/mailmind/config.toml` (override with `--config` or `MAILMIND_CONFIG`):
`data_dir`, `[models] triage/assistant`, `[sync] interval_minutes`, `[digest] time`.
See the commented example written by `init`.

Secrets are read **only** from environment variables: `ANTHROPIC_API_KEY`,
`MAILMIND_TELEGRAM_TOKEN`, `MAILMIND_TELEGRAM_CHAT_ID`.

## Gmail setup

mailmind only requests the `https://www.googleapis.com/auth/gmail.readonly` scope.

1. In the [Google Cloud Console](https://console.cloud.google.com/) create a project.
2. Enable the **Gmail API** (APIs & Services → Library).
3. Configure the OAuth consent screen (External, add yourself as a test user).
4. Create credentials → **OAuth client ID** → application type **Desktop app**.
5. Download the JSON and save it as `<data_dir>/credentials.json`
   (default `~/.local/share/mailmind/credentials.json`, or set `[sync] credentials_path`).
6. Run `uv run mailmind auth`; approve access in the browser. The token is cached in
   `<data_dir>/token.json` (mode 0600) and refreshed automatically.
7. Run `uv run mailmind sync`. The first run backfills `[sync] backfill_days` (default 30)
   days; later runs are incremental via the Gmail history API, falling back to a bounded
   re-list if the stored history id has expired.
