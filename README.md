# mailmind

Personal tool that reads your Gmail (read-only), triages mail with Claude, and sends
alerts/digests and answers questions over a Telegram bot. Runs on your own machine.

## Install

Requirements: [uv](https://docs.astral.sh/uv/), a Claude login ([Claude Code](https://claude.com/claude-code)) or an API key, Gmail and Telegram.

```
uv tool install --editable .
mailmind init     # guided setup: config, Claude, Gmail, Telegram, background service
```

## Use

```
mailmind run              # sync, triage, alerts, digest and chat (init installs it as a service)
mailmind ask "question"   # ask about your stored mail (or just message the Telegram bot)
mailmind digest [--send]  # print the daily digest, or send it to Telegram
mailmind restart          # after git pull
mailmind auth             # re-authorize Gmail if the token was revoked
mailmind mcp              # serve your mail to other agents over MCP
```

## Docs

[Guide](docs/guide.md) · [Commands and MCP](docs/cli.md) · [Setup walkthrough](docs/setup-walkthrough.md)

## License

MIT, see [LICENSE](LICENSE).
