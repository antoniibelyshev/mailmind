"""Python client for telegram-hub. One file, standard library only: copy it into your project.

    hub = TelegramHub.connect("mailmind", consumer="mailmind")
    hub.send("3 new mails", buttons=[[{"text": "Done", "data": "done:17"}]], context="mail:17")
    for event in hub.listen():
        if event["type"] == "button":
            ...
"""
from __future__ import annotations

import http.client
import json
import os
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

DEFAULT_PORT = 47821


class HubError(Exception):
    """The hub refused a request, or could not be reached (`code` "NETWORK_RETRYABLE")."""

    def __init__(self, code: str, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def state_dir() -> Path:
    return Path(os.environ.get("TELEGRAM_HUB_DIR") or Path.home() / ".telegram-hub")


class TelegramHub:
    def __init__(self, url: str, key: str, consumer: str | None = None, *, edits: bool = False, retry_seconds: float = 30) -> None:
        self._url = urlsplit(url)
        self._key = key
        self._retry = retry_seconds
        self._consumer = json.dumps({"name": consumer, "kind": "durable", "edits": edits}) if consumer else None

    @classmethod
    def connect(cls, project: str | None = None, consumer: str | None = None, **options: Any) -> TelegramHub:
        """Finds the hub and the project's key on this machine, or from TELEGRAM_HUB_URL and TELEGRAM_HUB_KEY."""
        url = os.environ.get("TELEGRAM_HUB_URL")
        if not url:
            try:
                port = json.loads((state_dir() / "config.json").read_text()).get("port", DEFAULT_PORT)
            except FileNotFoundError:
                port = DEFAULT_PORT
            url = f"http://127.0.0.1:{port}"
        key = os.environ.get("TELEGRAM_HUB_KEY")
        if not key:
            project = project or os.environ.get("TELEGRAM_HUB_PROJECT")
            if not project:
                raise HubError("INVALID_CONFIG", "pass a project, or set TELEGRAM_HUB_PROJECT")
            try:
                key = (state_dir() / "keys" / f"{Path(project).name}.key").read_text().strip()
            except FileNotFoundError:
                raise HubError("NOT_FOUND", f"no key for project {project!r}; run: telegram-hub project add {project}") from None
        return cls(url, key, consumer, **options)

    def _request(self, method: str, path: str, body: bytes | None = None, *, timeout: float = 60, raw: bool = False) -> Any:
        headers = {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"}
        if self._consumer:
            headers["X-Hub-Consumer"] = self._consumer
        until = time.monotonic() + self._retry
        delay = 0.25
        while True:
            # http.client on purpose: urllib would send a localhost request through a configured proxy.
            conn = (http.client.HTTPSConnection if self._url.scheme == "https" else http.client.HTTPConnection)(self._url.hostname or "127.0.0.1", self._url.port, timeout=timeout)
            try:
                conn.request(method, f"/v1/{path}", body, headers)
                response = conn.getresponse()
                data = response.read()
                break
            except (OSError, http.client.HTTPException) as error:
                if time.monotonic() >= until:
                    raise HubError("NETWORK_RETRYABLE", "the telegram-hub service cannot be reached") from error
                time.sleep(delay)
                delay = min(delay * 2, 5)
            finally:
                conn.close()
        if response.status == 200:
            return data if raw else json.loads(data)
        try:
            error = json.loads(data)["error"]
        except (ValueError, KeyError):
            error = {"code": "INTERNAL", "message": f"the hub answered {response.status}"}
        raise HubError(error["code"], error["message"], response.status)

    def _json(self, method: str, path: str, value: dict[str, Any], **kwargs: Any) -> Any:
        return self._request(method, path, json.dumps({k: v for k, v in value.items() if v is not None}).encode(), **kwargs)

    # Every send carries an idempotency key, so a retry after a lost answer never sends twice. A result with status
    # "queued" is a promise: the hub sends it later, and reports a final failure as a "send_failed" event.

    def send(self, text: str, **options: Any) -> dict[str, Any]:
        """Options: format (markdown, html, plain), buttons, once, context, thread, reply_to, silent, force_reply,
        expires_in, wait, idempotency_key."""
        return self._json("POST", "messages", {"idempotency_key": str(uuid.uuid4()), **options, "text": text})

    def send_file(self, path: str | os.PathLike[str], **options: Any) -> dict[str, Any]:
        """Options: as send, plus name, caption and kind (photo, document)."""
        file = Path(path)
        value = {"idempotency_key": str(uuid.uuid4()), "name": file.name, **options}
        return self._request("POST", f"files?options={quote(json.dumps(value))}", file.read_bytes(), timeout=180)

    def poll(self, question: str, options: list[str], **more: Any) -> dict[str, Any]:
        return self._json("POST", "polls", {"idempotency_key": str(uuid.uuid4()), **more, "question": question, "options": options})

    def close_poll(self, message_id: int) -> None:
        self._json("POST", f"polls/{message_id}/close", {})

    def edit(self, message_id: int, text: str | None = None, *, format: str | None = None, buttons: list[Any] | None = None) -> dict[str, Any]:
        """Buttons left out stay; an empty list removes them."""
        return self._json("PATCH", f"messages/{message_id}", {"text": text, "format": format, "buttons": buttons})

    def delete(self, message_id: int) -> dict[str, Any]:
        return self._request("DELETE", f"messages/{message_id}")

    def get(self, message_id: int) -> dict[str, Any]:
        return self._request("GET", f"messages/{message_id}")

    def typing(self) -> None:
        self._json("POST", "typing", {})

    def project(self) -> dict[str, Any]:
        """The project's name and settings, the bot's name, and whether the owner is paired."""
        return self._request("GET", "project")

    def set_commands(self, commands: dict[str, str]) -> None:
        """{"digest": "send the digest now", ...}"""
        self._json("PUT", "commands", {"commands": [{"command": k, "description": v} for k, v in commands.items()]})

    def file(self, file_id: int) -> bytes:
        return self._request("GET", f"files/{file_id}", timeout=180, raw=True)

    def events(self, wait: int = 25) -> list[dict[str, Any]]:
        """The next events, waiting up to `wait` seconds for the first. Acknowledge them once they are handled."""
        return self._request("GET", f"events?wait={wait}", timeout=wait + 20)["events"]

    def ack(self, *event_ids: int) -> int:
        return self._json("POST", "events/ack", {"ids": list(event_ids)})["acked"]

    def listen(self, stop: Callable[[], bool] = lambda: False) -> Iterator[dict[str, Any]]:
        """Yields events for ever. Each is acknowledged when you ask for the next one, so an exception in your loop
        leaves it unhandled and it comes back after a minute."""
        while not stop():
            try:
                batch = self.events()
            except HubError as error:
                if error.code != "NETWORK_RETRYABLE":
                    raise
                time.sleep(5)
                continue
            for event in batch:
                yield event
                try:
                    self.ack(event["id"])
                except HubError as error:
                    # The hub is away: this event comes again, like after an exception in your loop.
                    if error.code != "NETWORK_RETRYABLE":
                        raise
                if stop():
                    return
