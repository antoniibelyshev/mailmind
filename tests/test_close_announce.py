"""Auto-close announcements: short 'Closed' message with Undo, digest during quiet hours."""

import json
from datetime import timedelta

from conftest import NOW, add_thread
from mailmind import notify, runner
from mailmind.bot import Bot
from mailmind.config import Settings
from mailmind.sync import SyncResult
from mailmind.triage import TriageRun

CHAT = "555"
TS = int(NOW.timestamp())
QUIET = f"{(NOW - timedelta(hours=1)):%H:%M}-{(NOW + timedelta(hours=1)):%H:%M}"


def add_close(conn, tid, subject="Pay invoice", reason="receipt for INV-1", by="conf"):
    if not conn.execute("SELECT 1 FROM threads WHERE id = ?", (by,)).fetchone():
        add_thread(conn, by, subject="Receipt", category="fyi", priority=5, sender="r@payco.io")
    add_thread(
        conn,
        tid,
        subject=subject,
        category="needs-action",
        priority=4,
        sender="Bob <bob@x.com>",
        done=1,
        auto_closed_by=by,
        auto_closed_by_last=conn.execute(
            "SELECT last_message_at FROM threads WHERE id = ?", (by,)
        ).fetchone()[0],
        auto_closed_at=TS - 10,
        auto_close_reason=reason,
    )


def notified(conn, tid):
    return conn.execute(
        "SELECT auto_close_notified_at FROM threads WHERE id = ?", (tid,)
    ).fetchone()[0]


def bot(conn, sender):
    return Bot(Settings(), conn, sender, CHAT, None, lambda: "ok", clock=lambda: NOW)


def press(data, markup=None, chat=CHAT, mid=7):
    message = {"chat": {"id": chat}, "message_id": mid, "text": "✅ Closed"}
    if markup:
        message["reply_markup"] = markup
    return {"update_id": 1, "callback_query": {"id": "c1", "data": data, "message": message}}


def test_single_close_announced_once_with_undo(conn, sender):
    add_close(conn, "req")
    assert notify.send_closes(conn, Settings(), sender, CHAT, NOW) == 1
    (_, text) = sender.sent[0]
    assert "Closed" in text and "Pay invoice" in text and "Bob" in text
    assert "receipt for INV-1" in text
    kb = sender.kwargs[0]["reply_markup"]["inline_keyboard"]
    assert len(kb) == 1 and len(kb[0]) == 1 and "Undo" in kb[0][0]["text"]
    assert notified(conn, "req") == TS
    kind = conn.execute("SELECT kind FROM chat_threads").fetchone()[0]
    assert kind == "auto-close"
    # no double announcement across cycles
    assert notify.send_closes(conn, Settings(), sender, CHAT, NOW) == 0
    assert len(sender.sent) == 1


def test_batched_closes_one_message_one_undo_each(conn, sender):
    add_close(conn, "r1", subject="One")
    add_close(conn, "r2", subject="Two", reason="other reason")
    assert notify.send_closes(conn, Settings(), sender, CHAT, NOW) == 2
    assert len(sender.sent) == 1
    text = sender.sent[0][1]
    assert "One" in text and "Two" in text and "other reason" in text
    kb = sender.kwargs[0]["reply_markup"]["inline_keyboard"]
    assert len(kb) == 2
    assert kb[0][0]["callback_data"] != kb[1][0]["callback_data"]
    assert notified(conn, "r1") == notified(conn, "r2") == TS


def test_failed_send_keeps_close_pending(conn, sender):
    add_close(conn, "req")

    def boom(*a, **k):
        raise RuntimeError("down")

    sender.send_message = boom
    try:
        notify.send_closes(conn, Settings(), sender, CHAT, NOW)
    except RuntimeError:
        pass
    assert notified(conn, "req") is None


def test_undo_reopens_and_edits_message(conn, sender):
    add_close(conn, "req")
    notify.send_closes(conn, Settings(), sender, CHAT, NOW)
    data = sender.kwargs[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    bot(conn, sender).handle_update(press(data))
    row = conn.execute("SELECT done, auto_closed_by FROM threads WHERE id='req'").fetchone()
    assert row["done"] == 0 and row["auto_closed_by"] is None
    ((mid, text),) = sender.edits
    assert mid == 7 and "Reopened" in text and "Pay invoice" in text
    assert "Reopened" in sender.answers[0][1]


def test_undo_in_batch_reopens_only_that_close_and_keeps_other_button(conn, sender):
    add_close(conn, "r1", subject="One")
    add_close(conn, "r2", subject="Two")
    notify.send_closes(conn, Settings(), sender, CHAT, NOW)
    markup = sender.kwargs[0]["reply_markup"]
    second = markup["inline_keyboard"][1][0]["callback_data"]
    bot(conn, sender).handle_update(press(second, markup))
    done = {r["id"]: r["done"] for r in conn.execute("SELECT id, done FROM threads")}
    assert done["r1"] == 1 and done["r2"] == 0
    left = sender.edit_markups[0]["inline_keyboard"]
    assert (
        len(left) == 1
        and left[0][0]["callback_data"] == markup["inline_keyboard"][0][0]["callback_data"]
    )


def test_undo_from_wrong_chat_ignored(conn, sender):
    add_close(conn, "req")
    notify.send_closes(conn, Settings(), sender, CHAT, NOW)
    data = sender.kwargs[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    bot(conn, sender).handle_update(press(data, chat=999))
    assert conn.execute("SELECT done FROM threads WHERE id='req'").fetchone()[0] == 1
    assert not sender.answers and not sender.edits


def test_bad_undo_callbacks_harmless_and_undo_not_on_normal_alerts(conn, sender):
    add_close(conn, "r1")
    add_close(conn, "r2")
    notify.send_closes(conn, Settings(), sender, CHAT, NOW)
    b = bot(conn, sender)
    for data in ("a:u:999", "a:u:1:9", "a:u:1", "a:u:1:x", "a:d:1:0"):
        b.handle_update(press(data))
    assert all("no longer available" in t for _, t in sender.answers)
    assert not sender.edits
    assert conn.execute("SELECT COUNT(*) FROM threads WHERE done = 1").fetchone()[0] == 2
    labels = [x["text"] for x in notify.action_keyboard(1)["inline_keyboard"][0]]
    assert not any("Undo" in label for label in labels)


def test_reply_to_announcement_gets_close_context(conn, sender):
    add_close(conn, "req")
    notify.send_closes(conn, Settings(), sender, CHAT, NOW)
    row = conn.execute("SELECT * FROM chat_threads").fetchone()
    from mailmind.bot import thread_context

    ctx = thread_context(row)
    assert "req" in ctx and "conf" in ctx and "receipt for INV-1" in ctx
    mid = sender.ids[0]
    assert (
        conn.execute("SELECT thread_id FROM chat_messages WHERE message_id = ?", (mid,)).fetchone()[
            0
        ]
        == row["id"]
    )


def test_quiet_hours_hold_closes_for_the_digest(conn, sender):
    add_close(conn, "req")
    s = Settings(quiet_hours=QUIET)
    assert notify.send_closes(conn, s, sender, CHAT, NOW) == 0
    assert not sender.sent and notified(conn, "req") is None
    text = notify.build_digest(conn, s, NOW)[0]
    assert "Closed automatically (1)" in text and "receipt for INV-1" in text
    notify.send_digest(conn, s, sender, CHAT, NOW)
    joined = "\n".join(t for _, t in sender.sent)
    assert "Closed automatically" in joined and "receipt for INV-1" in joined
    assert notified(conn, "req") == TS
    assert "Closed automatically" not in notify.build_digest(conn, s, NOW)[0]
    # the closed item is not listed as an open digest item
    assert "Pay invoice" not in notify.build_digest(conn, s, NOW)[0]
    assert not any("<i>Needs action</i>" in t and "Pay invoice" in t for _, t in sender.sent)


def test_confirmation_mail_sends_no_alert_and_closed_item_none(conn, sender):
    add_close(conn, "req")  # "conf" is a priority-5 FYI that would normally alert
    assert notify.send_alerts(conn, Settings(), sender, CHAT, NOW) == 0
    assert not sender.sent
    # a normal thread still alerts
    add_thread(conn, "other", priority=5)
    assert notify.send_alerts(conn, Settings(), sender, CHAT, NOW) == 1


def test_cycle_announces_and_does_not_repeat(conn, sender):
    add_close(conn, "req")
    p = runner.Pipeline(
        Settings(),
        conn,
        lambda c: SyncResult("incremental", 0, 0, 0),
        lambda c: TriageRun(0, 0),
        sender,
        "9",
        clock=lambda: NOW,
    )
    res = p.cycle()
    assert "Auto-closes announced: 1" in res.summary()
    closed = [t for _, t in sender.sent if "Closed" in t and "Pay invoice" in t]
    assert len(closed) >= 1
    n = len(sender.sent)
    p.cycle()
    assert not [t for _, t in sender.sent[n:] if "Pay invoice" in t]
    assert json.loads(conn.execute("SELECT context_json FROM chat_threads").fetchone()[0])
