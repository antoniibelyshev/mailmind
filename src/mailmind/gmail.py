"""Gmail access behind a small interface (tests use a fake; production uses REST)."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Protocol

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
API = "https://gmail.googleapis.com/gmail/v1/users/me"
RETRY_STATUSES = {429, 500, 502, 503, 504}


class HistoryExpired(Exception):
    """The stored history id is too old for users.history.list (HTTP 404)."""


class GmailClient(Protocol):
    def profile_history_id(self) -> str: ...

    def list_message_ids(self, query: str) -> Iterator[str]: ...

    def get_message(self, message_id: str) -> dict | None:
        """Full message resource, or None if it no longer exists."""

    def list_history(
        self, start_history_id: str
    ) -> tuple[set[str], set[str], str, dict[str, dict[str, bool]]]:
        """Return (added_ids, deleted_ids, latest_history_id, label_changes); raise
        HistoryExpired on 404. `label_changes` covers messages whose labels alone changed:
        id -> {label: whether the message has it now}."""


class AuthError(Exception):
    pass


def load_credentials(
    credentials_path: Path, token_path: Path, interactive: bool, choose_account: bool = False
):
    """Load cached token (refreshing it), or run the installed-app flow if `interactive`.

    `choose_account` makes Google ask which account to use, even with one signed in."""
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = None
    if token_path.is_file():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
    if creds and creds.valid:
        return creds
    refreshed = False
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            refreshed = True
        except RefreshError:
            if not interactive:
                raise
    if refreshed:
        pass
    elif interactive:
        from google_auth_oauthlib.flow import InstalledAppFlow

        if not credentials_path.is_file():
            raise AuthError(f"credentials file not found: {credentials_path}")
        flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
        extra = {"prompt": "select_account consent"} if choose_account else {}
        creds = flow.run_local_server(port=0, **extra)
    else:
        raise AuthError("not authorized; run `mailmind auth` first")
    save_token(token_path, creds.to_json())
    return creds


def save_token(token_path: Path, content: str) -> None:
    token_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(content)
    os.chmod(token_path, 0o600)


class RestGmailClient:
    """Read-only Gmail REST client with retry/backoff on 429 and 5xx."""

    def __init__(self, session, sleep: Callable[[float], None] = time.sleep, retries: int = 5):
        self._session = session
        self._sleep = sleep
        self._retries = retries

    @classmethod
    def from_credentials(cls, creds) -> RestGmailClient:
        from google.auth.transport.requests import AuthorizedSession

        return cls(AuthorizedSession(creds))

    def _get(self, path: str, params: dict | None = None):
        for attempt in range(self._retries + 1):
            resp = self._session.get(f"{API}/{path}", params=params, timeout=30)
            if resp.status_code in RETRY_STATUSES and attempt < self._retries:
                self._sleep(min(2**attempt, 32))
                continue
            return resp
        raise AssertionError("unreachable")

    def _json(self, path: str, params: dict | None = None) -> dict:
        resp = self._get(path, params)
        resp.raise_for_status()
        return resp.json()

    def profile_history_id(self) -> str:
        return str(self._json("profile")["historyId"])

    def profile_email(self) -> str:
        return str(self._json("profile")["emailAddress"])

    def _pages(self, path: str, params: dict) -> Iterator[dict]:
        params = dict(params)
        while True:
            data = self._json(path, params)
            yield data
            token = data.get("nextPageToken")
            if not token:
                return
            params["pageToken"] = token

    def list_message_ids(self, query: str) -> Iterator[str]:
        for page in self._pages("messages", {"q": query, "maxResults": 500}):
            for m in page.get("messages", []):
                yield m["id"]

    def get_message(self, message_id: str) -> dict | None:
        resp = self._get(f"messages/{message_id}", {"format": "full"})
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

    def list_history(
        self, start_history_id: str
    ) -> tuple[set[str], set[str], str, dict[str, dict[str, bool]]]:
        added: set[str] = set()
        labels: dict[str, dict[str, bool]] = {}
        deleted: set[str] = set()
        latest = start_history_id
        params = {
            "startHistoryId": start_history_id,
            "maxResults": 500,
            "historyTypes": ["messageAdded", "messageDeleted", "labelAdded", "labelRemoved"],
        }
        params_iter = dict(params)
        while True:
            resp = self._get("history", params_iter)
            if resp.status_code == 404:
                raise HistoryExpired(start_history_id)
            resp.raise_for_status()
            data = resp.json()
            latest = str(data.get("historyId", latest))
            for rec in data.get("history", []):
                for item in rec.get("messagesAdded", []):
                    added.add(item["message"]["id"])
                for key, present in (("labelsAdded", True), ("labelsRemoved", False)):
                    for item in rec.get(key, []):
                        delta = labels.setdefault(item["message"]["id"], {})
                        delta.update(dict.fromkeys(item.get("labelIds", []), present))
                for item in rec.get("messagesDeleted", []):
                    deleted.add(item["message"]["id"])
            token = data.get("nextPageToken")
            if not token:
                break
            params_iter["pageToken"] = token
        label_only = {m: d for m, d in labels.items() if m not in added | deleted}
        return added - deleted, deleted, latest, label_only


def try_client(settings) -> RestGmailClient | None:
    """A Gmail client from cached credentials (never interactive), or None if unavailable."""
    try:
        creds = load_credentials(settings.credentials_file, settings.token_path, interactive=False)
        return RestGmailClient.from_credentials(creds)
    except Exception:  # missing/invalid token, refresh failure, missing google libs
        return None
