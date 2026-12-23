"""The bot on telegram-hub: the same Bot and loop, with the hub in place of the Bot API."""

import pytest

from conftest import NOW, add_thread
from mailmind import hub as hub_module
from mailmind import notify
from mailmind.bot import Bot
from mailmind.cli import main
from mailmind.config import Settings, load_settings
from mailmind.hub import CHAT_ID, COMMANDS, ID_BASE, HubTelegram
from mailmind.llm import ChatTurn
from mailmind.telegram import TelegramError
from mailmind.telegram_hub import HubError, TelegramHub


class FakeLLM:
    def __init__(self):
        self.calls = []

    def chat(self, **kw):
        self.calls.append([m["content"] for m in kw["messages"]])
        return ChatTurn(text=f"answer {len(self.calls)}")


class FakeHub:
    """The calls of telegram_hub.TelegramHub that mailmind uses; events stay until acknowledged."""

    def __init__(self):
        self.queue, self.sent, self.edits, self.acked = [], [], [], []
        self.commands = None
        self.results = []  # answers for the next sends and gets, instead of "sent"
        self.paired = True

    def _next(self, n):
        if self.results:
            r = self.results.pop(0)
            if isinstance(r, Exception):
                raise r
            return {"id": n, "message_ids": [], **r}
        return {"id": n, "status": "sent", "message_ids": [100 + n]}

    def project(self):
        return {"bot": "hub_bot", "paired": self.paired}

    def set_commands(self, commands):
        self.commands = commands

    def events(self, wait):
        return list(self.queue)

    def ack(self, *ids):
        self.acked += ids
        self.queue = [e for e in self.queue if e["id"] not in ids]

    def send(self, text, **options):
        result = self._next(len(self.sent) + 1)
        self.sent.append((text, options))
        return result

    def get(self, message_id):
        return self._next(message_id)

    def edit(self, message_id, text, **options):
        self.edits.append((message_id, text, options))


@pytest.fixture
def fake():
    return FakeHub()


@pytest.fixture
def client(fake):
    return HubTelegram(fake, sleep=lambda s: None)


def make_bot(conn, client, llm=None):
    return Bot(Settings(), conn, client, CHAT_ID, llm, lambda: "synced", clock=lambda: NOW)


def message(event_id, text, thread=1, reply_to=None):
    e = {"id": event_id, "type": "message", "text": text, "message_id": event_id, "thread": thread}
    return {**e, **({"reply_to": {"message_id": reply_to}} if reply_to else {})}


def turn(bot, client, offset=None):
    """One round of run_loop's polling."""
    return bot.process_updates(client.get_updates(offset)) or offset


def test_conversation_continues_by_reply_and_new_messages_start_anew(conn, fake, client):
    llm = FakeLLM()
    bot = make_bot(conn, client, llm)
    fake.queue = [message(1, "first")]
    offset = turn(bot, client)
    assert fake.sent[0] == ("answer 1", {"format": "html", "wait": 25, "reply_to": 1})
    fake.queue = [message(2, "more", reply_to=101), message(3, "other", thread=2)]
    turn(bot, client, offset)
    assert llm.calls[1] == ["first", "answer 1", "more"]
    assert llm.calls[2] == ["other"]


def test_updates_are_acknowledged_only_by_the_next_poll(conn, fake, client):
    fake.queue = [message(5, "/todo"), message(4, "/todo")]
    updates = client.get_updates(None)
    assert [u["update_id"] for u in updates] == [4, 5] and fake.acked == []
    client.get_updates(5)  # only 4 was handled
    assert fake.acked == [4]
    assert client.get_updates(6) == [] and fake.acked == [4, 5]


def test_commands_answer_where_they_were_asked(conn, fake, client):
    add_thread(conn, "r", subject="Reply me")
    fake.queue = [{"id": 1, "type": "command", "name": "todo", "args": "", "message_id": 9}]
    fake.queue[0]["thread"] = 7
    turn(make_bot(conn, client), client)
    text, options = fake.sent[0]
    assert "Reply me" in text and options["thread"] == 7
    assert fake.commands == COMMANDS


def test_alert_buttons_act_and_edit_the_message(conn, fake, client):
    add_thread(conn, "t1", subject="A <b> & c", priority=5)
    assert notify.send_alerts(conn, Settings(), client, CHAT_ID, NOW) == 1
    text, options = fake.sent[0]
    done = options["buttons"][0][0]
    source = {"id": 1, "text": text, "format": "html", "buttons": options["buttons"]}
    tap = {"type": "button", "data": done["data"], "label": done["text"], "source": source}
    fake.queue = [{"id": 1, **tap}]
    bot = make_bot(conn, client)
    turn(bot, client)
    assert conn.execute("SELECT done FROM threads WHERE id = 't1'").fetchone()[0] == 1
    assert fake.edits == [(1, f"{text}\n\n✓ Done", {"format": "html", "buttons": []})]
    # replying to the alert: the assistant knows which mail it is about
    bot.llm = FakeLLM()
    fake.queue = [message(2, "what did they want?", reply_to=101)]
    turn(bot, client, 2)
    row = conn.execute("SELECT kind, history_json FROM chat_threads").fetchall()
    assert [r["kind"] for r in row] == ["alert"] and "what did they" in row[0]["history_json"]


def test_undo_of_one_close_keeps_the_other_buttons(conn, fake, client):
    for t in ("a", "b"):
        add_thread(conn, t, done=1, auto_closed_by="z", auto_closed_at=1)
    assert notify.send_closes(conn, Settings(), client, CHAT_ID, NOW) == 2
    text, options = fake.sent[0]
    first, second = options["buttons"]
    source = {"id": 1, "text": text, "format": "html", "buttons": options["buttons"]}
    fake.queue = [{"id": 1, "type": "button", "data": first[0]["data"], "source": source}]
    turn(make_bot(conn, client), client)
    assert fake.edits[0][2]["buttons"] == [second]


def test_a_stale_button_is_answered_with_a_message(conn, fake, client):
    source = {"id": 1, "text": "x", "format": "html", "buttons": []}
    fake.queue = [{"id": 1, "type": "button", "data": "a:d:999", "source": source}]
    turn(make_bot(conn, client), client)
    assert "no longer available" in fake.sent[0][0] and fake.edits == []


def test_ids_of_the_bot_used_before_never_match(conn, fake, client):
    old = make_bot(conn, client)
    old._record(old._new_thread(int(NOW.timestamp()))["id"], [55])
    llm = FakeLLM()
    fake.queue = [message(1, "hi", reply_to=55)]
    turn(make_bot(conn, client, llm), client)
    assert conn.execute("SELECT COUNT(*) FROM chat_threads").fetchone()[0] == 2
    client.send_message(CHAT_ID, "x", reply_to_message_id=55)
    assert not {"reply_to", "thread"} & fake.sent[-1][1].keys()


def test_other_events_are_passed_over_and_acknowledged(conn, fake, client, caplog):
    fake.queue = [
        {"id": 1, "type": "send_failed", "send_id": 3, "error": "gone"},
        {"id": 2, "type": "poll_answer"},
        message(3, ""),
    ]
    offset = turn(make_bot(conn, client), client)
    client.get_updates(offset)
    assert fake.acked == [1, 2, 3] and fake.sent == [] and "gone" in caplog.text


def test_a_queued_message_is_waited_for_then_left_to_the_hub(fake, client):
    fake.results = [{"status": "queued"}, {"status": "sending"}]
    assert client.send_message(CHAT_ID, "x") == [ID_BASE + 101]
    fake.results = [{"status": "queued"}] * 100
    assert client.send_message(CHAT_ID, "y") == []  # no error: a retry would send it twice
    assert len(fake.sent) == 2


def test_send_errors(fake, client):
    fake.results = [{"status": "failed", "error": "blocked"}]
    with pytest.raises(TelegramError, match="blocked"):
        client.send_message(CHAT_ID, "x")
    fake.results = [HubError("NETWORK_RETRYABLE", "away")]
    with pytest.raises(TelegramError) as ei:
        client.send_message(CHAT_ID, "x")
    assert ei.value.network
    fake.results = [HubError("NOT_FOUND", "no such message", 404)]
    assert client.send_message(CHAT_ID, "still sent", reply_to_message_id=ID_BASE + 4)


def test_config_and_connect(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TELEGRAM_HUB_DIR", str(tmp_path))
    for name in ("TELEGRAM_HUB_KEY", "TELEGRAM_HUB_URL"):
        monkeypatch.delenv(name, raising=False)
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'data_dir = "{tmp_path}"\n[telegram]\nhub_project = "mailmind"\n')
    assert load_settings(cfg, env={}).telegram_hub_project == "mailmind"
    assert main(["--config", str(cfg), "digest", "--send"]) == 1
    assert "telegram-hub project add mailmind" in capsys.readouterr().err
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "mailmind.key").write_text("thub_x\n")
    assert isinstance(HubTelegram.connect("mailmind")._hub, TelegramHub)
    cfg.write_text("[telegram]\nhub_project = 3\n")
    with pytest.raises(ValueError, match="hub_project"):
        load_settings(cfg, env={})
    assert load_settings(tmp_path / "none.toml", env={}).telegram_hub_project is None


def test_an_unpaired_hub_is_not_ready(fake, client):
    assert client.get_me() == {"username": "hub_bot"}
    fake.paired = False
    with pytest.raises(TelegramError, match="not paired"):
        client.get_me()


def test_events_are_read_as_the_durable_consumer(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        hub_module.TelegramHub, "connect", lambda *a, **k: seen.update(args=a, **k) or FakeHub()
    )
    HubTelegram.connect("mail")
    assert seen["args"] == ("mail", "mailmind")
