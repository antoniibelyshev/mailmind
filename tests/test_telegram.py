import pytest
import requests

from mailmind.telegram import (
    MAX_MESSAGE_CHARS,
    TelegramClient,
    TelegramError,
    escape,
    split_message,
)


class FakeResponse:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class FakeSession:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, *, json, timeout):
        self.calls.append((url, json, timeout))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return FakeResponse(r)


def test_escape_html():
    assert escape("a <b> & c") == "a &lt;b&gt; &amp; c"
    assert escape('it\'s "q"') == 'it\'s "q"'


def test_split_short_and_line_boundaries():
    assert split_message("hello") == ["hello"]
    text = "\n".join(["x" * 30] * 10)
    chunks = split_message(text, limit=100)
    assert all(len(c) <= 100 for c in chunks)
    assert "\n".join(chunks) == text  # only whole lines, nothing lost


def test_split_long_line_never_cuts_entity_or_tag():
    text = "&amp;" * 2000 + "<b>x</b>" * 500
    chunks = split_message(text, limit=MAX_MESSAGE_CHARS)
    assert len(chunks) > 1 and all(len(c) <= MAX_MESSAGE_CHARS for c in chunks)
    assert "".join(chunks) == text
    for c in chunks:
        assert c.count("&") == c.count(";") and c.count("<") == c.count(">")


def test_send_message_uses_html_and_splits():
    s = FakeSession({"ok": True, "result": {}}, {"ok": True, "result": {}})
    TelegramClient("TOKEN", s).send_message(42, "a" * 5000)
    assert len(s.calls) == 2
    url, payload, _ = s.calls[0]
    assert url.endswith("/botTOKEN/sendMessage")
    assert payload["parse_mode"] == "HTML" and payload["chat_id"] == 42
    assert all(len(c[1]["text"]) <= 4096 for c in s.calls)


def test_get_updates_offset_and_timeout():
    s = FakeSession({"ok": True, "result": [{"update_id": 1}]})
    out = TelegramClient("T", s).get_updates(offset=7, timeout=20)
    assert out == [{"update_id": 1}]
    _, payload, http_timeout = s.calls[0]
    assert payload["offset"] == 7 and payload["timeout"] == 20 and http_timeout > 20


def test_errors_never_leak_token():
    s = FakeSession(requests.ConnectionError("https://api.telegram.org/botSECRET/getUpdates"))
    with pytest.raises(TelegramError) as ei:
        TelegramClient("SECRET", s).get_updates()
    assert "SECRET" not in str(ei.value) and ei.value.network
    assert ei.value.__cause__ is None and ei.value.__suppress_context__
    s = FakeSession({"ok": False, "description": "Forbidden"})
    with pytest.raises(TelegramError, match="Forbidden"):
        TelegramClient("SECRET", s).send_message(1, "x")


def test_send_message_returns_ids_and_replies_in_topic():
    s = FakeSession(
        {"ok": True, "result": {"message_id": 7}}, {"ok": True, "result": {"message_id": 8}}
    )
    ids = TelegramClient("T", s).send_message(
        42, "a" * 5000, reply_to_message_id=3, message_thread_id=9
    )
    assert ids == [7, 8]
    for _, payload, _ in s.calls:
        assert payload["reply_parameters"] == {"message_id": 3, "allow_sending_without_reply": True}
        assert payload["message_thread_id"] == 9
    s = FakeSession({"ok": True, "result": {"message_id": 1}})
    TelegramClient("T", s).send_message(42, "x")
    assert "reply_parameters" not in s.calls[0][1] and "message_thread_id" not in s.calls[0][1]


def test_reply_markup_goes_on_last_chunk_only():
    s = FakeSession(*[{"ok": True, "result": {"message_id": 1}}] * 3)
    kb = {"inline_keyboard": [[{"text": "x", "callback_data": "y"}]]}
    TelegramClient("T", s).send_message(1, "a\n" * 3000, reply_markup=kb)
    payloads = [c[1] for c in s.calls]
    assert len(payloads) > 1
    assert all("reply_markup" not in p for p in payloads[:-1])
    assert payloads[-1]["reply_markup"] == kb


def test_get_updates_requests_callback_queries():
    s = FakeSession({"ok": True, "result": []})
    TelegramClient("T", s).get_updates()
    assert "callback_query" in s.calls[0][1]["allowed_updates"]
