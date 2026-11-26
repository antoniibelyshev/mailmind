import sys
import types
from pathlib import Path

import pytest
from google.auth.exceptions import RefreshError

from mailmind import gmail


class FakeCreds:
    expired = True
    valid = False
    refresh_token = "r"

    def __init__(self, fail):
        self.fail = fail

    def refresh(self, request):
        if self.fail:
            raise RefreshError("invalid_grant")

    def to_json(self):
        return "{}"


def setup(monkeypatch, tmp_path, fail):
    token = tmp_path / "token.json"
    token.write_text("{}")
    cred = tmp_path / "credentials.json"
    cred.write_text("{}")
    monkeypatch.setattr(
        "google.oauth2.credentials.Credentials.from_authorized_user_file",
        lambda *a, **k: FakeCreds(fail),
    )
    ran = []
    new = types.SimpleNamespace(to_json=lambda: '{"new": 1}')
    flow = types.SimpleNamespace(run_local_server=lambda port: ran.append(port) or new)
    mod = types.ModuleType("google_auth_oauthlib.flow")
    mod.InstalledAppFlow = types.SimpleNamespace(from_client_secrets_file=lambda *a: flow)
    monkeypatch.setitem(sys.modules, "google_auth_oauthlib.flow", mod)
    return Path(cred), token, ran


def test_revoked_token_falls_back_to_browser_flow(monkeypatch, tmp_path):
    cred, token, ran = setup(monkeypatch, tmp_path, fail=True)
    gmail.load_credentials(cred, token, interactive=True)
    assert ran == [0]
    assert token.read_text() == '{"new": 1}'


def test_revoked_token_non_interactive_still_raises(monkeypatch, tmp_path):
    cred, token, ran = setup(monkeypatch, tmp_path, fail=True)
    with pytest.raises(RefreshError):
        gmail.load_credentials(cred, token, interactive=False)
    assert ran == []


def test_good_refresh_skips_browser(monkeypatch, tmp_path):
    cred, token, ran = setup(monkeypatch, tmp_path, fail=False)
    gmail.load_credentials(cred, token, interactive=True)
    assert ran == []
