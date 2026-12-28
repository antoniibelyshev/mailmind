"""A "Remind later" reminder survives new mail during the snooze (sync, triage, send_alerts)."""

from datetime import timedelta

import pytest

from conftest import NOW, FakeSender
from mailmind import db, links, notify, triage
from mailmind.config import Settings
from mailmind.sync import upsert_message


class LLM:
    """Triage answers with `priority`; every link verdict is `related`."""

    priority = 5

    def complete_json(self, **kw):
        if kw["tool_name"] == links.TOOL_NAME:
            return {"related": True, "confidence": 0.9, "reason": "same matter"}
        return {
            "category": "fyi",
            "priority": self.priority,
            "summary": "s",
            "needs_reply": False,
            "needs_action": False,
            "action": None,
            "state": "st",
        }


@pytest.fixture
def clock(monkeypatch):
    now = [NOW]
    monkeypatch.setattr(triage.time, "time", lambda: now[0].timestamp())
    return now


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


def arrive(conn, mid, tid, at, labels="INBOX"):
    with conn:
        upsert_message(
            conn,
            {
                "id": mid,
                "thread_id": tid,
                "from_addr": "Ann <ann@acme.example>",
                "to_addrs": "me@example.org",
                "cc_addrs": "",
                "reply_to": "",
                "date": at.isoformat(),
                "subject": "Invoice",
                "snippet": "x",
                "body_text": "x",
                "label_ids": labels,
                "internal_date": int(at.timestamp() * 1000),
            },
        )
        # what sync does for a changed thread
        conn.execute("UPDATE threads SET triaged_at = NULL WHERE id = ?", (tid,))


def pass_(conn, clock, at, sender, llm=None, settings=None):
    """One cycle of the running assistant (after sync) at time `at`."""
    clock[0] = at
    settings = settings or Settings()
    triage.triage_pending(conn, llm or LLM(), settings)
    return notify.send_alerts(conn, settings, sender, "9", at)


def alert_and_snooze(conn, clock, sender):
    arrive(conn, "m1", "T", NOW - timedelta(minutes=5))
    assert pass_(conn, clock, NOW, sender) == 1
    assert notify.ACTIONS["r"][1](conn, Settings(), "T", NOW) == "⏰ Reminded in 4h"


HOUR = timedelta(hours=1)


@pytest.mark.parametrize("thread", ["T", "U"])  # same thread, or a new linked one
@pytest.mark.parametrize("priority", [5, 2])
def test_follow_up_during_snooze_is_alerted_once(conn, clock, thread, priority):
    sender, llm = FakeSender(), LLM()
    alert_and_snooze(conn, clock, sender)
    llm.priority = priority
    arrive(conn, "m2", thread, NOW + HOUR)
    assert pass_(conn, clock, NOW + HOUR, sender, llm) == 1
    assert links.canonical_of(conn, "T") == thread
    assert pass_(conn, clock, NOW + 5 * HOUR, sender, llm) == 0
    # a later re-triage must not bring the delivered reminder back
    arrive(conn, "m3", thread, NOW + 6 * HOUR)
    llm.priority = 2
    assert pass_(conn, clock, NOW + 6 * HOUR, sender, llm) == 0


def test_split_after_the_reminder_does_not_repeat_it(conn, clock):
    sender, llm = FakeSender(), LLM()
    alert_and_snooze(conn, clock, sender)
    arrive(conn, "m2", "U", NOW + HOUR)
    assert pass_(conn, clock, NOW + HOUR, sender, llm) == 1
    assert links.canonical_of(conn, "T") == "U"
    assert links.unlink(conn, "U", "T")["ok"]
    llm.priority = 2
    assert pass_(conn, clock, NOW + 2 * HOUR, sender, llm) == 0
    assert pass_(conn, clock, NOW + 5 * HOUR, sender, llm) == 0


def test_own_reply_leaves_the_reminder_at_its_time(conn, clock):
    sender = FakeSender()
    alert_and_snooze(conn, clock, sender)
    arrive(conn, "m2", "T", NOW + HOUR, labels="SENT")
    assert pass_(conn, clock, NOW + HOUR, sender) == 0
    assert pass_(conn, clock, NOW + 4 * HOUR, sender) == 1
    assert pass_(conn, clock, NOW + 5 * HOUR, sender) == 0


def test_follow_up_in_quiet_hours_is_held_for_the_digest(conn, clock):
    sender, settings = FakeSender(), Settings(quiet_hours="12:30-15:00")
    alert_and_snooze(conn, clock, sender)
    at = NOW.replace(hour=13, minute=0)
    arrive(conn, "m2", "T", at)
    assert pass_(conn, clock, at, sender, settings=settings) == 0
    assert "Held during quiet hours" in notify.build_digest(conn, settings, at)[0]
