"""A re-triage caused by a link change keeps done/snooze; new mail still reopens."""

import pytest

from conftest import NOW, FakeSender
from mailmind import links, state, triage
from mailmind.config import Settings
from mailmind.llm import LLMError
from test_remind_later import HOUR, LLM, arrive, clock, pass_  # noqa: F401


class FlakyLinks(LLM):
    broken = True

    def complete_json(self, **kw):
        if self.broken and kw["tool_name"] == links.TOOL_NAME:
            raise LLMError("down")
        return super().complete_json(**kw)


def rows(conn):
    return {r["id"]: r for r in conn.execute("SELECT * FROM threads")}


def two_threads(conn, llm):
    arrive(conn, "m1", "A", NOW - 2 * HOUR)
    arrive(conn, "m2", "B", NOW - HOUR)
    triage.triage_pending(conn, llm, Settings())


def snooze(conn, thread_id):
    until = NOW + 24 * HOUR
    state.mark_done(conn, thread_id, False)
    assert state.snooze(conn, thread_id, until.isoformat())["ok"]
    return int(until.timestamp())


@pytest.mark.parametrize("action", ["done", "snooze"])
def test_link_retry_keeps_state(conn, clock, action):  # noqa: F811
    clock[0], llm = NOW, FlakyLinks()
    two_threads(conn, llm)
    for tid in "AB":
        if action == "done":
            state.mark_done(conn, tid)
        else:
            until = snooze(conn, tid)
    llm.broken = False
    assert pass_(conn, clock, NOW, FakeSender(), llm) == 0
    assert links.canonical_of(conn, "A") == "B"
    b = rows(conn)["B"]
    if action == "done":
        assert b["done"] == 1
    else:
        assert b["snoozed_until"] == until


def test_link_retry_moves_snooze_to_the_new_canonical(conn, clock):  # noqa: F811
    clock[0], llm = NOW, FlakyLinks()
    two_threads(conn, llm)
    until = snooze(conn, "A")
    llm.broken = False
    assert pass_(conn, clock, NOW, FakeSender(), llm) == 0
    assert rows(conn)["B"]["snoozed_until"] == until


@pytest.mark.parametrize("action", ["done", "snooze"])
def test_unlink_keeps_state(conn, clock, action):  # noqa: F811
    clock[0] = NOW
    two_threads(conn, LLM())
    if action == "done":
        state.mark_done(conn, "B")
    else:
        until = snooze(conn, "B")
    assert links.unlink(conn, "B", "A")["ok"]
    assert pass_(conn, clock, NOW, FakeSender()) == 0
    for r in rows(conn).values():
        assert r["triaged_at"] is not None
        if action == "done":
            assert r["done"] == 1
        else:
            assert r["snoozed_until"] == until


@pytest.mark.parametrize("thread", ["A", "B"])
def test_new_mail_reopens_even_with_a_link_retriage_pending(conn, clock, thread):  # noqa: F811
    clock[0] = NOW
    two_threads(conn, LLM())
    state.mark_done(conn, "B")
    links.retriage(conn, ["B"])
    arrive(conn, "m3", thread, NOW)
    links.retriage(conn, ["B"])  # a later link change must not hide the new mail
    triage.triage_pending(conn, LLM(), Settings())
    assert rows(conn)[links.canonical_of(conn, "B")]["done"] == 0
