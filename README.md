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
