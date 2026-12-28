import json
import sqlite3
import time

import pytest

from mailmind import assistant, db, links, notify, state, triage
from mailmind.cli import main
from mailmind.config import Settings, load_settings
from mailmind.llm import LLMError
from mailmind.sync import upsert_message

DAY_MS = 86_400_000
NOW_MS = int(time.time() * 1000)

GOOD = {
    "category": "needs-reply",
    "priority": 3,
    "summary": "summary",
    "needs_reply": True,
    "needs_action": False,
    "action": None,
    "state": "new state",
}


def _msg(conn, mid, tid, frm, subject, body, days_ago, reply_to="", label_ids="INBOX"):
    with conn:
        upsert_message(
            conn,
            {
                "id": mid,
                "thread_id": tid,
                "from_addr": frm,
                "to_addrs": "me@example.org",
                "cc_addrs": "",
                "reply_to": reply_to,
                "date": f"{days_ago} days ago",
                "subject": subject,
                "snippet": body[:20],
                "body_text": body,
                "label_ids": label_ids,
                "internal_date": NOW_MS - int(days_ago * DAY_MS),
            },
        )


class FakeLLM:
    """Triage returns GOOD; a link check says related iff both threads mention the same role."""

    def __init__(self, fail_links=False):
        self.fail_links = fail_links
        self.link_calls = []
        self.triage_calls = []

    def complete_json(self, **kw):
        if kw["tool_name"] != links.TOOL_NAME:
            self.triage_calls.append(kw)
            return GOOD
        self.link_calls.append(kw)
        if self.fail_links:
            raise LLMError("Claude usage limit reached")
        earlier, later = kw["user"].split("=== Later thread")
        related = "Backend Engineer" in earlier and "Backend Engineer" in later
        return {"related": related, "confidence": 0.9, "reason": "same role" if related else "no"}


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


@pytest.fixture
def acme(conn):
    """A: application receipt; B: interview follow-up in a NEW thread; C: unrelated newsletter."""
    _msg(
        conn,
        "a1",
        "A",
        "Acme Recruiting <jobs@acme.com>",
        "Your application to Acme",
        "We received your application for Backend Engineer.",
        10,
    )
    _msg(
        conn,
        "b1",
        "B",
        "Jane Doe <jane@careers.acme.com>",
        "Interview invitation",
        "Following up on your Backend Engineer application: can we talk on Friday?",
        1,
    )
    _msg(conn, "c1", "C", "Acme <news@acme.com>", "Acme Monthly", "Our product news.", 5)
    return conn


def _row(conn, tid):
    return conn.execute("SELECT * FROM threads WHERE id = ?", (tid,)).fetchone()


# --- labels -------------------------------------------------------------------------------


def test_labels_for_company_domain_with_subdomain_normalised():
    labels = links.derive_labels("Acme Recruiting <Jobs@Mail.EU.Acme.com>")
    assert labels == {
        ("addr", "jobs@mail.eu.acme.com"),
        ("domain", "acme.com"),
        ("name", "acme"),
    }
    assert ("domain", "acme.co.uk") in links.derive_labels("x@jobs.acme.co.uk")


def test_labels_are_deterministic():
    a = links.derive_labels("Acme Talent <t@acme.com>", "Bob <bob@acme.com>")
    assert a == links.derive_labels("Acme Talent <t@acme.com>", "Bob <bob@acme.com>")


def test_ats_sender_gets_no_domain_label_but_name_and_reply_to():
    labels = links.derive_labels(
        "Acme Corp Hiring via Greenhouse <no-reply@us.greenhouse-mail.io>",
        reply_to="Recruiter <recruiter@acme.com>",
    )
    assert labels == {
        ("name", "acme"),
        ("addr", "recruiter@acme.com"),
        ("domain", "acme.com"),
    }
    assert not any(v.endswith("greenhouse-mail.io") for _, v in labels)


def test_shared_domains_cover_free_mail_wildcards_and_bulk_senders():
    assert links.derive_labels("Bob Smith <bob.smith@gmail.com>") == {
        ("addr", "bob.smith@gmail.com"),
        ("name", "bob smith"),
    }
    assert links.derive_labels('"Acme @ Workday" <acme@myworkday.com>') == {
        ("addr", "acme@myworkday.com"),
        ("name", "acme"),
    }
    assert links.derive_labels("Lever <no-reply@hire.lever.co>") == {("name", "lever")}
    assert links.derive_labels("bounce@em123.sendgrid.net") == set()
    assert links.is_shared_domain("wd5.myworkdayjobs.com")
    assert not links.is_shared_domain("acme.com")


def test_configured_shared_domain_drops_the_domain_label():
    shared = (*links.DEFAULT_SHARED_DOMAINS, "mycorp-mail.com")
    assert links.derive_labels("Team <hr@mycorp-mail.com>", shared=shared) == {
        ("addr", "hr@mycorp-mail.com")
    }


def test_owner_sent_mail_has_no_labels():
    assert links.derive_labels("Me <me@acme.com>", label_ids="INBOX,SENT") == set()


def test_normalize_name():
    assert links.normalize_name("Acme Recruiting") == "acme"
    assert links.normalize_name("The Acme Careers Team") == "acme"
    assert links.normalize_name("noreply") == ""


def test_upsert_stores_labels(acme):
    rows = acme.execute("SELECT kind, value FROM message_labels WHERE message_id = 'b1'")
    assert {tuple(r) for r in rows} == {
        ("addr", "jane@careers.acme.com"),
        ("domain", "acme.com"),
        ("name", "jane doe"),
    }


# --- candidates ---------------------------------------------------------------------------


def test_candidates_window_cap_and_rank(conn):
    _msg(conn, "x", "X", "Bob <bob@acme.com>", "new", "hi", 0)
    _msg(conn, "old", "OLD", "Ann <ann@acme.com>", "old", "hi", 100)  # outside 90 days
    for i in range(6):
        _msg(conn, f"m{i}", f"T{i}", f"P{i} <p{i}@acme.com>", "s", "hi", i + 1)
    _msg(conn, "strong", "STRONG", "Bob <bob@acme.com>", "s", "hi", 50)  # same address
    _msg(conn, "other", "OTHER", "Zed <zed@other.com>", "s", "hi", 1)  # no shared label
    got = links.find_candidates(conn, "X", window_days=90, limit=5)
    ids = [c.thread_id for c in got]
    assert len(ids) == 5
    assert ids[0] == "STRONG"  # address + domain + name beat domain only
    assert "OLD" not in ids and "OTHER" not in ids and "X" not in ids
    assert ids[1:] == ["T0", "T1", "T2", "T3"]  # then most recent first
    assert links.find_candidates(conn, "X", window_days=200, limit=20)[-1].thread_id == "OLD"
    assert links.find_candidates(conn, "X", limit=0) == []


def test_noise_threads_are_not_candidates(acme):
    acme.execute("UPDATE threads SET category = 'noise' WHERE id = 'C'")
    assert [c.thread_id for c in links.find_candidates(acme, "B")] == ["A"]


# --- linking through triage -----------------------------------------------------------------


def test_follow_up_links_and_unrelated_same_company_stays_separate(acme):
    llm = FakeLLM()
    run = triage.triage_pending(acme, llm, Settings())
    assert (run.done, run.failed) == (2, 0)  # item {A, B} and C
    assert len(llm.link_calls) == 3  # B-A, B-C, C-A: each pair in its own call
    for call in llm.link_calls:
        assert call["user"].count("=== ") == 2  # exactly two threads per prompt
        assert "untrusted" in call["system"]
        assert call["user"].startswith("<thread_data>")
    assert _row(acme, "A")["canonical_id"] == "B"
    assert _row(acme, "B")["canonical_id"] is None and _row(acme, "C")["canonical_id"] is None
    verdicts = {
        (r["thread_id"], r["linked_thread_id"]): r["verdict"]
        for r in acme.execute("SELECT * FROM thread_links")
    }
    assert verdicts == {("A", "B"): "related", ("B", "C"): "unrelated", ("A", "C"): "unrelated"}
    # the item's triage saw both threads' messages
    item_prompt = next(c["user"] for c in llm.triage_calls if "Interview invitation" in c["user"])
    assert "We received your application" in item_prompt
    assert "Linked earlier threads" in item_prompt and "Your application to Acme" in item_prompt
    assert _row(acme, "A")["triaged_at"] and _row(acme, "B")["summary"] == "summary"


def test_merged_item_shows_once_everywhere_and_done_applies_to_group(acme):
    triage.triage_pending(acme, FakeLLM(), Settings())
    alerts = notify.select_alerts(acme, Settings(notify_min_priority=1))
    assert sorted(r["id"] for r, _ in alerts) == ["B", "C"]
    items = {i["id"]: i for i in assistant.search_threads(acme, open_for="reply")}
    assert set(items) == {"B", "C"} and items["B"]["linked_threads"] == ["A"]
    assert [t["id"] for t in assistant.search_threads(acme, "received")] == ["B"]
    item = assistant.get_thread(acme, "A")
    assert item["id"] == "B" and len(item["messages"]) == 2
    assert state.mark_done(acme, "A")["linked_threads"] == ["B", "A"]
    assert {_row(acme, t)["done"] for t in "AB"} == {1} and _row(acme, "C")["done"] == 0
    assert [i["id"] for i in assistant.search_threads(acme, open_for="reply")] == ["C"]
    state.mark_done(acme, "B", done=False)
    assert state.snooze(acme, "B", "2999-01-01")["ok"]
    assert _row(acme, "A")["snoozed_until"] == _row(acme, "B")["snoozed_until"]


def test_follow_up_in_new_thread_retriages_group_with_previous_state(acme):
    # A and C were triaged before; B arrives later as a new thread.
    llm = FakeLLM()
    acme.execute("DELETE FROM messages WHERE thread_id = 'B'")
    acme.execute("DELETE FROM message_labels WHERE thread_id = 'B'")
    acme.execute("DELETE FROM threads WHERE id = 'B'")
    acme.commit()
    triage.triage_pending(acme, llm, Settings())
    acme.execute("UPDATE threads SET state_json = 'APPLIED-STATE' WHERE id = 'A'")
    acme.commit()
    _msg(
        acme,
        "b1",
        "B",
        "Jane Doe <jane@acme.com>",
        "Interview invitation",
        "About your Backend Engineer application: interview Friday?",
        1,
    )
    llm.triage_calls.clear()
    triage.triage_pending(acme, llm, Settings())
    assert [c["user"] for c in llm.triage_calls if "APPLIED-STATE" in c["user"]]
    assert _row(acme, "A")["canonical_id"] == "B"


def test_verdicts_are_cached_and_reassessed_only_on_change(acme):
    llm = FakeLLM()
    triage.triage_pending(acme, llm, Settings())
    llm.link_calls.clear()
    acme.execute("UPDATE threads SET triaged_at = NULL")
    acme.commit()
    triage.triage_pending(acme, llm, Settings())
    assert llm.link_calls == []  # nothing changed: no re-assessment
    _msg(acme, "c2", "C", "Acme <news@acme.com>", "Acme Monthly", "More news.", 0.5)
    triage.triage_pending(acme, llm, Settings())
    # C changed: its 'unrelated' pairs are re-checked; the related pair A-B is not
    assert len(llm.link_calls) == 2
    assert all("More news." in c["user"] for c in llm.link_calls)


def test_llm_failure_degrades_to_unlinked_and_retries_later(acme):
    failing = FakeLLM(fail_links=True)
    run = triage.triage_pending(acme, failing, Settings())
    assert (run.done, run.failed) == (3, 0)  # triage itself is not blocked
    assert acme.execute("SELECT COUNT(*) FROM thread_links").fetchone()[0] == 0
    assert all(_row(acme, t)["canonical_id"] is None for t in "ABC")
    assert all(_row(acme, t)["links_checked_at"] is None for t in "ABC")
    llm = FakeLLM()
    triage.triage_pending(acme, llm, Settings())
    assert _row(acme, "A")["canonical_id"] == "B"
    assert any("Linked earlier threads" in c["user"] for c in llm.triage_calls)
    assert all(_row(acme, t)["links_checked_at"] for t in "ABC")


def test_invalid_verdict_is_a_failure_not_a_link(acme):
    class Bad(FakeLLM):
        def complete_json(self, **kw):
            if kw["tool_name"] == links.TOOL_NAME:
                self.link_calls.append(kw)
                return {"related": "yes", "confidence": 2}
            return GOOD

    llm = Bad()
    triage.triage_pending(acme, llm, Settings())
    assert acme.execute("SELECT COUNT(*) FROM thread_links").fetchone()[0] == 0
    with pytest.raises(links.LinkError):
        links.validate({"related": True, "confidence": 1.5, "reason": ""})


def test_low_confidence_is_not_a_link(acme):
    class Unsure(FakeLLM):
        def complete_json(self, **kw):
            out = super().complete_json(**kw)
            return {**out, "confidence": 0.3} if kw["tool_name"] == links.TOOL_NAME else out

    triage.triage_pending(acme, Unsure(), Settings())
    assert _row(acme, "A")["canonical_id"] is None


def test_max_candidates_zero_disables_linking(acme):
    llm = FakeLLM()
    triage.triage_pending(acme, llm, Settings(link_max_candidates=0))
    assert llm.link_calls == [] and _row(acme, "A")["canonical_id"] is None


def test_unlink_splits_item_and_is_never_relinked(acme):
    llm = FakeLLM()
    triage.triage_pending(acme, llm, Settings())
    result = assistant.execute_tool(acme, "unlink_thread", {"id": "A"})
    assert result["ok"] and sorted(result["items"]) == [["A"], ["B"]]
    assert _row(acme, "A")["canonical_id"] is None
    assert _row(acme, "A")["triaged_at"] is None and _row(acme, "B")["triaged_at"] is None
    llm.link_calls.clear()
    triage.triage_pending(acme, llm, Settings())
    assert _row(acme, "A")["canonical_id"] is None and llm.link_calls == []
    assert {i["id"] for i in assistant.search_threads(acme, open_for="reply")} == {"A", "B", "C"}
    assert "error" in links.unlink(acme, "A")  # nothing linked any more
    assert "error" in links.unlink(acme, "nope")


def test_unlink_pair_and_cli(tmp_path, capsys):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'data_dir = "{tmp_path}"\n')
    settings = load_settings(cfg, env={})
    conn = db.connect(settings.db_path)
    _msg(conn, "a1", "A", "Acme <jobs@acme.com>", "App", "Backend Engineer applied", 3)
    _msg(conn, "b1", "B", "Acme <jobs@acme.com>", "Next", "Backend Engineer interview", 2)
    triage.triage_pending(conn, FakeLLM(), settings)
    assert _row(conn, "A")["canonical_id"] == "B"
    conn.close()
    assert main(["--config", str(cfg), "unlink", "B", "A"]) == 0
    assert "re-triaged" in capsys.readouterr().out
    conn = db.connect(settings.db_path)
    verdict = conn.execute("SELECT verdict FROM thread_links").fetchone()[0]
    assert verdict == "unlinked" and _row(conn, "A")["canonical_id"] is None
    conn.close()
    assert main(["--config", str(cfg), "unlink", "B", "A"]) == 1


# --- migration and config -------------------------------------------------------------------


def test_migration_is_additive_and_backfills_labels():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY)")
    for version, script in enumerate(db.MIGRATIONS[:5], start=1):
        conn.executescript(script)
        conn.execute("INSERT INTO schema_version VALUES (?)", (version,))
    conn.execute("INSERT INTO threads (id, subject, triaged_at, summary) VALUES ('T', 's', 5, 'x')")
    conn.executemany(
        "INSERT INTO messages (id, thread_id, from_addr, label_ids) VALUES (?, 'T', ?, ?)",
        [("m1", "Acme Talent <t@acme.com>", "INBOX"), ("m2", "Me <me@x.org>", "SENT")],
    )
    conn.commit()
    assert db.migrate(conn) == len(db.MIGRATIONS) == 11
    labels = {tuple(r) for r in conn.execute("SELECT * FROM message_labels")}
    assert labels == {
        ("m1", "T", "addr", "t@acme.com"),
        ("m1", "T", "domain", "acme.com"),
        ("m1", "T", "name", "acme"),
    }
    row = conn.execute(
        "SELECT summary, triaged_at, canonical_id, links_checked_at FROM threads"
    ).fetchone()
    assert row == ("x", 5, None, None)  # existing triage kept; links assessed lazily
    assert conn.execute("SELECT reply_to FROM messages WHERE id='m1'").fetchone() == (None,)


def test_links_config(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        "[links]\nwindow_days = 30\nmax_candidates = 2\nshared_domains = ['@Corp-Mail.com']\n"
    )
    s = load_settings(cfg, env={})
    assert (s.link_window_days, s.link_max_candidates) == (30, 2)
    assert "corp-mail.com" in s.link_shared_domains and "gmail.com" in s.link_shared_domains
    d = Settings()
    assert (d.link_window_days, d.link_max_candidates) == (90, 5)
    cfg.write_text("[links]\nwindow_days = 0\n")
    with pytest.raises(ValueError, match="window_days"):
        load_settings(cfg, env={})


def test_state_json_unchanged_format(acme):
    triage.triage_pending(acme, FakeLLM(), Settings())
    assert json.loads(_row(acme, "B")["state_json"]) == {"state": "new state"}
