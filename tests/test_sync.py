import base64
import os
import stat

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
        self.history = (set(), set(), "10")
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
    g.history = ({"m1", "m2"}, set(), "11")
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
    g.history = ({"m1"}, set(), "11")
    r = run_sync(conn, g)
    assert r.mode == "incremental" and r.changed_threads == 0
    assert conn.execute("SELECT triaged_at FROM threads").fetchone()[0] == 5
    # new message in the thread resets triage
    g.messages["m2"] = msg("m2", body="new", date=3000)
    g.history = ({"m2"}, set(), "12")
    r = run_sync(conn, g)
    assert r.changed_threads == 1
    assert conn.execute("SELECT triaged_at FROM threads").fetchone()[0] is None
    assert get_history_id(conn) == "12"
    assert len(g.queries) == 1  # no re-list


def test_label_change_marks_thread(conn):
    g = FakeGmail()
    g.messages = {"m1": msg("m1")}
    run_sync(conn, g)
    conn.execute("UPDATE threads SET triaged_at = 5")
    conn.commit()
    g.messages["m1"] = msg("m1", labels=("INBOX", "STARRED"))
    g.history = ({"m1"}, set(), "11")
    run_sync(conn, g)
    assert conn.execute("SELECT triaged_at FROM threads").fetchone()[0] is None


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
    g.history = (set(), {"m1"}, "11")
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
        Resp(200, {"historyId": "6", "history": [{"labelsAdded": [{"message": {"id": "b"}}]}]}),
    ]
    c = RestGmailClient(Session(pages))
    assert c.list_history("1") == ({"a", "b"}, set(), "6")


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
