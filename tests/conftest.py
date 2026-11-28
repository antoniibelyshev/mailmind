from datetime import datetime, timezone

import pytest

from mailmind import db

NOW = datetime(2027, 1, 15, 12, 0, tzinfo=timezone.utc)  # noqa: UP017


def add_thread(conn, tid, subject="S", priority=3, category="needs-reply", sender="a@x.com", **kw):
    cols = {
        "id": tid,
        "subject": subject,
        "last_message_at": int(NOW.timestamp()) - 60,
        "category": category,
        "priority": priority,
        "summary": f"sum {tid}",
        "needs_reply": int(category == "needs-reply"),
        "needs_action": int(category == "needs-action"),
        "triaged_at": int(NOW.timestamp()) - 30,
        **kw,
    }
    conn.execute(
        f"INSERT INTO threads ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        list(cols.values()),
    )
    conn.execute(
        "INSERT INTO messages (id, thread_id, from_addr, subject, body_text, internal_date) "
        "VALUES (?,?,?,?,?,?)",
        (f"m-{tid}", tid, sender, subject, "body", cols["last_message_at"]),
    )
    conn.commit()


class FakeSender:
    """Records sends; returns one fake Telegram message id per send (from 1000 up)."""

    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        self.kwargs: list[dict] = []
        self.ids: list[int] = []
        self.answers: list[tuple[str, str]] = []
        self.edits: list[tuple[int, str]] = []
        self.edit_markups: list[dict | None] = []

    def answer_callback_query(self, callback_query_id, text=""):
        self.answers.append((callback_query_id, text))

    def edit_message_text(self, chat_id, message_id, html_text, *, reply_markup=None):
        self.edits.append((message_id, html_text))
        self.edit_markups.append(reply_markup)

    def send_message(self, chat_id, html_text, **kwargs):
        self.sent.append((str(chat_id), html_text))
        self.kwargs.append(kwargs)
        self.ids.append(1000 + len(self.ids))
        return [self.ids[-1]]


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


@pytest.fixture
def sender():
    return FakeSender()
