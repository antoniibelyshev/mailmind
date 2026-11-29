import json

import anyio
import pytest
from mcp import Client

from conftest import add_thread
from mailmind import assistant, cli, gmail, mcp_server
from mailmind.config import Settings, load_settings, parse_mcp_allow

BASE = {"search_threads", "get_thread", "list_open_items", "stats"}
STATE = {"mark_done", "snooze", "set_sender_rule", "unlink_thread", "reopen_thread"}


@pytest.fixture
def seeded(conn):
    add_thread(conn, "t1", subject="Contract", sender="bob@acme.com")
    return conn


def run(conn, allow, fn, gmail_search=None):
    async def main():
        server = mcp_server.build_server(conn, allow, gmail_search)
        async with Client(server) as client:
            return await fn(client)

    return anyio.run(main)


def test_default_lists_only_base_tools_with_assistant_schemas(seeded):
    async def fn(client):
        return (await client.list_tools()).tools

    tools = run(seeded, (), fn)
    assert {t.name for t in tools} == BASE
    by_name = {t["name"]: t for t in assistant.TOOLS}
    for t in tools:
        assert t.input_schema == by_name[t.name]["input_schema"]
        assert t.description == by_name[t.name]["description"]


def test_capabilities_extend_tool_list(seeded):
    async def fn(client):
        return {t.name for t in (await client.list_tools()).tools}

    assert run(seeded, ("state",), fn) == BASE | STATE
    assert run(seeded, ("gmail",), fn, gmail_search=lambda q, n: []) == BASE | {"search_gmail"}


def test_read_tool_returns_json_text(seeded):
    async def fn(client):
        return await client.call_tool("search_threads", {"query": "body"})

    res = run(seeded, (), fn)
    assert not res.is_error
    assert json.loads(res.content[0].text)[0]["id"] == "t1"


def test_mark_done_with_state_changes_db(seeded):
    async def fn(client):
        return await client.call_tool("mark_done", {"id": "t1"})

    res = run(seeded, ("state",), fn)
    assert not res.is_error
    assert seeded.execute("SELECT done FROM threads WHERE id='t1'").fetchone()[0] == 1


def test_tool_outside_capabilities_is_refused(seeded):
    async def fn(client):
        return [
            await client.call_tool("mark_done", {"id": "t1"}),
            await client.call_tool("sync_now", {}),
            await client.call_tool("search_gmail", {"query": "x"}),
        ]

    for res in run(seeded, (), fn):
        assert res.is_error
    assert seeded.execute("SELECT done FROM threads WHERE id='t1'").fetchone()[0] == 0


def test_unknown_thread_and_bad_input_are_tool_errors(seeded):
    async def fn(client):
        return [
            await client.call_tool("get_thread", {"id": "nope"}),
            await client.call_tool("list_open_items", {"kind": "bogus"}),
            await client.call_tool("get_thread", {"id": "t1"}),  # server still alive
        ]

    missing, bad, ok = run(seeded, (), fn)
    assert missing.is_error and "no thread" in missing.content[0].text
    assert bad.is_error
    assert not ok.is_error


def test_search_gmail_uses_fake_client(seeded):
    calls = []

    def fake(query, limit):
        calls.append((query, limit))
        return [{"id": "g1", "subject": "old", "from": "x@y.com", "date": "2020-01-01"}]

    async def fn(client):
        return await client.call_tool("search_gmail", {"query": "before:2020/01/01", "limit": 3})

    res = run(seeded, ("gmail",), fn, gmail_search=fake)
    assert not res.is_error
    assert calls == [("before:2020/01/01", 3)]
    assert json.loads(res.content[0].text)[0]["id"] == "g1"


def test_gmail_search_failure_is_tool_error(seeded):
    def boom(query, limit):
        raise RuntimeError("quota")

    async def fn(client):
        return await client.call_tool("search_gmail", {"query": "x"})

    res = run(seeded, ("gmail",), fn, gmail_search=boom)
    assert res.is_error and "quota" in res.content[0].text


def test_parse_allow_rejects_unknown():
    assert parse_mcp_allow(["state", "gmail", "state"]) == ("state", "gmail")
    with pytest.raises(ValueError, match="unknown MCP capability"):
        parse_mcp_allow(["write"])


def _cfg(tmp_path, monkeypatch, extra=""):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'data_dir = "{tmp_path / "data"}"\n{extra}')
    monkeypatch.setenv("MAILMIND_CONFIG", str(cfg))
    return cfg


def test_config_allow_and_cli_flag_replaces_it(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch, '[mcp]\nallow = ["state"]\n')
    assert load_settings(cfg).mcp_allow == ("state",)
    seen = []
    monkeypatch.setattr(mcp_server, "serve", lambda s, allow: seen.append(tuple(allow)))
    assert cli.main(["mcp"]) == 0
    assert cli.main(["mcp", "--allow", "gmail"]) == 0
    assert seen == [("state",), ("gmail",)]


def test_cli_unknown_capability_fails_clearly(tmp_path, monkeypatch, capsys):
    _cfg(tmp_path, monkeypatch)
    assert cli.main(["mcp", "--allow", "write"]) == 1
    assert "unknown MCP capability" in capsys.readouterr().err


def test_gmail_without_credentials_refuses_to_start(tmp_path, monkeypatch, capsys):
    _cfg(tmp_path, monkeypatch)
    monkeypatch.setattr(gmail, "try_client", lambda settings: None)
    assert cli.main(["mcp", "--allow", "gmail"]) == 1
    err = capsys.readouterr().err
    assert "mailmind auth" in err


def test_serve_needs_no_api_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    started = []

    monkeypatch.setattr(mcp_server.anyio, "run", lambda fn: started.append(fn))
    mcp_server.serve(Settings(data_dir=tmp_path), ())
    assert len(started) == 1


def _alert(conn, n=10):
    body = "\n".join(
        f"Job {i}: https://www.linkedin.com/comm/jobs/view/{1000 + i}?trk=x " + "pad " * 270
        for i in range(n)
    )
    assert len(body) > 11000
    add_thread(conn, "li", subject="Job alert", sender="jobs@linkedin.com")
    conn.execute("UPDATE messages SET body_text = ? WHERE thread_id = 'li'", (body,))
    conn.commit()


def test_get_thread_max_body_chars_returns_all_alert_links(conn):
    _alert(conn)

    async def fn(client):
        full = await client.call_tool("get_thread", {"id": "li", "max_body_chars": 20000})
        dflt = await client.call_tool("get_thread", {"id": "li"})
        return full, dflt

    full, dflt = run(conn, (), fn)
    assert json.loads(full.content[0].text)["messages"][0]["body"].count("/jobs/view/") == 10
    assert len(json.loads(dflt.content[0].text)["messages"][0]["body"]) < 1300
    via_tool = assistant.run_tool(conn, "get_thread", {"id": "li", "max_body_chars": 20000})
    assert via_tool.count("/jobs/view/") == 10
    assert assistant.run_tool(conn, "get_thread", {"id": "li"}).count("/jobs/view/") < 10


def test_get_thread_max_body_chars_clamped_and_validated(conn):
    _alert(conn)
    assert len(assistant.get_thread(conn, "li", 10**9)["messages"][0]["body"]) > 11000
    for bad in (0, -5, "10", 1.5, True):
        assert "error" in assistant.execute_tool(
            conn, "get_thread", {"id": "li", "max_body_chars": bad}
        )
