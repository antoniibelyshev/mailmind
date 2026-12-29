import json
from datetime import datetime, timedelta, timezone

import pytest

from conftest import NOW, FakeSender, add_thread
from mailmind import assistant, notify, state
from mailmind.config import Settings, load_settings
from mailmind.telegram import TelegramError


def at(hh, mm=0, day=15):
    return datetime(2027, 1, day, hh, mm, tzinfo=timezone.utc)  # noqa: UP017


@pytest.mark.parametrize(
    "spec,now,expected",
    [
        ("22:00-07:00", at(23), True),
        ("22:00-07:00", at(3), True),
        ("22:00-07:00", at(7), False),
        ("22:00-07:00", at(12), False),
        ("22:00-07:00", at(22), True),
        ("13:00-14:00", at(13, 30), True),
        ("13:00-14:00", at(14), False),
        (None, at(3), False),
    ],
)
def test_in_quiet_hours(spec, now, expected):
    assert notify.in_quiet_hours(spec, now) is expected


def test_invalid_config_values_rejected(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text('[notify]\nquiet_hours = "late"\n')
    with pytest.raises(ValueError):
        load_settings(cfg, env={})
    cfg.write_text('[digest]\ntime = "8am"\n')
    with pytest.raises(ValueError):
        load_settings(cfg, env={})
    cfg.write_text('[notify]\nmin_priority = 5\nquiet_hours = "22:00-07:00"\n')
    s = load_settings(cfg, env={})
    assert s.notify_min_priority == 5 and s.quiet_hours == "22:00-07:00"


def test_digest_due_logic():
    assert not notify.digest_due("08:00", at(7, 59), None)
    assert notify.digest_due("08:00", at(8, 0), None)
    assert notify.digest_due("08:00", at(15), "2027-01-14")  # catches up after downtime
    assert not notify.digest_due("08:00", at(15), "2027-01-15")  # once per day


def test_alert_selection(conn):
    add_thread(conn, "hi", priority=4)
    add_thread(conn, "lo", priority=2)
    add_thread(conn, "vip", priority=2, sender="Boss <boss@corp.com>")
    add_thread(conn, "seen", priority=5, notified_at=1)
    add_thread(conn, "done", priority=5, done=1)
    add_thread(conn, "snz", priority=5, snoozed_until=int(NOW.timestamp()) + 3600)
    add_thread(conn, "untriaged", priority=5, triaged_at=None)
    add_thread(conn, "noisy", priority=5, sender="spam@bad.io")
    state.set_sender_rule(conn, "bad.io", "noise")
    state.set_sender_rule(conn, "a@x.com", "vip")  # rule-based VIP covers "lo"
    settings = Settings(vip_senders=("boss@corp.com",))
    ids = {r["id"] for r, _ in notify.select_alerts(conn, settings, int(NOW.timestamp()))}
    assert ids == {"hi", "lo", "vip"}


def test_min_priority_setting(conn):
    add_thread(conn, "p3", priority=3)
    ts = int(NOW.timestamp())
    assert notify.select_alerts(conn, Settings(notify_min_priority=3), ts)
    assert not notify.select_alerts(conn, Settings(notify_min_priority=4), ts)


def test_alerts_sent_once_and_marked(conn, sender):
    add_thread(conn, "a", subject="Pay <now> & soon", priority=5)
    add_thread(conn, "b", priority=4)
    assert notify.send_alerts(conn, Settings(), sender, "9", NOW) == 2
    assert len(sender.sent) == 2 and all(c == "9" for c, _ in sender.sent)
    assert "Pay &lt;now&gt; &amp; soon" in sender.sent[0][1]
    assert conn.execute("SELECT COUNT(*) FROM threads WHERE notified_at IS NULL").fetchone()[0] == 0
    assert notify.send_alerts(conn, Settings(), sender, "9", NOW) == 0  # not repeated
    assert len(sender.sent) == 2


def chat_thread_for(conn, message_id):
    return conn.execute(
        "SELECT t.* FROM chat_messages m JOIN chat_threads t ON t.id = m.thread_id "
        "WHERE m.message_id = ?",
        (message_id,),
    ).fetchone()


def test_each_alert_is_its_own_chat_thread(conn, sender):
    add_thread(conn, "a", subject="First", priority=5)
    add_thread(conn, "b", subject="Second", priority=4)
    notify.send_alerts(conn, Settings(), sender, "9", NOW)
    ctxs = []
    for mid in sender.ids:
        t = chat_thread_for(conn, mid)
        assert t["kind"] == "alert"
        ctxs.append(json.loads(t["context_json"]))
    assert ctxs == [
        {"mail_thread_id": "a", "subject": "First"},
        {"mail_thread_id": "b", "subject": "Second"},
    ]


def test_alerts_beyond_the_limit_share_one_message_and_thread(conn, sender):
    for i in range(7):
        add_thread(conn, f"t{i}", priority=5, last_message_at=NOW.timestamp() - i)
    assert notify.send_alerts(conn, Settings(), sender, "9", NOW) == 7
    assert len(sender.sent) == 6 and "2 more important threads" in sender.sent[-1][1]
    ctx = json.loads(chat_thread_for(conn, sender.ids[-1])["context_json"])
    assert len(ctx["mail_thread_ids"]) == 2
    assert conn.execute("SELECT COUNT(*) FROM chat_threads").fetchone()[0] == 6
    assert conn.execute("SELECT COUNT(*) FROM threads WHERE notified_at IS NULL").fetchone()[0] == 0


def test_max_alerts_per_run_setting(conn, sender):
    for i in range(3):
        add_thread(conn, f"t{i}", priority=5)
    notify.send_alerts(conn, Settings(notify_max_alerts_per_run=1), sender, "9", NOW)
    assert len(sender.sent) == 2


def test_failed_send_leaves_thread_unnotified(conn):
    add_thread(conn, "a", priority=5)

    class Boom:
        def send_message(self, *a, **kw):
            raise RuntimeError("net")

    with pytest.raises(RuntimeError):
        notify.send_alerts(conn, Settings(), Boom(), "9", NOW)
    assert conn.execute("SELECT notified_at FROM threads").fetchone()[0] is None


def test_quiet_hours_hold_alerts_for_digest(conn, sender):
    add_thread(conn, "a", subject="Held one", priority=5)
    settings = Settings(quiet_hours="22:00-07:00")
    night = at(23)
    assert notify.send_alerts(conn, settings, sender, "9", night) == 0
    assert sender.sent == []
    row = conn.execute("SELECT notified_at, alert_held FROM threads").fetchone()
    assert row["notified_at"] is None and row["alert_held"] == 1
    # after quiet hours the held thread is NOT alerted separately...
    assert notify.send_alerts(conn, settings, sender, "9", at(9)) == 0
    # ...it goes out in the digest, which then marks it notified.
    notify.send_digest(conn, settings, sender, "9", at(9))
    assert "Held during quiet hours" in sender.sent[1][1] and "Held one" in sender.sent[1][1]
    assert conn.execute("SELECT notified_at FROM threads").fetchone()[0] is not None


def test_digest_content_and_scheduling(conn, sender):
    add_thread(conn, "r", subject="Reply me", priority=3, category="needs-reply")
    add_thread(conn, "x", subject="Do it", priority=3, category="needs-action", action="by Fri")
    add_thread(conn, "f", subject="Notable", priority=3, category="fyi")
    add_thread(conn, "n", subject="Junk", priority=1, category="noise")
    add_thread(conn, "d", subject="Finished", category="needs-reply", done=1)
    settings = Settings()
    assert notify.send_digest_if_due(conn, settings, sender, "9", NOW)
    assert len(sender.sent) == 4  # header + three items
    text = "\n".join(t for _, t in sender.sent)
    assert "1 to reply · 1 to act on · 1 notable FYI" in text
    assert "Reply me" in text and "Do it" in text and "Action: by Fri" in text
    assert "Notable" in text and "Junk" not in text and "Finished" not in text
    assert not notify.send_digest_if_due(conn, settings, sender, "9", NOW + timedelta(hours=1))
    assert notify.send_digest_if_due(conn, settings, sender, "9", NOW + timedelta(days=1))
    assert len(sender.sent) == 7  # FYI is only notable for a day


def test_digest_items_are_threads_and_extras_are_summarised(conn, sender):
    for i in range(4):
        add_thread(conn, f"r{i}", subject=f"Item {i}", category="needs-reply", priority=3)
    notify.send_digest(conn, Settings(digest_max_items=3), sender, "9", NOW)
    assert "Daily digest" in sender.sent[0][1] and "Item" not in sender.sent[0][1]
    assert len(sender.sent) == 5 and "1 more" in sender.sent[-1][1]
    first = chat_thread_for(conn, sender.ids[1])
    assert first["kind"] == "digest-item"
    assert json.loads(first["context_json"])["mail_thread_id"].startswith("r")
    last = json.loads(chat_thread_for(conn, sender.ids[-1])["context_json"])
    assert last["mail_thread_id"].startswith("r")  # a single leftover keeps a single id
    # the CLI text is still one message
    assert "Item 0" in notify.build_digest(conn, Settings(), NOW)[0]


def test_text_and_telegram_digests_show_the_same_threads(conn, sender):
    settings = Settings()
    add_thread(conn, "h", subject="Held one", priority=5, alert_held=1)
    add_thread(conn, "r", subject="Reply one", category="needs-reply", priority=3)
    add_thread(conn, "a", subject="Action one", category="needs-action", priority=3)
    add_thread(conn, "f", subject="Fyi one", category="fyi", priority=3)
    text, held_ids = notify.build_digest(conn, settings, NOW)
    notify.send_digest(conn, settings, sender, "9", NOW)
    header, *items = [t for _, t in sender.sent]
    assert text.startswith(header + "\n\n") and held_ids == ["h"]
    # a held thread is listed in each of its sections as text, but sent only once
    assert [t.split("\n")[0] for t in items] == [
        "<i>Held during quiet hours</i>",
        "<i>Needs reply</i>",
        "<i>Needs action</i>",
        "<i>Notable FYI</i>",
    ]
    subjects = ["Held one", "Reply one", "Action one", "Fyi one"]
    for subject, item in zip(subjects, items, strict=True):
        assert subject in item and subject in text
    row = conn.execute("SELECT notified_at FROM threads WHERE id = 'h'").fetchone()
    assert row["notified_at"] == int(NOW.timestamp())


class FlakySender(FakeSender):
    """Rejects every send once `room` messages got through."""

    def __init__(self, room):
        super().__init__()
        self.room = room
        self.attempts = 0

    def send_message(self, chat_id, html_text, **kwargs):
        self.attempts += 1
        if len(self.sent) >= self.room:
            raise TelegramError("sendMessage rejected: Too Many Requests")
        return super().send_message(chat_id, html_text, **kwargs)


def test_digest_resumes_after_a_partial_send_failure_and_backs_off(conn):
    for i in range(6):
        add_thread(conn, f"r{i}", subject=f"Item {i}", priority=5, alert_held=1)
    settings = Settings(digest_max_items=5)
    sender = FlakySender(room=4)  # header + 3 items, then 429 on the 5th message

    def tick(seconds):
        now = NOW + timedelta(seconds=seconds)
        return notify.send_digest_if_due(conn, settings, sender, "9", now)

    def unnotified():
        sql = "SELECT COUNT(*) FROM threads WHERE notified_at IS NULL"
        return conn.execute(sql).fetchone()[0]

    with pytest.raises(TelegramError):
        tick(0)
    assert unnotified() == 3  # held alerts count as notified as soon as they are sent
    assert not tick(25) and sender.attempts == 5  # backing off: nothing is tried
    with pytest.raises(TelegramError):
        tick(60)
    assert not tick(150) and sender.attempts == 6  # the second wait is twice as long
    sender.room = 100
    assert tick(180)
    texts = [t for _, t in sender.sent]
    assert len(texts) == 7  # header, 5 items, "1 more"
    assert sum("Daily digest" in t for t in texts) == 1
    for i in range(6):
        assert sum(f"Item {i}" in t for t in texts) == 1
    assert "1 more" in texts[-1] and unnotified() == 0
    assert not tick(3600)
    # the next day starts from the beginning again
    assert tick(86400) and len(sender.sent) == 14


def test_on_demand_digest_does_not_consume_the_daily_one(conn, sender):
    notify.send_digest(conn, Settings(), sender, "9", NOW)
    assert notify.send_digest_if_due(conn, Settings(), sender, "9", NOW)


def _callbacks(kwargs):
    kb = kwargs["reply_markup"]["inline_keyboard"][0]
    return [b["callback_data"] for b in kb]


def test_alert_and_digest_items_get_buttons_but_combined_messages_do_not(conn, sender):
    for i in range(4):
        add_thread(conn, f"t{i}", priority=5)
    notify.send_alerts(conn, Settings(notify_max_alerts_per_run=2), sender, "9", NOW)
    assert [("reply_markup" in k) for k in sender.kwargs] == [True, True, False]
    data = _callbacks(sender.kwargs[0])
    assert len(data) == 2 and all(len(d.encode()) <= 64 for d in data)
    labels = [b["text"] for b in sender.kwargs[0]["reply_markup"]["inline_keyboard"][0]]
    assert "Done" in labels[0] and "Remind later" in labels[1]

    sender.sent.clear()
    sender.kwargs.clear()
    notify.send_digest(conn, Settings(digest_max_items=2), sender, "9", NOW)
    # header, 2 items with buttons, one "N more" without
    assert [("reply_markup" in k) for k in sender.kwargs] == [False, True, True, False]


@pytest.fixture
def clock(monkeypatch):
    """state.snooze rejects past dates by the wall clock: pin it to NOW."""
    monkeypatch.setattr(state.time, "time", lambda: NOW.timestamp())


def press_remind_later(conn, mail_id, now):
    return notify.ACTIONS["r"][1](conn, Settings(), mail_id, now)


def test_remind_later_sends_the_alert_again_once(conn, sender, clock):
    add_thread(conn, "a", subject="Invoice", priority=5)
    assert notify.send_alerts(conn, Settings(), sender, "9", NOW) == 1
    assert press_remind_later(conn, "a", NOW) == "⏰ Reminded in 4h"
    later = NOW + timedelta(hours=4)
    assert notify.send_alerts(conn, Settings(), sender, "9", later - timedelta(minutes=1)) == 0
    assert notify.send_alerts(conn, Settings(), sender, "9", later) == 1
    assert "Invoice" in sender.sent[-1][1]
    assert notify.send_alerts(conn, Settings(), sender, "9", later) == 0
    assert notify.send_alerts(conn, Settings(), sender, "9", later + timedelta(days=1)) == 0
    # a second snooze reminds again
    state.snooze(conn, "a", (later + timedelta(days=2)).isoformat())
    assert notify.send_alerts(conn, Settings(), sender, "9", later + timedelta(days=3)) == 1


@pytest.mark.parametrize("auto_closed_by", [None, "later"])
def test_remind_later_on_a_closed_thread_promises_nothing(conn, clock, auto_closed_by):
    add_thread(conn, "a", done=1, auto_closed_by=auto_closed_by)
    assert press_remind_later(conn, "a", NOW) == "Already closed, no reminder set"
    row = conn.execute("SELECT done, snoozed_until FROM threads WHERE id = 'a'").fetchone()
    assert (row["done"], row["snoozed_until"]) == (1, None)


def test_assistant_snooze_reminds_below_the_alert_priority(conn, sender, clock):
    add_thread(conn, "lo", priority=2)  # e.g. a digest item: never alerted
    assistant.run_tool(conn, "snooze", {"id": "lo", "until": "2027-01-17"})
    assert notify.send_alerts(conn, Settings(), sender, "9", NOW) == 0
    after = at(12, day=17)
    assert notify.send_alerts(conn, Settings(), sender, "9", after) == 1
    assert notify.send_alerts(conn, Settings(), sender, "9", after) == 0


def test_reminder_ending_in_quiet_hours_goes_to_the_digest_once(conn, sender, clock):
    settings = Settings(quiet_hours="22:00-07:00")
    # held and then delivered by a digest before
    add_thread(conn, "a", subject="Invoice", priority=5, alert_held=1, notified_at=1)
    state.snooze(conn, "a", at(23).isoformat())
    assert notify.send_alerts(conn, settings, sender, "9", at(23, 30)) == 0
    assert not sender.sent
    morning = at(8, day=16)
    notify.send_digest(conn, settings, sender, "9", morning)
    assert any("Held during quiet hours" in t and "Invoice" in t for _, t in sender.sent)
    assert notify.send_alerts(conn, settings, sender, "9", morning) == 0
    assert "Held during" not in notify.build_digest(conn, settings, morning)[0]


@pytest.mark.parametrize("cancel", ["done", "noise"])
def test_no_reminder_for_done_or_noise_threads(conn, sender, clock, cancel):
    add_thread(conn, "a", priority=5, notified_at=1)
    press_remind_later(conn, "a", NOW)
    if cancel == "done":
        state.mark_done(conn, "a")
    else:
        state.set_sender_rule(conn, "a@x.com", "noise")
    assert notify.send_alerts(conn, Settings(), sender, "9", NOW + timedelta(hours=5)) == 0
