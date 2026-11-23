import os
import time

import pytest

from garbis_server import twitch_tokens as tt


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, str(body)
        self.ok = status < 400

    def json(self):
        return self._body


@pytest.fixture
def path(tmp_path):
    return tmp_path / "twitch_tokens.json"


def test_save_is_private_and_roundtrips(path):
    tt.save({"bot": {"access_token": "a"}}, path)
    assert tt.load(path) == {"bot": {"access_token": "a"}}
    assert os.stat(path).st_mode & 0o077 == 0


def test_load_missing_file_is_empty(path):
    assert tt.load(path) == {}


def test_valid_token_is_not_refreshed(path, monkeypatch):
    tt.save({"bot": {"access_token": "a", "refresh_token": "r", "expires_at": time.time() + 3600}}, path)
    monkeypatch.setattr(tt.requests, "post", lambda *a, **k: pytest.fail("should not refresh"))
    assert tt.get_access_token("bot", path) == "a"


def test_expiring_token_is_refreshed_and_saved(path, monkeypatch):
    tt.save({"bot": {"access_token": "old", "refresh_token": "r1", "expires_at": time.time() + 10,
                     "login": "garbisbot"}}, path)
    sent = {}

    def post(url, data, timeout):
        sent.update(data)
        return _Resp(200, {"access_token": "new", "refresh_token": "r2", "expires_in": 14000,
                           "scope": ["user:write:chat"]})

    monkeypatch.setattr(tt.requests, "post", post)
    assert tt.get_access_token("bot", path) == "new"
    assert sent["grant_type"] == "refresh_token" and sent["refresh_token"] == "r1"
    saved = tt.load(path)["bot"]
    assert saved["refresh_token"] == "r2" and saved["login"] == "garbisbot"
    assert saved["expires_at"] > time.time() + 13000


def test_revoked_refresh_token_raises(path, monkeypatch):
    tt.save({"bot": {"access_token": "old", "refresh_token": "r1", "expires_at": 0}}, path)
    monkeypatch.setattr(tt.requests, "post", lambda *a, **k: _Resp(400, {"message": "Invalid refresh token"}))
    with pytest.raises(tt.TwitchAuthError, match="twitch_auth.py"):
        tt.get_access_token("bot", path)


def test_missing_role_raises(path):
    with pytest.raises(tt.TwitchAuthError, match="twitch_auth.py broadcaster"):
        tt.get_access_token("broadcaster", path)
