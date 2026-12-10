"""
Twitch for Garbis (v3): the Helix API with the two accounts from twitch_tokens.py, plus reading chat.

  Twitch        plain (blocking) Helix calls -- run them with asyncio.to_thread.
                Picks the right account per call and retries once with a renewed token on a 401.
  ChatReader    keeps a live EventSub WebSocket open as the bot: remembers recent chat messages and
                reports follows, subs, gift subs, raids and cheers.

Which account does what:
  bot          sends chat (shows up as Garbis), reads chat, moderates
  broadcaster  clips, title/game, polls, raids, ads (things only the channel owner can do)
"""
import asyncio
import json
import logging
import time
from collections import deque
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable, Optional

import requests

from . import config
from . import twitch_tokens as tt
from . import wordfilter

log = logging.getLogger(__name__)

HELIX = "https://api.twitch.tv/helix"
EVENTSUB_WS = "wss://eventsub.wss.twitch.tv/ws"
CHAT_MAX_CHARS = 500            # Twitch's limit per chat message
TRUSTED_BADGES = {"broadcaster", "moderator", "vip", "staff", "admin", "global_mod"}


class TwitchError(Exception):
    pass


class Twitch:
    def __init__(self, tokens_path: Optional[Path] = None, http=None):
        self.tokens_path = tokens_path
        self.http = http or requests

    # ---- accounts ----
    def user_id(self, role: str) -> str:
        uid = tt.get_user_id(role, self.tokens_path)
        if role == "broadcaster" and not uid:
            uid = config.TWITCH_BROADCASTER_ID
        return uid

    def login(self, role: str) -> str:
        """The account's Twitch name, as saved by tools/twitch_auth.py ("" if unknown)."""
        return (tt.load(self.tokens_path).get(role) or {}).get("login", "")

    def ready(self, role: str) -> bool:
        return bool(config.TWITCH_CLIENT_ID and self.user_id(role) and tt.load(self.tokens_path).get(role))

    # ---- raw call ----
    def request(self, role: str, method: str, path: str, **kw):
        """One Helix call as `role`. A 401 (token died early) gets one retry with a fresh token."""
        for attempt in (0, 1):
            token = tt.get_access_token(role, self.tokens_path, force_refresh=attempt == 1)
            r = self.http.request(method, HELIX + path, headers={
                "Client-ID": config.TWITCH_CLIENT_ID,
                "Authorization": f"Bearer {token}",
            }, timeout=10, **kw)
            if r.status_code != 401:
                return r
            log.info("twitch: 401 on %s %s as %s, renewing token", method, path, role)
        return r

    # ---- features ----
    def create_clip(self) -> str:
        """Clips the last ~30 s of the stream. Returns the clip id (the clip takes a few seconds to exist)."""
        r = self.request("broadcaster", "POST", "/clips", params={"broadcaster_id": self.user_id("broadcaster")})
        data = r.json().get("data") if r.ok else None
        if not data:
            raise TwitchError(f"clip failed ({r.status_code}): {r.text}")   # 404 = not live
        return data[0]["id"]

    def clip_exists(self, clip_id: str) -> bool:
        r = self.request("broadcaster", "GET", "/clips", params={"id": clip_id})
        return r.ok and bool(r.json().get("data"))

    def send_chat(self, text: str, reply_to: str = "") -> bool:
        """Posts `text` in the channel's chat as Garbis's bot account. `reply_to`: a chat message id, to post
        it as a threaded reply to that message ("Replying to @name")."""
        text = " ".join(text.split())[:CHAT_MAX_CHARS]
        if not text:
            return False
        body = {"broadcaster_id": self.user_id("broadcaster"), "sender_id": self.user_id("bot"), "message": text}
        if reply_to:
            body["reply_parent_message_id"] = reply_to
        r = self.request("bot", "POST", "/chat/messages", json=body)
        result = (r.json().get("data") or [{}])[0] if r.ok else {}
        if not result.get("is_sent"):
            reason = (result.get("drop_reason") or {}).get("message") or r.text
            log.warning("chat: message not sent (%s): %s", r.status_code, reason)
            return False
        log.info("chat: sent: %s", text)
        return True

    def channel_info(self) -> dict:
        """{"title": ..., "game_name": ..., "game_id": ...} of the channel right now."""
        r = self.request("broadcaster", "GET", "/channels", params={"broadcaster_id": self.user_id("broadcaster")})
        data = r.json().get("data") if r.ok else None
        if not data:
            raise TwitchError(f"channel info failed ({r.status_code}): {r.text}")
        return data[0]

    def find_game(self, query: str) -> Optional[dict]:
        """The category for what you said ("elden ring" -> {"id", "name": "Elden Ring"}), or None.
        An exact name wins (ignoring case and punctuation); otherwise the closest-sounding name, so whisper's
        "eldon ring" gets ELDEN RING and not "Elden Ring Demake" (Twitch's top result for it)."""
        r = self.request("broadcaster", "GET", "/search/categories", params={"query": query, "first": 10})
        found = (r.json().get("data") or []) if r.ok else []
        if not found:
            return None
        key = lambda s: "".join(c for c in s.lower() if c.isalnum())    # noqa: E731
        exact = next((g for g in found if key(g["name"]) == key(query)), None)
        if exact:
            return exact
        # closest name wins; ties keep Twitch's order (index tiebreak)
        return max(enumerate(found), key=lambda ig: (round(SequenceMatcher(None, key(ig[1]["name"]), key(query))
                                                           .ratio(), 2), -ig[0]))[1]

    def update_channel(self, title: Optional[str] = None, game_id: Optional[str] = None) -> bool:
        body = {k: v for k, v in (("title", title), ("game_id", game_id)) if v is not None}
        r = self.request("broadcaster", "PATCH", "/channels",
                         params={"broadcaster_id": self.user_id("broadcaster")}, json=body)
        if r.status_code in (200, 204):
            log.info("channel: updated %s", body)
            return True
        log.warning("channel: update failed (%s): %s", r.status_code, r.text)
        return False

    def ban(self, user_id: str, reason: str = "") -> bool:
        """Permanent ban as the bot (must be a mod). Twitch also clears their messages from chat."""
        r = self.request("bot", "POST", "/moderation/bans", params={
            "broadcaster_id": self.user_id("broadcaster"), "moderator_id": self.user_id("bot"),
        }, json={"data": {"user_id": user_id, "reason": reason[:500]}})
        if r.ok or (r.status_code == 400 and "already banned" in r.text.lower()):
            log.info("mod: banned %s (%s)", user_id, reason)
            return True
        log.warning("mod: ban of %s failed (%s): %s", user_id, r.status_code, r.text)
        return False

    def unban(self, user_id: str) -> bool:
        r = self.request("bot", "DELETE", "/moderation/bans", params={
            "broadcaster_id": self.user_id("broadcaster"), "moderator_id": self.user_id("bot"), "user_id": user_id,
        })
        if r.status_code in (200, 204):
            log.info("mod: unbanned %s", user_id)
            return True
        log.warning("mod: unban of %s failed (%s): %s", user_id, r.status_code, r.text)
        return False

    def subscribe(self, event_type: str, condition: dict, session_id: str, role: str = "bot", version: str = "1"):
        r = self.request(role, "POST", "/eventsub/subscriptions", json={
            "type": event_type, "version": version, "condition": condition,
            "transport": {"method": "websocket", "session_id": session_id},
        })
        if r.status_code not in (200, 202):
            raise TwitchError(f"subscribe {event_type} failed ({r.status_code}): {r.text}")


@dataclass
class ChatMessage:
    user_id: str
    login: str
    name: str            # display name
    text: str
    at: float            # time.time()
    mine: bool = False   # sent by the streamer's own account
    trusted: bool = False   # broadcaster, mod, VIP or staff: never flagged by moderation.py
    id: str = ""         # Twitch's message id (for threaded replies)


@dataclass
class StreamEvent:
    """Something to thank someone for. `name` is the raw display name ("" = anonymous)."""
    kind: str            # follow | sub | resub | gift | community_gift | raid | bits
    name: str
    user_id: str = ""
    amount: int = 0      # months (resub), subs (community_gift), viewers (raid), bits
    tier: str = ""       # "Prime", "Tier 1", "Tier 2", "Tier 3"
    recipient: str = ""  # gift: who got the sub
    at: float = 0.0


def _tier(info: dict) -> str:
    if info.get("is_prime"):
        return "Prime"
    return {"1000": "Tier 1", "2000": "Tier 2", "3000": "Tier 3"}.get(str(info.get("sub_tier")), "")


def parse_notification(ev: dict) -> Optional[StreamEvent]:
    """channel.chat.notification -> StreamEvent (subs, gifts, raids), or None for the ones we skip."""
    kind = ev.get("notice_type", "")
    name = "" if ev.get("chatter_is_anonymous") else ev.get("chatter_user_name", "")
    uid = ev.get("chatter_user_id", "")
    now = time.time()
    if kind == "sub":
        return StreamEvent("sub", name, uid, tier=_tier(ev.get("sub") or {}), at=now)
    if kind == "resub":
        info = ev.get("resub") or {}
        return StreamEvent("resub", name, uid, amount=int(info.get("cumulative_months") or 0), tier=_tier(info), at=now)
    if kind in ("gift_paid_upgrade", "prime_paid_upgrade"):
        return StreamEvent("sub", name, uid, at=now)          # kept their gifted/Prime sub going
    if kind == "sub_gift":
        info = ev.get("sub_gift") or {}
        if info.get("community_gift_id"):
            return None                                         # part of a community gift, thanked once there
        return StreamEvent("gift", name, uid, tier=_tier(info), recipient=info.get("recipient_user_name", ""), at=now)
    if kind == "community_sub_gift":
        info = ev.get("community_sub_gift") or {}
        return StreamEvent("community_gift", name, uid, amount=int(info.get("total") or 0), tier=_tier(info), at=now)
    if kind == "raid":
        info = ev.get("raid") or {}
        return StreamEvent("raid", info.get("user_name") or name, info.get("user_id") or uid,
                           amount=int(info.get("viewer_count") or 0), at=now)
    return None                                                 # announcements, shared-chat copies, etc.


class ChatReader:
    """
    Reads chat and stream events as the bot over one EventSub WebSocket, reconnecting forever.
      recent      the last chat messages (offensive ones are left out, see wordfilter.py)
      on_event    called with a StreamEvent for follows, subs, gift subs, raids and cheers
      on_any      called with EVERY chat message, filtered ones included (moderation.py)
      on_message  called with each clean chat message (viewers.py: "@garbis ...")
    """

    def __init__(self, twitch: Twitch, on_message: Optional[Callable[[ChatMessage], None]] = None,
                 on_event: Optional[Callable[[StreamEvent], None]] = None,
                 size: int = 200, url: str = EVENTSUB_WS):
        self.twitch = twitch
        self.on_message = on_message
        self.on_event = on_event
        self.on_any: Optional[Callable[[ChatMessage], None]] = None
        self.recent: deque[ChatMessage] = deque(maxlen=size)
        self.hidden: deque[float] = deque(maxlen=size)   # when filtered messages came in
        self.url = url
        self.connected = False
        self._seen: deque[str] = deque(maxlen=500)      # Twitch may deliver a message twice
        self._followers: set[str] = set()               # thanked once per server run (unfollow/refollow spam)

    def since(self, seconds: float) -> list[ChatMessage]:
        cutoff = time.time() - seconds
        return [m for m in self.recent if m.at >= cutoff]

    def hidden_since(self, seconds: float) -> int:
        cutoff = time.time() - seconds
        return sum(1 for t in self.hidden if t >= cutoff)

    async def run(self):
        import websockets
        delay = 1
        url, resubscribe = self.url, True
        while True:
            try:
                async with websockets.connect(url, max_size=2**20) as ws:
                    url, resubscribe = await self._session(ws, resubscribe)
                    delay = 1
                    continue                              # Twitch asked us to move to a new URL
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("chat: connection problem (%s), retrying in %ds", e, delay)
            finally:
                self.connected = False
            url, resubscribe = self.url, True
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    async def _subscribe_all(self, session_id: str):
        me, bot = self.twitch.user_id("broadcaster"), self.twitch.user_id("bot")
        chat = {"broadcaster_user_id": me, "user_id": bot}
        await asyncio.to_thread(self.twitch.subscribe, "channel.chat.message", chat, session_id)
        extras = [
            ("channel.chat.notification", chat, "1"),                                         # subs, gifts, raids
            ("channel.follow", {"broadcaster_user_id": me, "moderator_user_id": bot}, "2"),   # bot must be a mod
        ]
        for event_type, condition, version in extras:
            try:
                await asyncio.to_thread(self.twitch.subscribe, event_type, condition, session_id, "bot", version)
            except Exception as e:                       # chat still works without it
                log.warning("chat: no %s events: %s", event_type, e)

    async def _session(self, ws, subscribe: bool) -> tuple[str, bool]:
        """Handles one connection. Returns (reconnect_url, resubscribe) when Twitch asks us to move."""
        timeout = 30.0
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout + 10)    # keepalives arrive at least this often
            msg = json.loads(raw)
            meta = msg.get("metadata", {})
            kind = meta.get("message_type")
            payload = msg.get("payload", {})
            if kind == "session_welcome":
                session = payload["session"]
                timeout = float(session.get("keepalive_timeout_seconds") or 30)
                if subscribe:
                    await self._subscribe_all(session["id"])
                self.connected = True
                log.info("chat: connected, reading chat and stream events")
            elif kind == "session_reconnect":
                return payload["session"]["reconnect_url"], False   # subscriptions carry over
            elif kind == "notification":
                self.dispatch(meta.get("subscription_type", "channel.chat.message"),
                              payload.get("event", {}), meta.get("message_id", ""))
            elif kind == "revocation":
                log.warning("chat: Twitch revoked a subscription: %s", payload.get("subscription", {}))
                raise TwitchError("subscription revoked")

    def dispatch(self, sub_type: str, event: dict, message_id: str = ""):
        if message_id:
            if message_id in self._seen:
                return
            self._seen.append(message_id)
        if sub_type == "channel.chat.message":
            self.handle(event)
        elif sub_type == "channel.chat.notification":
            self._emit(parse_notification(event))
        elif sub_type == "channel.follow":
            uid = event.get("user_id", "")
            if uid and uid not in self._followers:
                self._followers.add(uid)
                self._emit(StreamEvent("follow", event.get("user_name", ""), uid, at=time.time()))

    def handle(self, event: dict, message_id: str = ""):
        """One channel.chat.message event."""
        if message_id:
            if message_id in self._seen:
                return
            self._seen.append(message_id)
        if event.get("chatter_user_id") == self.twitch.user_id("bot"):
            return                                       # Garbis's own messages
        m = ChatMessage(
            user_id=event.get("chatter_user_id", ""),
            login=event.get("chatter_user_login", ""),
            name=event.get("chatter_user_name", ""),
            text=(event.get("message") or {}).get("text", ""),
            at=time.time(),
            mine=event.get("chatter_user_id") == self.twitch.user_id("broadcaster"),
            id=event.get("message_id", ""),
        )
        badges = {b.get("set_id") for b in event.get("badges") or []}
        m.trusted = m.mine or bool(badges & TRUSTED_BADGES)
        if self.on_any:
            try:
                self.on_any(m)
            except Exception:
                log.exception("chat: on_any failed")
        bits = int((event.get("cheer") or {}).get("bits") or 0)
        if bits:
            self._emit(StreamEvent("bits", m.name, m.user_id, amount=bits, at=m.at))
        if not wordfilter.is_clean(m.text):
            self.hidden.append(m.at)
            log.info("chat: <%s> (filtered)", m.name)
            return
        self.recent.append(m)
        log.info("chat: <%s> %s", m.name, m.text)
        if self.on_message:
            try:
                self.on_message(m)
            except Exception:
                log.exception("chat: on_message failed")

    def _emit(self, ev: Optional[StreamEvent]):
        if ev is None or not self.on_event:
            return
        log.info("twitch event: %s %s %s", ev.kind, ev.name or "(anonymous)", ev.amount or "")
        try:
            self.on_event(ev)
        except Exception:
            log.exception("chat: on_event failed")
