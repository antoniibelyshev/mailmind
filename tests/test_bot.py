import json

from conftest import NOW, add_thread
from mailmind.bot import Bot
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


def make_bot(conn, sender, llm=None, sync=lambda: "synced"):
    return Bot(Settings(), conn, sender, CHAT, llm, sync, clock=lambda: NOW)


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
    assert "Daily digest" in sender.sent[-1][1]
    bot.handle_text("/sync")
    assert synced == [1] and sender.sent[-1][1] == "done!"
    bot.handle_text("/nope")
    assert "Unknown command" in sender.sent[-1][1]
    assert bot.llm.calls == []  # commands never reach the assistant


def test_free_text_goes_to_assistant_with_history_and_escaping(conn, sender):
    llm = FakeLLM(ChatTurn(text="a <b> & c"), ChatTurn(text="second"))
    bot = make_bot(conn, sender, llm)
    bot.handle_text("first question")
    assert sender.sent[-1][1] == "a &lt;b&gt; &amp; c"
    bot.handle_text("follow-up")
    msgs = llm.calls[1]["messages"]
    assert [m["content"] for m in msgs] == ["first question", "a <b> & c", "follow-up"]


def test_history_is_bounded(conn, sender):
    bot = make_bot(conn, sender, FakeLLM(ChatTurn(text="ok")))
    for i in range(20):
        bot.handle_text(f"q{i}")
    assert len(bot.history) <= 10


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
