import base64
import json

import anyio
import pytest
from mcp import Client

from conftest import add_thread
from mailmind import assistant, cli, db, gmail, mcp_server, runner
from mailmind.config import Settings, load_settings
from mailmind.mime import MAX_LINKS, parse_message
from mailmind.runner import Pipeline
from mailmind.sync import SyncResult, upsert_message
from mailmind.triage import TriageRun

HTML = """<html><head><style>a{}</style></head><body>
<a href="https://example.com/expose/1?a=1&amp;b=2"><img alt="Photo"><div>2 rooms</div>900 EUR</a>
<a href="https://example.com/expose/1?a=1&amp;b=2"><img alt="Photo"><div>2 rooms</div>900 EUR</a>
<a href="mailto:x@example.com">mail</a><a href="javascript:alert(1)">bad</a><a>none</a>
<a href="https://example.com/unclosed">first<a href="http://example.com/2">second</a>
</body></html>"""
LINKS = [
    {"text": "Photo 2 rooms 900 EUR", "url": "https://example.com/expose/1?a=1&b=2"},
    {"text": "first", "url": "https://example.com/unclosed"},
    {"text": "second", "url": "http://example.com/2"},
]


def part(mime, text):
    return {"mimeType": mime, "body": {"data": base64.urlsafe_b64encode(text.encode()).decode()}}


def message(*parts, mid="m1"):
    return {
        "id": mid,
        "threadId": f"t-{mid}",
        "internalDate": "1800000000000",
        "payload": {"mimeType": "multipart/alternative", "headers": [], "parts": list(parts)},
    }


def write_config(tmp_path, body='[[mailboxes]]\nname = "flats"\n'):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'data_dir = "{tmp_path / "data"}"\n{body}')
    return cfg


def test_links_are_kept_even_when_the_body_is_plain_text():
    rec = parse_message(message(part("text/plain", "two flats"), part("text/html", HTML)))
    assert rec["body_text"] == "two flats"
    assert json.loads(rec["links"]) == LINKS
    assert parse_message(message(part("text/plain", "https://x.com")))["links"] is None


def test_links_are_capped():
    html = "".join(f'<a href="https://x.com/{i}">{i}</a>' for i in range(MAX_LINKS + 5))
    assert len(json.loads(parse_message(message(part("text/html", html)))["links"])) == MAX_LINKS


def test_get_thread_returns_links_only_on_request(conn):
    upsert_message(conn, parse_message(message(part("text/html", HTML))))
    assert "links" not in assistant.get_thread(conn, "t-m1")["messages"][0]
    shown = assistant.execute_tool(conn, "get_thread", {"id": "t-m1", "include_links": True})
    assert shown["messages"][0]["links"] == LINKS


def test_get_thread_links_of_mail_stored_before_the_column(conn):
    add_thread(conn, "old")
    assert assistant.get_thread(conn, "old", include_links=True)["messages"][0]["links"] == []


def test_links_do_not_retriage_stored_mail(conn):
    rec = parse_message(message(part("text/html", HTML)))
    upsert_message(conn, {**rec, "links": None})
    conn.execute("UPDATE threads SET triaged_at = 1")
    assert upsert_message(conn, rec) is False
    assert conn.execute("SELECT triaged_at FROM threads").fetchone()[0] == 1


def test_mailbox_settings_are_separate_but_share_the_oauth_client(tmp_path):
    settings = load_settings(write_config(tmp_path), env={})
    box = settings.for_mailbox("flats")
    assert box.db_path == tmp_path / "data/mailboxes/flats/mailmind.db"
    assert box.token_path == tmp_path / "data/mailboxes/flats/token.json"
    assert box.credentials_file == settings.credentials_file
    with pytest.raises(ValueError, match="unknown mailbox"):
        settings.for_mailbox("other")
    assert load_settings(write_config(tmp_path, ""), env={}).mailboxes == ()


@pytest.mark.parametrize(
    "body",
    [
        "[[mailboxes]]\n",
        '[[mailboxes]]\nname = "../main"\n',
        '[[mailboxes]]\nname = "a"\n[[mailboxes]]\nname = "a"\n',
        '[mailboxes]\nname = "a"\n',
    ],
)
def test_bad_mailbox_config_is_rejected(tmp_path, body):
    with pytest.raises(ValueError, match="mailboxes"):
        load_settings(write_config(tmp_path, body), env={})


def test_failing_mailbox_does_not_fail_the_cycle(conn):
    def broken():
        raise gmail.AuthError("expired")

    pipeline = Pipeline(
        Settings(),
        conn,
        lambda c: SyncResult("incremental"),
        lambda c: TriageRun(),
        mailbox_syncs={"flats": broken, "other": lambda: SyncResult("backfill", 3)},
    )
    result = pipeline.cycle()
    assert not result.failed
    assert "mailmind auth --mailbox flats" in result.summary()
    assert "Mailbox other (backfill): 3 fetched." in result.summary()


class FakeGmail:
    def profile_history_id(self):
        return "7"

    def profile_email(self):
        return "flats@example.com"

    def list_message_ids(self, query):
        return iter(["m1"])

    def get_message(self, message_id):
        return message(part("text/html", HTML), mid=message_id)


def test_auth_sync_and_mcp_use_the_mailbox_only(tmp_path, monkeypatch, capsys):
    cfg = write_config(tmp_path)
    tokens = []
    monkeypatch.setattr(
        gmail, "load_credentials", lambda c, token, interactive, **kw: tokens.append(token)
    )
    monkeypatch.setattr(gmail.RestGmailClient, "from_credentials", lambda creds: FakeGmail())
    monkeypatch.setattr(gmail, "try_client", lambda settings: None)
    assert cli.main(["--config", str(cfg), "auth", "--mailbox", "flats"]) == 0
    assert "flats@example.com" in capsys.readouterr().out
    assert cli.main(["--config", str(cfg), "sync", "--mailbox", "nope"]) == 1

    settings = load_settings(cfg, env={})
    main = db.connect(settings.db_path)
    pipeline = runner.build_pipeline(settings, main)
    assert pipeline.mailbox_syncs["flats"]().fetched == 1
    assert set(tokens) == {settings.for_mailbox("flats").token_path}
    assert main.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0

    boxes = {"flats": settings.for_mailbox("flats").db_path, "new": tmp_path / "none.db"}

    async def call():
        async with Client(mcp_server.build_server(main, ("state",), mailboxes=boxes)) as c:
            tools = {t.name: t.input_schema["properties"] for t in (await c.list_tools()).tools}
            out = [
                await c.call_tool(name, args)
                for name, args in [
                    ("search_threads", {"mailbox": "flats"}),
                    ("search_threads", {}),
                    ("get_thread", {"id": "t-m1", "mailbox": "flats", "include_links": True}),
                    ("search_threads", {"mailbox": "new"}),
                    ("mark_done", {"id": "t-m1", "mailbox": "flats"}),
                ]
            ]
            return tools, out

    tools, out = anyio.run(call)
    main.close()
    assert "mailbox" in tools["search_threads"] and "mailbox" not in tools["mark_done"]
    assert "mailbox" not in assistant.TOOLS[0]["input_schema"]["properties"]
    found, in_main, thread, unsynced, refused = [json.loads(r.content[0].text) for r in out]
    assert [t["id"] for t in found] == ["t-m1"]
    assert in_main == []
    assert thread["messages"][0]["links"] == LINKS
    assert "not been synced" in unsynced["error"]
    assert out[4].is_error and "cannot read mailbox" in refused["error"]


def test_auth_refuses_the_main_account_for_a_mailbox(tmp_path, monkeypatch, capsys):
    cfg = write_config(tmp_path)
    token = load_settings(cfg, env={}).for_mailbox("flats").token_path

    def fake_login(credentials_path, token_path, interactive, choose_account=False):
        assert choose_account
        gmail.save_token(token_path, "{}")

    monkeypatch.setattr(gmail, "load_credentials", fake_login)
    monkeypatch.setattr(gmail.RestGmailClient, "from_credentials", lambda creds: FakeGmail())
    monkeypatch.setattr(gmail, "try_client", lambda settings: FakeGmail())
    assert cli.main(["--config", str(cfg), "auth", "--mailbox", "flats"]) == 1
    assert "is the main mailbox" in capsys.readouterr().err
    assert not token.exists()
