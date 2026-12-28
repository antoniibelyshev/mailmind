import time

import pytest

from conftest import add_thread
from mailmind import assistant, state, triage
from mailmind.config import Settings
from mailmind.llm import ChatTurn


def _counts(run):
    return (run.done, run.failed)


def test_done_and_reopen_hide_from_open_items(conn):
    add_thread(conn, "t1")
    assert [r["id"] for r in assistant.search_threads(conn, open_for="reply")] == ["t1"]
    assert state.mark_done(conn, "t1")["ok"]
    assert assistant.search_threads(conn, open_for="reply") == []
    state.mark_done(conn, "t1", done=False)
    assert len(assistant.search_threads(conn, open_for="reply")) == 1
    assert "error" in state.mark_done(conn, "missing")


def test_snooze(conn):
    add_thread(conn, "t1")
    assert "error" in state.snooze(conn, "t1", "2001-01-01")  # past
    with pytest.raises(ValueError):
        state.snooze(conn, "t1", "friday")
    until = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3 * 86400))
    assert state.snooze(conn, "t1", until)["ok"]
    assert assistant.search_threads(conn, open_for="reply") == []
    conn.execute("UPDATE threads SET snoozed_until = ?", (int(time.time()) - 1,))
    assert len(assistant.search_threads(conn, open_for="reply")) == 1  # snooze expired


def test_sender_rules_normalize_and_clear(conn):
    r = state.set_sender_rule(conn, "Bob <Bob@Acme.COM>", "vip")
    assert r["pattern"] == "bob@acme.com"
    assert state.set_sender_rule(conn, "Acme.com", "vip")["pattern"] == "@acme.com"
    assert state.sender_patterns(conn, "vip") == ("bob@acme.com", "@acme.com")
    state.set_sender_rule(conn, "bob@acme.com", "noise")  # switches the rule
    assert state.sender_patterns(conn, "vip") == ("@acme.com",)
    state.set_sender_rule(conn, "@acme.com", "clear")
    assert state.sender_patterns(conn, "vip") == ()
    with pytest.raises(ValueError):
        state.set_sender_rule(conn, "not a sender", "vip")
    with pytest.raises(ValueError):
        state.set_sender_rule(conn, "a@b.com", "friend")


def test_noise_rule_demotes_existing_threads(conn):
    add_thread(conn, "t1", priority=5, sender="news@shop.io", action="x")
    add_thread(conn, "t2", priority=5, sender="bob@acme.com")
    assert state.set_sender_rule(conn, "shop.io", "noise")["existing_threads_updated"] == 1
    t1 = conn.execute("SELECT * FROM threads WHERE id='t1'").fetchone()
    assert (t1["category"], t1["priority"], t1["needs_reply"]) == ("noise", 1, 0)
    assert conn.execute("SELECT priority FROM threads WHERE id='t2'").fetchone()[0] == 5


class TriageLLM:
    def complete_json(self, **kw):
        return {
            "category": "needs-reply",
            "priority": 3,
            "summary": "s",
            "needs_reply": True,
            "needs_action": False,
            "state": "st",
        }


def test_triage_reads_sender_rules(conn):
    add_thread(conn, "vip", sender="boss@corp.com", triaged_at=None)
    add_thread(conn, "noise", sender="spam@bad.io", triaged_at=None)
    add_thread(conn, "plain", sender="x@y.com", triaged_at=None, done=1)
    state.set_sender_rule(conn, "boss@corp.com", "vip")
    state.set_sender_rule(conn, "bad.io", "noise")
    assert _counts(triage.triage_pending(conn, TriageLLM(), Settings())) == (3, 0)
    rows = {r["id"]: r for r in conn.execute("SELECT * FROM threads")}
    assert rows["vip"]["priority"] == 4  # VIP bump from the local rule
    assert (rows["noise"]["category"], rows["noise"]["priority"]) == ("noise", 1)
    assert rows["noise"]["needs_reply"] == 0
    assert rows["plain"]["priority"] == 3
    assert rows["plain"]["done"] == 0  # new content reopens a done thread


def test_assistant_tools_change_local_state_and_report_errors(conn):
    add_thread(conn, "t1")
    out = assistant.run_tool(conn, "mark_done", {"id": "t1"})
    assert '"ok": true' in out
    assert "error" in assistant.run_tool(conn, "snooze", {"id": "t1", "until": "someday"})
    assert '"rule": "vip"' in assistant.run_tool(
        conn, "set_sender_rule", {"sender": "a@b.com", "rule": "vip"}
    )
    assert "error" in assistant.run_tool(conn, "sync_now", {})  # no action callback registered


def test_ask_exposes_state_tools_and_actions_only_when_given(conn):
    class L:
        calls = []

        def chat(self, **kw):
            L.calls.append([t["name"] for t in kw["tools"]])
            return ChatTurn(text="ok")

    assistant.ask(conn, L(), Settings(), "hi")
    assistant.ask(conn, L(), Settings(), "hi", actions={"sync_now": lambda: "x"})
    assert "mark_done" in L.calls[0] and "sync_now" not in L.calls[0]
    assert "sync_now" in L.calls[1] and "send_digest" not in L.calls[1]
