"""Minimal Telegram Bot API client: long polling, HTML messages, 4096-char splitting."""

from __future__ import annotations

import html
from typing import Any, Protocol

import requests

API_URL = "https://api.telegram.org"
MAX_MESSAGE_CHARS = 4096


class TelegramError(RuntimeError):
    """A Bot API call failed. Messages never contain the bot token."""

    def __init__(self, message: str, *, network: bool = False) -> None:
        super().__init__(message)
        self.network = network


class Session(Protocol):
    def post(self, url: str, *, json: dict[str, Any], timeout: float) -> Any: ...


def escape(text: str) -> str:
    """Escape text for parse_mode=HTML."""
    return html.escape(text or "", quote=False)


def _safe_cut(text: str, limit: int) -> int:
    """Index <= limit to cut at without splitting an entity (&amp;) or a tag (<b>)."""
    cut = limit
    amp = text.rfind("&", 0, cut)
    if amp != -1 and ";" not in text[amp:cut]:
        cut = amp
    lt = text.rfind("<", 0, cut)
    if lt != -1 and ">" not in text[lt:cut]:
        cut = lt
    return cut or limit


def split_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Split HTML text into chunks of at most `limit` chars, preferring line boundaries."""
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            cut = _safe_cut(line, limit)
            space = line.rfind(" ", 0, cut)
            if space > limit // 2:
                cut = space + 1
            chunks.append(line[:cut])
            line = line[cut:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current or not chunks:
        chunks.append(current)
    return [c for c in chunks if c.strip()] or [""]


class TelegramClient:
    def __init__(self, token: str, session: Session | None = None, base_url: str = API_URL) -> None:
        self._token = token
        self._session: Session = session or requests.Session()
        self._base = base_url.rstrip("/")

    def call(self, method: str, payload: dict[str, Any], timeout: float = 15) -> Any:
        url = f"{self._base}/bot{self._token}/{method}"
        try:
            resp = self._session.post(url, json=payload, timeout=timeout)
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            # Do not chain: the exception text contains the URL, hence the token.
            raise TelegramError(f"{method} failed ({type(exc).__name__})", network=True) from None
        if not isinstance(data, dict) or not data.get("ok"):
            desc = data.get("description", "unknown error") if isinstance(data, dict) else ""
            raise TelegramError(f"{method} rejected: {desc}")
        return data.get("result")

    def get_me(self) -> dict[str, Any]:
        return self.call("getMe", {}) or {}

    def get_updates(self, offset: int | None = None, timeout: int = 25) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            payload["offset"] = offset
        return self.call("getUpdates", payload, timeout=timeout + 10) or []

    def send_message(
        self,
        chat_id: int | str,
        html_text: str,
        *,
        reply_to_message_id: int | None = None,
        message_thread_id: int | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> list[int]:
        """Send (split if long); returns the sent message ids, one per chunk.

        `reply_markup` (e.g. an inline keyboard) is attached to the last chunk only.
        """
        ids: list[int] = []
        chunks = split_message(html_text)
        for n, chunk in enumerate(chunks):
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": chunk,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            if reply_to_message_id is not None:
                payload["reply_parameters"] = {
                    "message_id": reply_to_message_id,
                    "allow_sending_without_reply": True,
                }
            if message_thread_id is not None:
                payload["message_thread_id"] = message_thread_id
            if reply_markup is not None and n == len(chunks) - 1:
                payload["reply_markup"] = reply_markup
            result = self.call("sendMessage", payload)
            if isinstance(result, dict) and isinstance(result.get("message_id"), int):
                ids.append(result["message_id"])
        return ids

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        self.call("answerCallbackQuery", payload)

    def edit_message_text(
        self,
        chat_id: int | str,
        message_id: int,
        html_text: str,
        *,
        reply_markup: dict | None = None,
    ) -> None:
        """Replace a message's text; without `reply_markup` its buttons are removed."""
        payload: dict = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": html_text[:MAX_MESSAGE_CHARS],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        self.call("editMessageText", payload)
