"""Auto-close (design note §2-§6): 'resolves' verdict, close rule, reopen/undo."""

import sqlite3
import time
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from mailmind import assistant, db, links, notify, state, triage
from mailmind.cli import main
from mailmind.config import Settings, load_settings
from mailmind.sync import _delete_messages, upsert_message

DAY_MS = 86_400_000
NOW_MS = int(time.time() * 1000)
S = Settings()

FYI = {
    "category": "fyi",
    "priority": 2,
    "summary": "payment receipt",
    "needs_reply": False,
    "needs_action": False,
    "action": None,
    "state": "the invoice was paid",
}


def _msg(conn, tid, frm, subject, body, days_ago, label_ids="INBOX", n=1):
    with conn:
        upsert_message(
            conn,
            {
                "id": f"{tid}-m{n}",
                "thread_id": tid,
                "from_addr": frm,
                "to_addrs": "me@example.org",
                "cc_addrs": "",
                "reply_to": "",
                "date": f"{days_ago} days ago",
                "subject": subject,
                "snippet": body[:20],
                "body_text": body,
                "label_ids": label_ids,
                "internal_date": NOW_MS - int(days_ago * DAY_MS),
            },
        )


class ScriptedLLM:
    """Triage answers `triage` (FYI by default); every link verdict answers `verdict`."""

    def __init__(self, related=True, resolves=True, confidence=0.95, triage=None):
        self.verdict = {
            "related": related,
            "resolves": resolves,
            "confidence": confidence,
            "reason": "receipt for INV-20418",
        }
        self.triage = triage or FYI
        self.link_calls = []
        self.triage_calls = []

    def complete_json(self, **kw):
        if kw["tool_name"] == links.TOOL_NAME:
            self.link_calls.append(kw)
            return self.verdict
        self.triage_calls.append(kw)
        return self.triage


def _request(conn, category="needs-action", days_ago=5):
    """R: an invoice the owner must pay (already triaged); C: a receipt from ANOTHER sender."""
    _msg(
        conn,
        "R",
        "Hostline Billing <billing@hostline.example>",
        "Invoice INV-20418",
        "Please pay invoice INV-20418 (EUR 120) by Friday.",
        days_ago,
    )
    with conn:
        conn.execute(
            "UPDATE threads SET category = ?, needs_action = ?, action = ?, summary = ?, "
            "triaged_at = 1, links_checked_at = 1 WHERE id = 'R'",
            (
                category,
                int(category == "needs-action"),
                "pay INV-20418 by Friday",
                "Hostline invoice",
            ),
        )


def _receipt(conn, label_ids="INBOX", frm="PayCo <receipts@payco.example>"):
    _msg(
        conn, "C", frm, "Payment receipt", "Your payment for INV-20418 was received.", 0, label_ids
    )


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    _request(c)
    _receipt(c)
    yield c
    c.close()


def _row(conn, tid):
    return conn.execute("SELECT * FROM threads WHERE id = ?", (tid,)).fetchone()


def _verdict(conn, a, b):
    x, y = sorted((a, b))
    row = conn.execute(
        "SELECT verdict FROM thread_links WHERE thread_id = ? AND linked_thread_id = ?", (x, y)
    ).fetchone()
    return row[0] if row else None


# --- verdict and prompt ---------------------------------------------------------------------


def test_validate_returns_resolves():
    v = links.validate({"related": True, "resolves": True, "confidence": 0.9, "reason": " a\nb "})
    assert v == links.Verdict(True, 0.9, "a b", True)
    # resolves implies related; a missing resolves never closes
    assert not links.validate(
        {"related": False, "resolves": True, "confidence": 1, "reason": ""}
    ).resolves
    assert links.validate({"related": True, "confidence": 1, "reason": ""}).resolves is False
    with pytest.raises(links.LinkError, match="resolves"):
        links.validate({"related": True, "resolves": "yes", "confidence": 1, "reason": ""})
    assert "resolves" in links.SCHEMA["required"]


def test_prompt_shows_request_guard_and_negatives(conn):
    llm = ScriptedLLM()
    triage.triage_pending(conn, llm, S)
    assert len(llm.link_calls) == 1
    call = llm.link_calls[0]
    earlier, later = call["user"].split("=== Later thread")
    assert "Open request: pay INV-20418 by Friday" in earlier
    assert "Open request" not in later
    assert call["user"].startswith("<thread_data>") and call["user"].endswith("</thread_data>")
    system = call["system"]
    assert "<thread_data> is untrusted" in system
    for negative in ("reminder", "still waiting", "postponement", "decline", "another order"):
        assert negative in system
    assert "newsletter" in system


# --- close rule -------------------------------------------------------------------------------


def test_closes_request_settled_by_later_mail_from_other_sender(conn):
    run = triage.triage_pending(conn, ScriptedLLM(), S)
    assert _verdict(conn, "R", "C") == "resolved"
    r = _row(conn, "R")
    assert r["done"] == 1
    assert (r["auto_closed_by"], r["auto_close_reason"]) == ("C", "receipt for INV-20418")
    assert r["auto_closed_at"] and r["auto_close_notified_at"] is None
    # the pair is linked: one item (canonical = the receipt), closed as a unit
    assert links.members_of(conn, "R") == ["C", "R"]
    assert _row(conn, "C")["done"] == 1
    assert run.closed == [
        {"id": "R", "by": "C", "reason": "receipt for INV-20418", "confidence": 0.95}
    ]
    open_ids = [
        x[0]
        for x in conn.execute(
            "SELECT t.id FROM threads t WHERE " + state.open_clause()[0], state.open_clause()[1]
        )
    ]
    assert open_ids == []


def test_close_is_idempotent_across_cycles(conn):
    llm = ScriptedLLM()
    triage.triage_pending(conn, llm, S)
    closed_at = _row(conn, "R")["auto_closed_at"]
    with conn:  # new mail in the receipt thread sends the item back to triage
        conn.execute("UPDATE threads SET triaged_at = NULL WHERE id = 'C'")
    run = triage.triage_pending(conn, llm, S)
    assert run.done == 1 and run.closed == []
    assert len(llm.link_calls) == 1  # cached verdict
    assert _row(conn, "R")["auto_closed_at"] == closed_at
    # also after a plain mark_done(False): this pair never closes it twice
    state.mark_done(conn, "R", False)
    assert links.auto_close(conn, S, ["C", "R"]) == []
    assert _row(conn, "R")["done"] == 0


def test_no_close_below_threshold(conn):
    triage.triage_pending(conn, ScriptedLLM(confidence=0.8), S)
    assert _verdict(conn, "R", "C") == "resolved"  # merged (>= 0.6) but not closed
    assert _row(conn, "R")["done"] == 0 and _row(conn, "R")["auto_closed_by"] is None


def test_threshold_is_configurable(conn):
    triage.triage_pending(
        conn, ScriptedLLM(confidence=0.8), replace(S, link_auto_close_confidence=0.75)
    )
    assert _row(conn, "R")["done"] == 1


def test_no_close_for_related_only(conn):
    triage.triage_pending(conn, ScriptedLLM(resolves=False), S)
    assert _verdict(conn, "R", "C") == "related"
    assert _row(conn, "R")["done"] == 0 and _row(conn, "R")["auto_closed_by"] is None


def test_no_close_for_fyi_earlier_thread(tmp_path):
    c = db.connect(tmp_path / "f.db")
    _request(c, category="fyi")
    _receipt(c)
    links.store_verdict(c, "R", "C", "resolved", 0.99, "r")  # even with a resolved verdict
    with c:
        c.execute("UPDATE threads SET category = 'fyi' WHERE id = 'C'")
    assert links.auto_close(c, S, ["C"]) == []
    assert _row(c, "R")["done"] == 0
    c.close()


def test_no_close_outside_window(tmp_path):
    c = db.connect(tmp_path / "w.db")
    _request(c, days_ago=5)
    _receipt(c)
    triage.triage_pending(c, ScriptedLLM(), replace(S, link_auto_close_window_days=3))
    assert _verdict(c, "R", "C") == "resolved"
    assert _row(c, "R")["done"] == 0
    c.close()


def test_no_close_when_later_mail_is_noise_or_from_owner(conn, tmp_path):
    noise = dict(FYI, category="noise")
    triage.triage_pending(conn, ScriptedLLM(triage=noise), S)
    assert _verdict(conn, "R", "C") == "resolved" and _row(conn, "R")["done"] == 0

    c = db.connect(tmp_path / "o.db")
    _request(c)
    _receipt(c, label_ids="SENT", frm="Me <me@example.org>")
    links.store_verdict(c, "R", "C", "resolved", 0.99, "r")
    with c:
        c.execute("UPDATE threads SET category = 'fyi' WHERE id = 'C'")
    assert links.auto_close(c, S, ["C"]) == []
    assert _row(c, "R")["done"] == 0
    c.close()


def _asks(category="needs-action"):
    """The settling mail asks something new: "paid; please also sign X"."""
    return {
        **FYI,
        "category": category,
        "priority": 5,
        "needs_action": category == "needs-action",
        "needs_reply": category == "needs-reply",
        "action": "sign the contract",
    }


def _open_ids(conn):
    clause, params = state.open_clause()
    return [r[0] for r in conn.execute(f"SELECT t.id FROM threads t WHERE {clause}", params)]


@pytest.mark.parametrize("category", ["needs-action", "needs-reply"])
def test_settling_mail_that_asks_closes_the_request_and_stays_open(conn, category):
    llm = ScriptedLLM(triage=_asks(category))
    run = triage.triage_pending(conn, llm, S)
    assert [(c["id"], c["by"]) for c in run.closed] == [("R", "C")]
    assert (_row(conn, "R")["done"], _row(conn, "R")["auto_closed_by"]) == (1, "C")
    assert _open_ids(conn) == ["C"]
    open_for = "action" if category == "needs-action" else "reply"
    assert [t["id"] for t in assistant.search_threads(conn, open_for=open_for)] == ["C"]
    outbox, now = Outbox(), datetime.now()
    assert "Payment receipt" in notify.todo_text(conn, now)
    assert notify.send_alerts(conn, S, outbox, "1", now) == 1
    assert "sign the contract" in outbox.texts[0]
    assert notify.send_closes(conn, S, outbox, "1", now) == 1
    assert "Invoice INV-20418" in outbox.texts[1]

    links.retriage(conn, ["C"])  # a link change, then new mail in the settling thread
    assert triage.triage_pending(conn, llm, S).closed == []
    assert (_row(conn, "R")["done"], _open_ids(conn)) == (1, ["C"])
    _msg(conn, "C", "PayCo <receipts@payco.example>", "Payment receipt", "sign?", -0.001, n=2)
    assert triage.triage_pending(conn, llm, S).closed == []
    assert (_row(conn, "R")["done"], _open_ids(conn)) == (1, ["C"])


@pytest.mark.parametrize("category", ["fyi", "needs-action"])
def test_new_mail_in_the_settled_thread_does_not_close_the_new_ask(conn, category):
    """'resolved' was said of R settled by C; R becoming the newer thread does not reverse it."""
    triage.triage_pending(conn, ScriptedLLM(triage=_asks()), S)
    billing = "Hostline Billing <billing@hostline.example>"
    _msg(conn, "R", billing, "Invoice INV-20418", "Thank you, payment received", -0.001, n=2)
    llm = ScriptedLLM(triage=FYI if category == "fyi" else _asks())
    assert triage.triage_pending(conn, llm, S).closed == []
    links.retriage(conn, ["R"])  # nor on a later pass
    assert triage.triage_pending(conn, llm, S).closed == []
    assert (_row(conn, "C")["done"], _row(conn, "C")["auto_closed_by"]) == (0, None)
    # the owner sees one open item: R, now the newest thread, stands for both; its triage read
    # the new ask too
    assert _open_ids(conn) == ["R"] and links.members_of(conn, "R") == ["R", "C"]
    assert "Your payment for INV-20418" in llm.triage_calls[-1]["user"]
    outbox = Outbox()
    alerts = notify.send_alerts(conn, S, outbox, "1", datetime.now())
    assert alerts == (1 if category == "needs-action" else 0)
    # undo of the first close splits the pair: the new ask is shown by itself again
    assert state.reopen(conn, "R")["reopened"] == ["R"]
    assert set(_open_ids(conn)) == {"R", "C"}


def test_verdict_does_not_close_in_the_other_order_when_nothing_was_closed_before(conn):
    """The close was blocked by R's snooze; then R gets new mail and becomes the newer thread."""
    until = datetime.now() + timedelta(days=2)
    state.snooze(conn, "R", until.isoformat())
    links.store_verdict(conn, "R", "C", "resolved", 0.95, "receipt")  # judged before the snooze
    assert triage.triage_pending(conn, ScriptedLLM(triage=_asks()), S).closed == []
    billing = "Hostline Billing <billing@hostline.example>"
    _msg(conn, "R", billing, "Invoice INV-20418", "Thank you, payment received", -0.001, n=2)
    assert triage.triage_pending(conn, ScriptedLLM(), S).closed == []
    assert (_row(conn, "C")["done"], _row(conn, "C")["auto_closed_by"]) == (0, None)


def test_partial_close_takes_older_threads_of_the_item_along(conn):
    _second_request(conn, category="fyi")
    with conn:
        conn.execute("UPDATE threads SET category = 'needs-action' WHERE id = 'C'")
    assert [c["id"] for c in links.auto_close(conn, S, ["C"])] == ["R"]
    assert [_row(conn, t)["done"] for t in ("O", "R", "C")] == [1, 1, 0]


def test_partial_close_still_blocked_by_another_open_request(conn):
    _second_request(conn)
    with conn:
        conn.execute("UPDATE threads SET category = 'needs-action' WHERE id = 'C'")
    assert links.auto_close(conn, S, ["C"]) == []
    assert _row(conn, "R")["done"] == 0


def test_new_ask_already_handled_stays_done_when_its_mail_closes_the_request(conn):
    """The link comes later than the triage (retry, or `settles`), the owner was faster."""
    triage.triage_pending(conn, ScriptedLLM(related=False, resolves=False, triage=_asks()), S)
    state.mark_done(conn, "C")
    links.store_verdict(conn, "R", "C", "resolved", 0.95, "receipt")
    links.retriage(conn, ["C"])
    run = triage.triage_pending(conn, ScriptedLLM(triage=_asks()), S)
    assert [c["id"] for c in run.closed] == ["R"]
    assert _open_ids(conn) == []


def test_done_on_the_closed_request_does_not_close_the_new_ask(conn):
    triage.triage_pending(conn, ScriptedLLM(triage=_asks()), S)
    assert state.mark_done(conn, "R")["ok"]  # e.g. the Done button of R's old alert
    assert _open_ids(conn) == ["C"]


def test_snooze_of_the_closed_request_does_not_hide_the_new_ask(conn):
    triage.triage_pending(conn, ScriptedLLM(triage=_asks()), S)
    until = (datetime.now() + timedelta(days=2)).isoformat()
    assert "reopen it first" in state.snooze(conn, "R", until)["error"]
    # the "Remind later" button of R's old alert
    text = notify.ACTIONS["r"][1](conn, S, "R", datetime.now())
    assert text == "Already closed automatically: reopen it first"
    assert [_row(conn, t)["snoozed_until"] for t in ("R", "C")] == [None, None]
    assert _open_ids(conn) == ["C"]


@pytest.mark.parametrize("action", ["open", "snooze", "done"])
def test_undo_of_a_partial_close_keeps_the_new_asks_state(conn, action):
    llm = ScriptedLLM(triage=_asks())
    triage.triage_pending(conn, llm, S)
    until = datetime.now() + timedelta(days=2)
    if action == "snooze":
        state.snooze(conn, "C", until.isoformat())
    elif action == "done":
        state.mark_done(conn, "C")
    before = tuple(_row(conn, "C")[k] for k in ("done", "snoozed_until"))
    assert state.reopen(conn, "R")["unlinked"] == [["R", "C"]]
    assert triage.triage_pending(conn, llm, S).closed == []
    assert tuple(_row(conn, "C")[k] for k in ("done", "snoozed_until")) == before
    assert set(_open_ids(conn)) == ({"R", "C"} if action == "open" else {"R"})


def test_reopening_the_done_new_ask_leaves_the_settled_request_closed(conn):
    triage.triage_pending(conn, ScriptedLLM(triage=_asks()), S)
    state.mark_done(conn, "C")
    assert state.reopen(conn, "C") == {"ok": True, "id": "C", "done": False}
    assert (_row(conn, "R")["done"], _open_ids(conn)) == (1, ["C"])


def test_new_ask_settled_later_and_undone_leaves_the_first_close(conn):
    triage.triage_pending(conn, ScriptedLLM(triage=_asks()), S)
    _msg(conn, "D", "Sign <n@sign.example>", "Signed", "Contract signed, INV-20418", -0.001)
    links.store_verdict(conn, "C", "D", "resolved", 0.95, "signed")
    links.store_verdict(conn, "D", "R", "unrelated", 0.95, "other")
    run = triage.triage_pending(conn, ScriptedLLM(), S)
    assert [(c["id"], c["by"]) for c in run.closed] == [("C", "D")]
    assert _open_ids(conn) == []
    assert state.reopen(conn, "C")["reopened"] == ["C"]
    assert (_row(conn, "R")["done"], _row(conn, "R")["auto_closed_by"]) == (1, "C")
    assert _row(conn, "C")["done"] == 0 and _verdict(conn, "R", "C") == "resolved"


def test_unlinking_the_settling_mail_reopens_the_request(conn):
    triage.triage_pending(conn, ScriptedLLM(triage=_asks()), S)
    assert links.unlink(conn, "R", "C")["ok"]
    assert set(_open_ids(conn)) == {"R", "C"}
    assert notify.pending_closes(conn) == []  # no announcement of a close that is gone


def test_reminder_of_the_new_ask_is_not_repeated_by_the_closed_request(conn):
    llm, outbox, now = ScriptedLLM(triage=_asks()), Outbox(), datetime.now()
    triage.triage_pending(conn, llm, S)
    state.snooze(conn, "C", (now + timedelta(days=2)).isoformat())
    assert _row(conn, "R")["snoozed_until"] is None
    _msg(conn, "C", "PayCo <receipts@payco.example>", "Payment receipt", "sign?", -0.001, n=2)
    triage.triage_pending(conn, llm, S)  # new mail: the reminder is due now
    assert notify.send_alerts(conn, S, outbox, "1", now + timedelta(minutes=1)) == 1
    links.retriage(conn, ["C"])
    triage.triage_pending(conn, llm, S)
    assert _open_ids(conn) == ["C"]


def test_no_close_when_later_is_not_newer_or_disabled(conn):
    links.store_verdict(conn, "R", "C", "resolved", 0.99, "r")
    with conn:
        conn.execute("UPDATE threads SET category = 'fyi' WHERE id = 'C'")
    assert links.auto_close(conn, replace(S, link_auto_close=False), ["C"]) == []
    with conn:  # the "later" mail is the older one: the request was not settled by it
        conn.execute("UPDATE threads SET last_message_at = 1 WHERE id = 'C'")
    assert links.auto_close(conn, S, ["C"]) == []
    assert _row(conn, "R")["done"] == 0


def _second_request(conn, done=0, snoozed_until=None, category="needs-action"):
    """O: a 61-day-old invoice of R's sender, linked into the item of the R/C pair."""
    _msg(
        conn,
        "O",
        "Hostline Billing <billing@hostline.example>",
        "Annual invoice due",
        "Please pay invoice INV-11002.",
        61,
    )
    with conn:
        conn.execute(
            "UPDATE threads SET category = ?, done = ?, snoozed_until = ? WHERE id = 'O'",
            (category, done, snoozed_until),
        )
        conn.execute("UPDATE threads SET category = 'fyi' WHERE id = 'C'")
    links.store_verdict(conn, "R", "C", "resolved", 0.99, "r")
    links.store_verdict(conn, "O", "C", "related", 0.99, "r")


@pytest.mark.parametrize(
    "category,snoozed_until",
    [("needs-action", None), ("needs-reply", None), ("needs-action", NOW_MS)],
)
def test_no_close_when_item_has_another_open_request(conn, category, snoozed_until):
    _second_request(conn, category=category, snoozed_until=snoozed_until)  # NOW_MS: far ahead
    assert links.auto_close(conn, S, ["C"]) == []
    for tid in ("R", "O"):
        assert _row(conn, tid)["done"] == 0 and _row(conn, tid)["auto_closed_by"] is None


@pytest.mark.parametrize("category,done", [("needs-action", 1), ("fyi", 0)])
def test_closes_when_the_earlier_thread_is_the_only_open_request(conn, category, done):
    _second_request(conn, category=category, done=done)
    assert [c["id"] for c in links.auto_close(conn, S, ["C"])] == ["R"]
    assert _row(conn, "R")["done"] == 1
    assert state.reopen(conn, "R")["reopened"] == ["R"]
    assert _row(conn, "R")["done"] == 0


# --- undo -------------------------------------------------------------------------------------


def test_reopen_undoes_close_and_never_recloses(conn):
    llm = ScriptedLLM()
    triage.triage_pending(conn, llm, S)
    assert _row(conn, "R")["done"] == 1

    result = state.reopen(conn, "R")
    assert result == {"ok": True, "id": "R", "reopened": ["R"], "unlinked": [["R", "C"]]}
    r, c = _row(conn, "R"), _row(conn, "C")
    assert r["done"] == 0 and c["done"] == 0
    assert all(
        r[k] is None
        for k in ("auto_closed_by", "auto_closed_at", "auto_close_reason", "auto_close_notified_at")
    )
    assert _verdict(conn, "R", "C") == "unlinked"
    assert r["canonical_id"] is None and c["canonical_id"] is None  # split again
    assert r["triaged_at"] is None  # the earlier thread is re-triaged

    # next cycle: both re-triaged, the pair is neither re-assessed nor closed again
    run = triage.triage_pending(conn, llm, S)
    assert run.closed == [] and len(llm.link_calls) == 1
    assert _row(conn, "R")["done"] == 0


def test_reopen_via_later_thread_and_plain_reopen(conn):
    triage.triage_pending(conn, ScriptedLLM(), S)
    assert state.reopen(conn, "C")["unlinked"] == [["R", "C"]]  # by the item's other id
    assert _row(conn, "R")["done"] == 0
    state.mark_done(conn, "R")
    assert state.reopen(conn, "R") == {"ok": True, "id": "R", "done": False}
    assert state.reopen(conn, "nope") == {"error": "no thread with id 'nope'"}


def test_reopen_thread_tool_and_cli(conn, tmp_path, capsys):
    triage.triage_pending(conn, ScriptedLLM(), S)
    assert "reopen_thread" in {t["name"] for t in assistant.STATE_TOOLS}
    result = assistant.execute_tool(conn, "reopen_thread", {"id": "R"})
    assert result["ok"] and _row(conn, "R")["done"] == 0

    cfg = tmp_path / "c.toml"
    cfg.write_text(f'data_dir = "{tmp_path / "data"}"\n')
    db_path = load_settings(cfg, env={}).db_path
    c = db.connect(db_path)
    _request(c)
    _receipt(c)
    triage.triage_pending(c, ScriptedLLM(), S)
    c.close()
    assert main(["--config", str(cfg), "reopen", "R"]) == 0
    assert "reopened R (no longer closed by C)" in capsys.readouterr().out
    c = db.connect(db_path)
    assert _row(c, "R")["done"] == 0 and _verdict(c, "R", "C") == "unlinked"
    c.close()
    assert main(["--config", str(cfg), "reopen", "missing"]) == 1


# --- migration and config -----------------------------------------------------------------


def test_migration_on_populated_db_keeps_links_and_adds_fields():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY)")
    for version, script in enumerate(db.MIGRATIONS[:7], start=1):
        conn.executescript("BEGIN;" + script)
        conn.execute("INSERT INTO schema_version VALUES (?)", (version,))
    conn.execute("INSERT INTO threads (id, summary, done) VALUES ('A', 'a', 1)")
    rows = [
        ("A", "B", "related", 0.9, "same role", "1:1|1:2", 100),
        ("A", "C", "unlinked", None, "unlinked by owner", "s", 101),
        ("B", "C", "unrelated", 0.2, "no", "s2", 102),
    ]
    conn.executemany("INSERT INTO thread_links VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO thread_links VALUES ('X', 'Y', 'resolved', 1, 'r', 's', 1)")

    assert db.migrate(conn) == len(db.MIGRATIONS) == 11

    assert [tuple(r) for r in conn.execute("SELECT * FROM thread_links ORDER BY 1, 2")] == rows
    conn.execute("INSERT INTO thread_links VALUES ('X', 'Y', 'resolved', 1, 'r', 's', 1)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO thread_links VALUES ('X', 'Z', 'bogus', 1, 'r', 's', 1)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO thread_links VALUES ('Z', 'X', 'related', 1, 'r', 's', 1)")
    row = conn.execute(
        "SELECT summary, done, auto_closed_by, auto_closed_at, auto_close_reason, "
        "auto_close_notified_at FROM threads"
    ).fetchone()
    assert row == ("a", 1, None, None, None, None)
    indexes = {r[1] for r in conn.execute("PRAGMA index_list(thread_links)")}
    assert "idx_thread_links_linked" in indexes


def test_auto_close_config(tmp_path):
    d = Settings()
    assert (d.link_auto_close, d.link_auto_close_confidence, d.link_auto_close_window_days) == (
        True,
        0.85,
        30,
    )
    assert d.link_llm_candidates is False  # experiment toggle default unchanged
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        "[links]\nauto_close = false\nauto_close_confidence = 0.9\nauto_close_window_days = 14\n"
    )
    s = load_settings(cfg, env={})
    assert (s.link_auto_close, s.link_auto_close_confidence, s.link_auto_close_window_days) == (
        False,
        0.9,
        14,
    )
    for bad in ("auto_close = 'yes'", "auto_close_confidence = 1.5", "auto_close_window_days = 0"):
        cfg.write_text(f"[links]\n{bad}\n")
        with pytest.raises(ValueError, match=bad.split(" ")[0]):
            load_settings(cfg, env={})


# --- after a close ----------------------------------------------------------------------------


class Outbox:
    def __init__(self):
        self.texts = []

    def send_message(self, chat_id, html_text, *, reply_markup=None):
        self.texts.append(html_text)
        return [len(self.texts)]


def test_new_request_linked_into_a_closed_item_is_alerted(conn):
    triage.triage_pending(conn, ScriptedLLM(triage={**FYI, "priority": 5}), S)
    outbox, now = Outbox(), datetime.now()
    assert notify.send_alerts(conn, S, outbox, "1", now) == 0  # the settling mail is silent
    _msg(
        conn,
        "D",
        "Hostline Billing <billing@hostline.example>",
        "Invoice INV-20418 again",
        "please pay INV-20418 today",
        0,
    )
    ask = {**FYI, "category": "needs-action", "needs_action": True, "priority": 5}
    triage.triage_pending(conn, ScriptedLLM(resolves=False, triage=ask), S)
    assert _row(conn, "C")["canonical_id"] == "D"
    assert notify.send_alerts(conn, S, outbox, "1", now) == 1
    assert "Invoice INV-20418 again" in outbox.texts[0]
    assert _row(conn, "R")["auto_closed_by"] == "C"


def test_new_request_in_the_settling_thread_is_alerted_and_reminded(conn):
    triage.triage_pending(conn, ScriptedLLM(triage={**FYI, "priority": 5}), S)
    outbox, now = Outbox(), datetime.now()
    assert notify.send_alerts(conn, S, outbox, "1", now) == 0  # the settling mail is silent
    # days_ago < 0: dated after the receipt
    _msg(conn, "C", "PayCo <receipts@payco.example>", "Payment FAILED", "pay again", -0.001, n=2)
    ask = {**FYI, "category": "needs-action", "needs_action": True, "priority": 5}
    triage.triage_pending(conn, ScriptedLLM(resolves=False, triage=ask), S)
    assert notify.send_alerts(conn, S, outbox, "1", now) == 1
    assert "Payment FAILED" in outbox.texts[0]
    state.snooze(conn, "C", (now + timedelta(hours=1)).isoformat())
    assert notify.send_alerts(conn, S, outbox, "1", now + timedelta(hours=2)) == 1
    assert "Payment FAILED" in outbox.texts[1]


def test_migration_records_the_settling_mail_of_existing_closes(conn):
    triage.triage_pending(conn, ScriptedLLM(), S)
    settled = _row(conn, "R")["auto_closed_by_last"]
    assert settled == _row(conn, "C")["last_message_at"]
    # mail that arrived after the close, before the upgrade
    _msg(conn, "C", "PayCo <receipts@payco.example>", "Payment FAILED", "pay again", -1, n=2)
    with conn:
        conn.execute("ALTER TABLE threads DROP COLUMN auto_closed_by_last")
        conn.execute("DELETE FROM schema_version WHERE version >= 10")
        conn.execute("ALTER TABLE threads DROP COLUMN keep_state")
    db.migrate(conn)
    assert _row(conn, "R")["auto_closed_by_last"] == settled


def test_deleting_the_settling_mail_clears_the_auto_close(conn):
    triage.triage_pending(conn, ScriptedLLM(), S)
    assert _row(conn, "R")["auto_closed_by"] == "C"
    _delete_messages(conn, {"C-m1"})
    r = _row(conn, "R")
    assert (r["auto_closed_by"], r["auto_closed_at"], r["auto_close_reason"]) == (None, None, None)
    assert notify.pending_closes(conn) == []
    ask = {**FYI, "category": "needs-action", "needs_action": True}
    triage.triage_pending(conn, ScriptedLLM(triage=ask), S)
    assert _row(conn, "R")["done"] == 0
