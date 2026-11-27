import json
from datetime import timedelta

from conftest import NOW, add_thread
from mailmind import notify
from mailmind.bot import PRUNE_GRACE_SECONDS, Bot
from mailmind.config import Settings
from mailmind.llm import ChatTurn, LLMError, ToolCall

CHAT = "555"


class FakeLLM:
    def __init__(self, *turns):
        self.turns = list(turns)
        self.calls = []

    def chat(self, **kw):
        self.calls.append(json.loads(json.dumps(kw, default=str)))
        return self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]


def upd(text, chat=555, uid=1):
    return {"update_id": uid, "message": {"chat": {"id": chat}, "text": text}}


def msg(text, mid, reply_to=None, topic=None):
    m = {"chat": {"id": 555}, "text": text, "message_id": mid}
    if reply_to is not None:
        m["reply_to_message"] = {"message_id": reply_to}
    if topic is not None:
        m["message_thread_id"], m["is_topic_message"] = topic, True
    return {"update_id": mid, "message": m}


def make_bot(conn, sender, llm=None, sync=lambda: "synced", clock=lambda: NOW, settings=None):
    return Bot(settings or Settings(), conn, sender, CHAT, llm, sync, clock=clock)


def history(conn, thread_id=None):
    sql = "SELECT history_json FROM chat_threads"
    row = conn.execute(
        sql + (" WHERE id = ?" if thread_id else ""), (thread_id,) if thread_id else ()
    )
    return json.loads(row.fetchone()[0])


def contents(call):
    return [m["content"] for m in call["messages"]]


def test_unauthorized_chat_is_ignored_entirely(conn, sender):
    llm = FakeLLM(ChatTurn(text="secret"))
    bot = make_bot(conn, sender, llm)
    for chat in (556, -1, None):
        bot.handle_update(upd("/digest", chat=chat))
        bot.handle_update(upd("what is in my mail?", chat=chat))
    bot.handle_update({"update_id": 3, "edited_message": {"chat": {"id": 555}, "text": "x"}})
    bot.handle_update({"update_id": 4, "message": {"text": "no chat"}})
    assert sender.sent == [] and llm.calls == []


def test_allowed_chat_is_served_and_replies_go_to_it(conn, sender):
    bot = make_bot(conn, sender)
    bot.handle_update(upd("/help"))
    assert sender.sent and sender.sent[0][0] == CHAT and "/digest" in sender.sent[0][1]


def test_command_routing(conn, sender):
    add_thread(conn, "r", subject="Reply me")
    synced = []
    bot = make_bot(conn, sender, FakeLLM(ChatTurn(text="x")), lambda: synced.append(1) or "done!")
    bot.handle_text("/todo")
    assert "Reply me" in sender.sent[-1][1]
    bot.handle_text("/digest@my_bot")  # group-style suffix
    assert any("Daily digest" in t for _, t in sender.sent)
    bot.handle_text("/sync")
    assert synced == [1] and sender.sent[-1][1] == "done!"
    bot.handle_text("/nope")
    assert "Unknown command" in sender.sent[-1][1]
    assert bot.llm.calls == []  # commands never reach the assistant


def test_free_text_goes_to_assistant_with_thread_history_and_escaping(conn, sender):
    llm = FakeLLM(ChatTurn(text="a <b> & c"), ChatTurn(text="second"))
    bot = make_bot(conn, sender, llm)
    bot.handle_update(msg("first question", 1))
    assert sender.sent[-1][1] == "a &lt;b&gt; &amp; c"
    assert sender.kwargs[-1] == {"reply_to_message_id": 1}  # answers reply to the question
    bot.handle_update(msg("follow-up", 2, reply_to=sender.ids[-1]))
    msgs = llm.calls[1]["messages"]
    assert [m["content"] for m in msgs] == ["first question", "a <b> & c", "follow-up"]


def test_history_is_bounded(conn, sender):
    bot = make_bot(conn, sender, FakeLLM(ChatTurn(text="ok")))
    for i in range(20):
        reply_to = sender.ids[-1] if sender.ids else None
        bot.handle_update(msg(f"q{i}", i + 1, reply_to=reply_to))
    assert len(history(conn)) <= 10
    assert conn.execute("SELECT COUNT(*) FROM chat_threads").fetchone()[0] == 1


def test_assistant_failure_is_reported_not_raised(conn, sender):
    class Bad:
        def chat(self, **kw):
            raise LLMError("overloaded")

    make_bot(conn, sender, Bad()).handle_text("hi")
    assert "overloaded" in sender.sent[-1][1]
    make_bot(conn, sender, None).handle_text("hi")
    assert "ANTHROPIC_API_KEY" in sender.sent[-1][1]


def test_plain_language_state_changes_via_tools(conn, sender):
    add_thread(conn, "t1", subject="Invoice")
    llm = FakeLLM(
        ChatTurn(tool_calls=[ToolCall("1", "mark_done", {"id": "t1"})]),
        ChatTurn(text="Marked 'Invoice' as done."),
    )
    bot = make_bot(conn, sender, llm)
    bot.handle_update(upd("mark the invoice as handled"))
    assert conn.execute("SELECT done FROM threads").fetchone()[0] == 1
    assert sender.sent[-1][1] == "Marked 'Invoice' as done."


def test_sync_and_digest_tools_available_from_chat(conn, sender):
    llm = FakeLLM(
        ChatTurn(tool_calls=[ToolCall("1", "sync_now", {}), ToolCall("2", "send_digest", {})]),
        ChatTurn(text="Done."),
    )
    synced = []
    bot = make_bot(conn, sender, llm, lambda: synced.append(1) or "ok")
    bot.handle_text("sync now and send me the digest")
    assert synced == [1]
    assert any("Daily digest" in t for _, t in sender.sent)
    names = {t["name"] for t in llm.calls[0]["tools"]}
    assert {"sync_now", "send_digest", "mark_done", "snooze", "set_sender_rule"} <= names


def test_process_updates_returns_offset_and_survives_errors(conn, sender):
    class Exploding(FakeLLM):
        def chat(self, **kw):
            raise RuntimeError("bug")

    bot = make_bot(conn, sender, Exploding())
    assert bot.process_updates([upd("boom", uid=10), upd("/help", uid=11)]) == 12
    assert any("/digest" in t for _, t in sender.sent)  # second update still handled
    assert bot.process_updates([]) is None


def test_reply_chain_continues_only_that_threads_history(conn, sender):
    llm = FakeLLM(ChatTurn(text="ok"))
    bot = make_bot(conn, sender, llm)
    bot.handle_update(msg("about invoices", 1))
    invoice_answer = sender.ids[-1]
    bot.handle_update(msg("about the contract", 2))  # not a reply: a new thread
    bot.handle_update(msg("and the due date?", 3, reply_to=invoice_answer))  # reply to the bot
    assert contents(llm.calls[1]) == ["about the contract"]
    assert contents(llm.calls[2]) == ["about invoices", "ok", "and the due date?"]
    bot.handle_update(msg("one more", 4, reply_to=1))  # reply to the owner's own message
    assert contents(llm.calls[3])[-3:] == ["and the due date?", "ok", "one more"]
    assert "about the contract" not in contents(llm.calls[3])
    assert conn.execute("SELECT COUNT(*) FROM chat_threads").fetchone()[0] == 2


def test_new_thread_owns_the_owner_message_and_the_bot_answer(conn, sender):
    bot = make_bot(conn, sender, FakeLLM(ChatTurn(text="ok")))
    bot.handle_update(msg("hello", 7, reply_to=99))  # a reply to an unknown (old) message
    rows = dict(conn.execute("SELECT message_id, thread_id FROM chat_messages").fetchall())
    assert set(rows) == {7, sender.ids[-1]} and len(set(rows.values())) == 1
    assert "expired" not in sender.sent[-1][1]


def test_forum_topic_is_one_thread_and_answers_go_to_the_topic(conn, sender):
    llm = FakeLLM(ChatTurn(text="ok"))
    bot = make_bot(conn, sender, llm)
    bot.handle_update(msg("topic start", 1, topic=42))
    assert sender.kwargs[-1] == {"reply_to_message_id": 1, "message_thread_id": 42}
    bot.handle_update(msg("elsewhere", 2, topic=43))
    # Telegram marks topic messages as replies to the topic's first message: unknown ids
    # fall through to the topic binding.
    bot.handle_update(msg("same topic", 3, reply_to=500, topic=42))
    assert contents(llm.calls[1]) == ["elsewhere"]
    assert contents(llm.calls[2]) == ["topic start", "ok", "same topic"]
    bot.handle_update(msg("/help", 4, topic=42))  # commands work anywhere, in the topic
    assert sender.kwargs[-1] == {"message_thread_id": 42} and len(llm.calls) == 3


def test_threads_survive_a_new_bot_instance(tmp_path, sender):
    from mailmind import db

    path = tmp_path / "persist.db"
    c1 = db.connect(path)
    make_bot(c1, sender, FakeLLM(ChatTurn(text="first answer"))).handle_update(msg("q1", 1))
    c1.close()
    c2 = db.connect(path)  # as after a restart of `mailmind run`
    llm = FakeLLM(ChatTurn(text="ok"))
    make_bot(c2, sender, llm).handle_update(msg("q2", 2, reply_to=sender.ids[-1]))
    assert contents(llm.calls[0]) == ["q1", "first answer", "q2"]
    c2.close()


def test_expired_thread_starts_fresh_and_says_so(conn, sender):
    now = [NOW]
    llm = FakeLLM(ChatTurn(text="ok"))
    settings = Settings(chat_thread_idle_hours=2)
    bot = make_bot(conn, sender, llm, clock=lambda: now[0], settings=settings)
    bot.handle_update(msg("old question", 1))
    answer = sender.ids[-1]
    now[0] = NOW + timedelta(hours=1)
    bot.handle_update(msg("still fresh", 2, reply_to=answer))
    assert contents(llm.calls[1])[0] == "old question"
    now[0] = NOW + timedelta(hours=3, minutes=1)  # idle > 2h since the last activity
    bot.handle_update(msg("too late", 3, reply_to=sender.ids[-1]))
    assert contents(llm.calls[2]) == ["too late"]
    assert sender.sent[-1][1].startswith("<i>That thread expired; starting fresh.</i>")
    assert conn.execute("SELECT COUNT(*) FROM chat_threads").fetchone()[0] == 2
    # the new thread continues normally, without the note
    bot.handle_update(msg("next", 4, reply_to=sender.ids[-1]))
    assert contents(llm.calls[3])[0] == "too late" and "expired" not in sender.sent[-1][1]


def test_expired_topic_thread_is_replaced(conn, sender):
    now = [NOW]
    llm = FakeLLM(ChatTurn(text="ok"))
    bot = make_bot(conn, sender, llm, clock=lambda: now[0])
    bot.handle_update(msg("in topic", 1, topic=5))
    now[0] = NOW + timedelta(hours=25)
    bot.handle_update(msg("back again", 2, topic=5))
    assert contents(llm.calls[1]) == ["back again"] and "expired" in sender.sent[-1][1]
    bot.handle_update(msg("more", 3, topic=5))
    assert contents(llm.calls[2])[0] == "back again"


def test_long_expired_threads_are_pruned(conn, sender):
    now = [NOW]
    bot = make_bot(conn, sender, FakeLLM(ChatTurn(text="ok")), clock=lambda: now[0])
    bot.handle_update(msg("ancient", 1))
    now[0] = NOW + timedelta(hours=24) + timedelta(seconds=PRUNE_GRACE_SECONDS + 60)
    bot.handle_update(msg("new", 2))
    assert conn.execute("SELECT COUNT(*) FROM chat_threads").fetchone()[0] == 1
    assert {r[0] for r in conn.execute("SELECT message_id FROM chat_messages")} == {
        2,
        sender.ids[-1],
    }


def test_reply_to_an_alert_gets_the_mail_thread_as_context(conn, sender):
    from mailmind import notify

    add_thread(conn, "t1", subject="Invoice <due>", priority=5)
    add_thread(conn, "t2", subject="Other", priority=5)
    notify.send_alerts(conn, Settings(), sender, CHAT, NOW)
    llm = FakeLLM(
        ChatTurn(tool_calls=[ToolCall("1", "mark_done", {"id": "t1"})]),
        ChatTurn(text="Done."),
    )
    bot = make_bot(conn, sender, llm)
    bot.handle_update(msg("mark it done", 50, reply_to=sender.ids[0]))
    assert conn.execute("SELECT id FROM threads WHERE done = 1").fetchall()[0][0] == "t1"
    assert "mail thread t1" in llm.calls[0]["system"] and "Invoice" in llm.calls[0]["system"]
    assert "t2" not in llm.calls[0]["system"]
    assert contents(llm.calls[0]) == ["mark it done"]
    # the answer continues the same alert thread
    bot.handle_update(msg("thanks", 51, reply_to=sender.ids[-1]))
    assert "mail thread t1" in llm.calls[-1]["system"]


def test_plain_chat_has_no_mail_thread_context(conn, sender):
    llm = FakeLLM(ChatTurn(text="ok"))
    make_bot(conn, sender, llm).handle_update(msg("hi", 1))
    assert "This conversation is about" not in llm.calls[0]["system"]


def test_reply_to_an_expired_alert_keeps_the_mail_context(conn, sender):
    from mailmind import notify

    add_thread(conn, "t1", subject="Invoice", priority=5)
    notify.send_alerts(conn, Settings(), sender, CHAT, NOW)
    llm = FakeLLM(ChatTurn(text="ok"))
    now = [NOW + timedelta(hours=30)]  # past the default idle window
    bot = make_bot(conn, sender, llm, clock=lambda: now[0])
    bot.handle_update(msg("mark it done", 50, reply_to=sender.ids[0]))
    assert "mail thread t1" in llm.calls[0]["system"]
    assert "expired" in sender.sent[-1][1]
    # the replacement thread keeps the context on later replies
    bot.handle_update(msg("thanks", 51, reply_to=sender.ids[-1]))
    assert "mail thread t1" in llm.calls[-1]["system"]


def test_reply_to_an_expired_digest_keeps_the_mail_context(conn, sender):
    from mailmind import notify

    add_thread(conn, "t1", subject="Invoice", priority=5)
    notify.send_digest(conn, Settings(), sender, CHAT, NOW)
    llm = FakeLLM(ChatTurn(text="ok"))
    now = [NOW + timedelta(hours=30)]
    bot = make_bot(conn, sender, llm, clock=lambda: now[0])
    bot.handle_update(msg("what about the first one?", 50, reply_to=sender.ids[1]))
    assert "t1" in llm.calls[0]["system"] and "This conversation is about" in llm.calls[0]["system"]
    assert "expired" in sender.sent[-1][1]


def test_pruned_alert_thread_reply_starts_fresh_without_context(conn, sender):
    from mailmind import notify

    add_thread(conn, "t1", subject="Invoice", priority=5)
    notify.send_alerts(conn, Settings(), sender, CHAT, NOW)
    alert_id = sender.ids[0]
    llm = FakeLLM(ChatTurn(text="ok"))
    now = [NOW]
    bot = make_bot(conn, sender, llm, clock=lambda: now[0])
    bot.handle_update(msg("hello", 1))  # an unrelated chat thread, active at NOW
    now[0] = NOW + timedelta(hours=24) + timedelta(seconds=PRUNE_GRACE_SECONDS + 60)
    bot.handle_update(msg("new", 2))  # creating a thread prunes the long-expired alert thread
    assert (
        conn.execute("SELECT 1 FROM chat_messages WHERE message_id = ?", (alert_id,)).fetchone()
        is None
    )
    bot.handle_update(msg("mark it done", 3, reply_to=alert_id))
    assert "This conversation is about" not in llm.calls[-1]["system"]
    assert "expired" not in sender.sent[-1][1]


def test_forum_topic_expiry_then_prune_after_grace(conn, sender):
    now = [NOW]
    llm = FakeLLM(ChatTurn(text="ok"))
    bot = make_bot(conn, sender, llm, clock=lambda: now[0])
    bot.handle_update(msg("in topic", 1, topic=5))
    now[0] = NOW + timedelta(hours=25)  # expired, inside the grace period: noted
    bot.handle_update(msg("second", 2, topic=5))
    assert "expired" in sender.sent[-1][1]
    now[0] = (
        NOW
        + timedelta(hours=25)
        + timedelta(hours=24)
        + timedelta(seconds=PRUNE_GRACE_SECONDS + 60)
    )
    bot.handle_update(
        msg("third", 3, topic=5)
    )  # late reply still gets the note; the new thread prunes old ones
    assert "expired" in sender.sent[-1][1]
    assert contents(llm.calls[-1]) == ["third"]
    assert conn.execute("SELECT COUNT(*) FROM chat_threads").fetchone()[0] == 1


def cb_update(data, chat=555, mid=7, cid="c1"):
    return {
        "update_id": 1,
        "callback_query": {
            "id": cid,
            "data": data,
            "message": {"chat": {"id": chat}, "message_id": mid, "text": "🔔 Hi <b>"},
        },
    }


def alert_buttons(conn, sender, **settings):
    add_thread(conn, "a", priority=5)
    notify.send_alerts(conn, Settings(**settings), sender, CHAT, NOW)
    kb = sender.kwargs[0]["reply_markup"]["inline_keyboard"][0]
    return {b["text"]: b["callback_data"] for b in kb}


def test_callback_done_marks_done_and_edits_message(conn, sender):
    buttons = alert_buttons(conn, sender)
    bot = make_bot(conn, sender)
    bot.handle_update(cb_update(buttons["✓ Done"]))
    assert conn.execute("SELECT done FROM threads WHERE id='a'").fetchone()[0] == 1
    assert sender.answers[0][0] == "c1"
    ((mid, text),) = sender.edits
    assert mid == 7 and "✓ Done" in text and "&lt;b&gt;" in text


def test_callback_edit_keeps_bold_and_links(conn, sender):
    buttons = alert_buttons(conn, sender)
    update = cb_update(buttons["✓ Done"])
    # "😀 Hi <x> link": emoji is 2 UTF-16 units
    update["callback_query"]["message"]["text"] = "😀 Hi <x> link"
    update["callback_query"]["message"]["entities"] = [
        {"type": "bold", "offset": 3, "length": 2},
        {"type": "text_link", "offset": 10, "length": 4, "url": "https://e.com/?a=1&b=2"},
    ]
    make_bot(conn, sender).handle_update(update)
    ((_, text),) = sender.edits
    assert text.startswith(
        '😀 <b>Hi</b> &lt;x&gt; <a href="https://e.com/?a=1&amp;b=2">link</a>\n\n'
    )


def test_callback_remind_later_snoozes_for_configured_hours(conn, sender):
    buttons = alert_buttons(conn, sender, remind_later_hours=2)
    bot = make_bot(conn, sender, settings=Settings(remind_later_hours=2))
    bot.handle_update(cb_update(buttons["⏰ Remind later"]))
    row = conn.execute("SELECT done, snoozed_until FROM threads WHERE id='a'").fetchone()
    assert row["done"] == 0 and row["snoozed_until"] == int(NOW.timestamp()) + 2 * 3600
    assert "Reminded in 2h" in sender.edits[0][1]


def test_callback_from_wrong_chat_is_ignored(conn, sender):
    buttons = alert_buttons(conn, sender)
    make_bot(conn, sender).handle_update(cb_update(buttons["✓ Done"], chat=999))
    assert conn.execute("SELECT done FROM threads WHERE id='a'").fetchone()[0] == 0
    assert not sender.answers and not sender.edits


def test_stale_or_garbage_callbacks_are_harmless(conn, sender):
    alert_buttons(conn, sender)
    bot = make_bot(conn, sender)
    for data in ("a:d:9999", "a:zz:1", "nope", "a:d:x", None, "a:d:1:2"):
        bot.handle_update(cb_update(data))
    assert len(sender.answers) == 6 and not sender.edits
    assert all("no longer available" in t for _, t in sender.answers)
    assert conn.execute("SELECT done FROM threads WHERE id='a'").fetchone()[0] == 0
    # a deleted mail thread: answered, no crash
    conn.execute("DELETE FROM messages WHERE thread_id='a'")
    conn.execute("DELETE FROM threads WHERE id='a'")
    conn.commit()
    bot.handle_update(cb_update("a:d:1"))
    assert "not found" in sender.answers[-1][1]
