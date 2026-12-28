import base64
import os
import stat
import time

import pytest

from mailmind import db
from mailmind.gmail import SCOPES, HistoryExpired, RestGmailClient, save_token
from mailmind.mime import extract_body, parse_message
from mailmind.sync import get_history_id, run_sync


def b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def msg(mid, tid="t1", body="hello", subject="Hi", date=1000, labels=("INBOX",)):
    return {
        "id": mid,
        "threadId": tid,
        "snippet": "snip",
        "labelIds": list(labels),
        "internalDate": str(date),
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "Subject", "value": subject},
                {"name": "From", "value": "a@x.com"},
            ],
            "body": {"data": b64(body)},
        },
    }


class FakeGmail:
    def __init__(self):
        self.messages = {}
        self.history_id = "10"
        self.history = (set(), set(), "10", {})
        self.expired = False
        self.queries = []

    def profile_history_id(self):
        return self.history_id

    def list_message_ids(self, query):
        self.queries.append(query)
        yield from list(self.messages)

    def get_message(self, mid):
        return self.messages.get(mid)

    def list_history(self, start):
        if self.expired:
            raise HistoryExpired(start)
        return self.history


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


def test_multipart_prefers_plain():
    payload = {
        "mimeType": "multipart/alternative",
        "parts": [
            {"mimeType": "text/html", "body": {"data": b64("<p>html</p>")}},
            {"mimeType": "text/plain", "body": {"data": b64("plain")}},
        ],
    }
    assert extract_body(payload) == "plain"


def test_html_only_is_stripped():
    html = "<html><head><style>x{}</style></head><body><p>Hi&nbsp;there</p><div>bye</div></body>"
    out = extract_body({"mimeType": "text/html", "body": {"data": b64(html)}})
    assert "Hi" in out and "bye" in out and "<" not in out and "x{}" not in out


def test_encoded_headers():
    m = msg("1", subject="=?UTF-8?B?Q2Fmw6k=?=")
    assert parse_message(m)["subject"] == "Café"


def test_backfill_then_idempotent(conn):
    g = FakeGmail()
    g.messages = {"m1": msg("m1"), "m2": msg("m2", date=2000)}
    r = run_sync(conn, g, backfill_days=7)
    assert r.mode == "backfill" and r.fetched == 2
    assert g.queries == ["newer_than:7d"]
    assert get_history_id(conn) == "10"
    counts = [
        conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("threads", "messages")
    ]
    assert counts == [1, 2]
    assert conn.execute("SELECT last_message_at FROM threads").fetchone()[0] == 2000
    g.history = ({"m1", "m2"}, set(), "11", {})
    run_sync(conn, g)
    counts2 = [
        conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("threads", "messages")
    ]
    assert counts2 == counts


def test_incremental_uses_history_and_marks_changed(conn):
    g = FakeGmail()
    g.messages = {"m1": msg("m1")}
    run_sync(conn, g)
    conn.execute("UPDATE threads SET triaged_at = 5")
    conn.commit()
    # unchanged re-fetch keeps triage
    g.history = ({"m1"}, set(), "11", {})
    r = run_sync(conn, g)
    assert r.mode == "incremental" and r.changed_threads == 0
    assert conn.execute("SELECT triaged_at FROM threads").fetchone()[0] == 5
    # new message in the thread resets triage
    g.messages["m2"] = msg("m2", body="new", date=3000)
    g.history = ({"m2"}, set(), "12", {})
    r = run_sync(conn, g)
    assert r.changed_threads == 1
    assert conn.execute("SELECT triaged_at FROM threads").fetchone()[0] is None
    assert get_history_id(conn) == "12"
    assert len(g.queries) == 1  # no re-list


@pytest.mark.parametrize("path", ["history", "relist"])
def test_label_change_keeps_done_snooze_and_triage(conn, path):
    from mailmind import state, triage
    from mailmind.config import Settings

    class LLM:
        calls = 0

        def complete_json(self, **kw):
            self.calls += 1
            return {
                "category": "needs-reply",
                "priority": 4,
                "summary": "asks",
                "needs_reply": True,
                "needs_action": False,
                "action": "",
                "state": "open",
            }

    g, llm, settings = FakeGmail(), LLM(), Settings(link_max_candidates=0)
    g.messages = {"m1": msg("m1", labels=("INBOX", "UNREAD"))}
    run_sync(conn, g)
    triage.triage_pending(conn, llm, settings)
    state.mark_done(conn, "t1")
    conn.execute("UPDATE threads SET snoozed_until = 4000000000, alert_held = 1")
    conn.commit()
    query = "SELECT triaged_at, done, snoozed_until, alert_held FROM threads"
    before = tuple(conn.execute(query).fetchone())

    if path == "history":  # applied locally: no message fetch
        g.get_message = lambda mid: pytest.fail("refetched")
        changes = {"m1": {"UNREAD": False, "INBOX": False, "STARRED": True}}
        g.history = (set(), set(), "11", changes)
    else:  # expired history: the relist sees the new labels
        g.expired = True
        g.messages["m1"] = msg("m1", labels=("STARRED",))
    assert run_sync(conn, g).changed_threads == 0
    triage.triage_pending(conn, llm, settings)

    assert llm.calls == 1
    assert tuple(conn.execute(query).fetchone()) == before
    assert conn.execute("SELECT label_ids FROM messages").fetchone()[0] == "STARRED"


def test_label_change_of_unstored_message(conn):
    g = FakeGmail()
    g.messages = {"m1": msg("m1", date=2000)}
    run_sync(conn, g)
    conn.execute("UPDATE threads SET triaged_at = 5, notified_at = 6")
    conn.commit()
    g.messages["old"] = msg("old", body="older")  # e.g. predates the backfill window
    g.messages["other"] = msg("other", tid="t2", date=int(time.time() * 1000))
    g.history = (set(), set(), "11", {"old": {"INBOX": False}, "other": {"STARRED": True}})
    r = run_sync(conn, g)
    assert (r.fetched, r.changed_threads) == (2, 1)
    rows = conn.execute("SELECT id, triaged_at, notified_at FROM threads ORDER BY id")
    assert [tuple(row) for row in rows] == [("t1", 5, 6), ("t2", None, None)]


@pytest.mark.parametrize(
    "age_days, labels, picked_up",
    [(8, ("INBOX",), False), (1, ("TRASH",), False), (1, ("INBOX",), True)],
    ids=["older-than-window", "trashed", "recent"],
)
def test_label_change_alerts_only_recent_unstored_mail(conn, age_days, labels, picked_up):
    from conftest import NOW
    from mailmind import notify, triage
    from mailmind.config import Settings

    class LLM:
        calls = 0

        def complete_json(self, **kw):
            self.calls += 1
            return {
                "category": "needs-reply",
                "priority": 5,
                "summary": "asks",
                "needs_reply": True,
                "needs_action": False,
                "action": "",
                "state": "open",
            }

    class Sender:
        sent = 0

        def send_message(self, chat_id, text, **kw):
            self.sent += 1

    g, llm, sender = FakeGmail(), LLM(), Sender()
    settings = Settings(link_max_candidates=0)
    run_sync(conn, g, backfill_days=7)
    date = int((time.time() - age_days * 86400) * 1000)
    g.messages["m1"] = msg("m1", date=date, labels=labels)
    g.history = (set(), set(), "11", {"m1": {"UNREAD": False}})
    r = run_sync(conn, g, backfill_days=7)
    triage.triage_pending(conn, llm, settings)
    notify.send_alerts(conn, settings, sender, "9", NOW)

    expected = int(picked_up)
    assert (r.changed_threads, llm.calls, sender.sent) == (expected, expected, expected)
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == expected
    assert get_history_id(conn) == "11"


def test_label_change_to_sent_drops_sender_labels(conn):
    g = FakeGmail()
    g.messages = {"m1": msg("m1")}
    run_sync(conn, g)
    count = "SELECT COUNT(*) FROM message_labels WHERE kind = 'addr'"
    assert conn.execute(count).fetchone()[0] == 1
    g.history = (set(), set(), "11", {"m1": {"SENT": True}})
    run_sync(conn, g)
    assert conn.execute(count).fetchone()[0] == 0


def test_expired_history_falls_back_to_bounded_relist(conn):
    g = FakeGmail()
    g.messages = {"m1": msg("m1")}
    run_sync(conn, g)
    g.expired = True
    g.history_id = "99"
    g.messages["m2"] = msg("m2", tid="t2")
    r = run_sync(conn, g, backfill_days=14)
    assert r.mode == "fallback" and r.fetched == 2
    assert g.queries[-1] == "newer_than:14d"
    assert get_history_id(conn) == "99"


def test_deleted_messages_removed(conn):
    g = FakeGmail()
    g.messages = {"m1": msg("m1")}
    run_sync(conn, g)
    g.history = (set(), {"m1"}, "11", {})
    r = run_sync(conn, g)
    assert r.deleted == 1
    assert conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0] == 0


def test_scope_is_readonly_only():
    assert SCOPES == ["https://www.googleapis.com/auth/gmail.readonly"]


def test_token_saved_0600(tmp_path):
    p = tmp_path / "d" / "token.json"
    save_token(p, "{}")
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600


class Resp:
    def __init__(self, status, data=None):
        self.status_code = status
        self._data = data or {}

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        return self.responses.pop(0)


def test_rest_retries_with_backoff():
    sleeps = []
    s = Session([Resp(429), Resp(503), Resp(200, {"historyId": "7"})])
    c = RestGmailClient(s, sleep=sleeps.append)
    assert c.profile_history_id() == "7"
    assert sleeps == [1, 2]


def test_rest_history_404_raises_and_paginates():
    c = RestGmailClient(Session([Resp(404)]), sleep=lambda _: None)
    with pytest.raises(HistoryExpired):
        c.list_history("1")
    pages = [
        Resp(
            200,
            {
                "historyId": "5",
                "nextPageToken": "n",
                "history": [{"messagesAdded": [{"message": {"id": "a"}}]}],
            },
        ),
        Resp(
            200,
            {
                "historyId": "6",
                "history": [
                    {"labelsAdded": [{"message": {"id": "b"}, "labelIds": ["STARRED", "X"]}]},
                    {"labelsRemoved": [{"message": {"id": "b"}, "labelIds": ["X"]}]},
                    {"labelsRemoved": [{"message": {"id": "a"}, "labelIds": ["UNREAD"]}]},
                ],
            },
        ),
    ]
    c = RestGmailClient(Session(pages))
    assert c.list_history("1") == ({"a"}, set(), "6", {"b": {"STARRED": True, "X": False}})


def test_backfill_adds_only_new_and_keeps_state(conn):
    from conftest import NOW
    from mailmind import notify
    from mailmind.config import Settings
    from mailmind.sync import run_backfill

    g = FakeGmail()
    g.messages = {"m1": msg("m1", tid="old")}
    run_sync(conn, g, backfill_days=7)
    conn.execute("UPDATE threads SET triaged_at = 50, notified_at = NULL, priority = 5")
    conn.commit()
    g.messages["m2"] = msg("m2", tid="old", date=500)  # older message of a known thread
    g.messages["m3"] = msg("m3", tid="new", date=900, subject="Ancient")
    g.history_id = "99"
    fetched = []
    orig = g.get_message
    g.get_message = lambda mid: fetched.append(mid) or orig(mid)

    r = run_backfill(conn, g, 60, now=NOW.timestamp())
    assert g.queries[-1] == "newer_than:60d"
    assert fetched == ["m2", "m3"]  # m1 already stored: not re-fetched
    assert (r.fetched, r.changed_threads) == (2, 1)
    assert get_history_id(conn) == "10"
    old = conn.execute("SELECT * FROM threads WHERE id = 'old'").fetchone()
    assert (old["triaged_at"], old["notified_at"]) == (50, None)
    new = conn.execute("SELECT * FROM threads WHERE id = 'new'").fetchone()
    assert new["triaged_at"] is None and new["notified_at"] == int(NOW.timestamp())

    # once triaged with a high priority, the backfilled thread is still never alerted
    conn.execute("UPDATE threads SET triaged_at = 60, priority = 5 WHERE id = 'new'")
    conn.execute("UPDATE threads SET notified_at = 1 WHERE id = 'old'")
    conn.commit()

    class Sender:
        sent = []

        def send_message(self, chat_id, text, **kw):
            self.sent.append(text)

    s = Sender()
    assert notify.send_alerts(conn, Settings(), s, "9", NOW) == 0 and not s.sent
    assert "Ancient" not in notify.build_digest(conn, Settings(), NOW)[0]


def test_backfill_rejects_non_positive_days(conn):
    from mailmind.sync import run_backfill

    with pytest.raises(ValueError):
        run_backfill(conn, FakeGmail(), 0)


def test_parse_message_reply_to_and_attachments():
    m = msg("1")
    m["payload"]["headers"].append({"name": "Reply-To", "value": "r@y.com"})
    m["payload"].update(mimeType="multipart/mixed", body={})
    m["payload"]["parts"] = [
        {"mimeType": "text/plain", "body": {"data": b64("hi")}},
        {"mimeType": "application/pdf", "filename": "cv.pdf", "body": {"attachmentId": "a"}},
    ]
    rec = parse_message(m)
    assert rec["reply_to"] == "r@y.com"
    assert rec["attachments"] == "cv.pdf (application/pdf)"
    assert rec["body_text"] == "hi"
    assert parse_message(msg("2"))["attachments"] == ""
