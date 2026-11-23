"""
Twitch OAuth tokens for the two accounts Garbis uses (v3):

  "bot"          Garbis's own account: reads/sends chat, moderates (it's a mod in the channel)
  "broadcaster"  the streamer: mods/VIPs, title/game, polls, raids, ads, stream events

tools/twitch_auth.py does the one-time login and writes data/twitch_tokens.json. After that,
`get_access_token(role)` hands out a valid token and renews it with the refresh token when needed,
so nobody has to log in again unless the scopes change.
"""
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Optional

import requests

from . import config

log = logging.getLogger(__name__)

ROLES = ("bot", "broadcaster")
TOKEN_URL = "https://id.twitch.tv/oauth2/token"
VALIDATE_URL = "https://id.twitch.tv/oauth2/validate"
REFRESH_MARGIN_S = 300          # renew this long before the token actually expires

_lock = threading.Lock()


class TwitchAuthError(Exception):
    pass


def scopes_for(role: str) -> tuple[str, ...]:
    return {"bot": config.TWITCH_BOT_SCOPES, "broadcaster": config.TWITCH_BROADCASTER_SCOPES}[role]


def load(path: Optional[Path] = None) -> dict:
    path = path or config.TWITCH_TOKENS_FILE
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def save(tokens: dict, path: Optional[Path] = None):
    """Write atomically, readable by this user only (these are passwords, basically)."""
    path = path or config.TWITCH_TOKENS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(tokens, f, indent=2)
    os.replace(tmp, path)


def _store(entry: dict, resp: dict) -> dict:
    entry.update(
        access_token=resp["access_token"],
        refresh_token=resp.get("refresh_token", entry.get("refresh_token", "")),
        scopes=resp.get("scope", entry.get("scopes", [])),
        expires_at=time.time() + int(resp.get("expires_in", 0)),
    )
    return entry


def exchange_code(code: str) -> dict:
    """Authorization code -> token response (access + refresh)."""
    r = requests.post(TOKEN_URL, data={
        "client_id": config.TWITCH_CLIENT_ID,
        "client_secret": config.TWITCH_CLIENT_SECRET,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": config.TWITCH_REDIRECT_URI,
    }, timeout=15)
    if not r.ok:
        raise TwitchAuthError(f"code exchange failed ({r.status_code}): {r.text}")
    return r.json()


def validate(access_token: str) -> Optional[dict]:
    """Twitch's view of a token (login, user_id, scopes, expires_in), or None if it's dead."""
    r = requests.get(VALIDATE_URL, headers={"Authorization": f"OAuth {access_token}"}, timeout=10)
    return r.json() if r.ok else None


def new_entry(resp: dict) -> dict:
    """Build a stored entry from a fresh code exchange (also records which account it is)."""
    info = validate(resp["access_token"])
    if not info:
        raise TwitchAuthError("Twitch rejected the token it just issued")
    return _store({"login": info["login"], "user_id": info["user_id"]}, resp)


def refresh(entry: dict) -> dict:
    r = requests.post(TOKEN_URL, data={
        "client_id": config.TWITCH_CLIENT_ID,
        "client_secret": config.TWITCH_CLIENT_SECRET,
        "grant_type": "refresh_token",
        "refresh_token": entry["refresh_token"],
    }, timeout=15)
    if not r.ok:
        # 400/401 here means the refresh token was revoked (password change, app disconnected...)
        raise TwitchAuthError(f"refresh failed ({r.status_code}): {r.text} -- run tools/twitch_auth.py again")
    return _store(entry, r.json())


def get_access_token(role: str, path: Optional[Path] = None, force_refresh: bool = False) -> str:
    """A usable access token for `role`, refreshed (and saved) if it's about to expire."""
    with _lock:
        tokens = load(path)
        entry = tokens.get(role)
        if not entry:
            raise TwitchAuthError(f"no {role} token yet -- run tools/twitch_auth.py {role}")
        if force_refresh or entry.get("expires_at", 0) - time.time() < REFRESH_MARGIN_S:
            refresh(entry)
            save(tokens, path)
            log.info("twitch: refreshed %s token (%s)", role, entry.get("login"))
        return entry["access_token"]


def get_user_id(role: str, path: Optional[Path] = None) -> str:
    entry = load(path).get(role) or {}
    return entry.get("user_id", "")
