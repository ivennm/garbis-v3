"""
Viewers talking to Garbis from Twitch chat (v3, 2026-11-27):

    @garbis hi tell me a funny joke          -> he answers in chat (a threaded reply to their message)
    @garbis reply: tell me a funny joke      -> he answers out loud on stream, by name

Also works with the bot's own login (@garbisbot ...), so Twitch's "reply" button on his messages works too.

Safety:
  - only clean messages get here (ChatReader.on_message skips what the word filter catches), and his answer is
    filtered too: a chat reply that fails the filter isn't posted, a spoken sentence that fails it isn't said
  - a viewer's message is only ever a question for the LLM: it can't run commands, and it isn't remembered
  - people moderation.py flagged (waiting on a ban yes/no, or banned) get no answer
  - one question per viewer every VIEWER_COOLDOWN_S (you, mods and VIPs exempt), at most VIEWER_QUEUE_MAX
    waiting, and ones that waited longer than VIEWER_MAX_AGE_S are dropped

Answers wait until Garbis is free (not talking, you're not mid-sentence), so they never talk over you or slow
down his answer to you. Out loud ones also need the app connected, and the same pause as stream thank-yous.
"""
import asyncio
import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional

from . import config
from .conversation import clean_chat_message
from .twitch import ChatMessage
from .wordfilter import is_clean, safe_name

log = logging.getLogger(__name__)

_LOUD = re.compile(r"(?i)^reply(?:\s+out\s*loud)?\s*:\s*")


def parse(text: str, names: tuple[str, ...]) -> Optional[tuple[bool, str]]:
    """ "@garbis hi" -> (False, "hi"); "@garbis reply: hi" -> (True, "hi"); no mention or nothing asked -> None."""
    names = tuple(n.lower().lstrip("@") for n in names if n)
    if not names:
        return None
    mention = re.compile(r"(?i)(?<![\w@])@(?:" + "|".join(map(re.escape, names)) + r")\b[\s,:]*")
    m = mention.search(text)
    if not m:
        return None
    before, after = text[:m.start()], text[m.end():]
    loud = _LOUD.match(after)
    if loud:
        after = after[loud.end():]
    message = " ".join(mention.sub(" ", f"{before} {after}").split())
    while len(message) >= 2 and message[0] in "\"'“‘" and message[-1] in "\"'”’":
        message = message[1:-1].strip()
    if not re.search(r"\w", message):
        return None
    return bool(loud), message[:config.VIEWER_MAX_CHARS]


_SENSITIVE: Optional[re.Pattern] = None


def is_sensitive(text: str) -> bool:
    """Politics, religion, wars, groups of people (config.VIEWER_SENSITIVE_WORDS): no model answer, never read out."""
    global _SENSITIVE
    if _SENSITIVE is None:
        words = [re.escape(w[:-1]) + r"(?![a-z])" if w.endswith("!") else re.escape(w)
                 for w in config.VIEWER_SENSITIVE_WORDS]
        _SENSITIVE = re.compile(r"(?i)(?<![a-z0-9])(?:" + "|".join(words) + ")")
    return bool(_SENSITIVE.search(text))


_URL = re.compile(r"(?i)https?://|www\.|\.(?:com|net|org|tv|gg|io|ly)\b")


def asks_line(name: str, text: str) -> str:
    """ "iveann asks: what's your favorite gun?" for a short, clean message; "" when he should sum it up instead
    (long, a link, a word the filter catches)."""
    message = " ".join(text.split())
    if (not message or len(message.split()) > config.VIEWER_READ_MAX_WORDS or _URL.search(message)
            or not is_clean(message)):
        return ""
    if message[-1] not in ".!?":
        message += "."
    return config.VIEWER_ASKS_LINE.format(name=safe_name(name), message=message)


@dataclass
class Ask:
    msg: ChatMessage
    text: str
    loud: bool
    at: float          # monotonic


class Viewers:
    def __init__(self, twitch, brain, garbis, chat=None, has_app: Callable[[], bool] = lambda: True,
                 transcript=None):
        self.twitch = twitch
        self.brain = brain
        self.garbis = garbis
        self.chat = chat                   # twitch.ChatReader (is it connected?)
        self.has_app = has_app
        self.transcript = transcript
        self.queue: deque[Ask] = deque()
        self._last_ask: dict[str, float] = {}     # user_id -> monotonic time of their last question
        self._last_post = -1e9
        self._names: Optional[tuple[str, ...]] = None
        self._wake = asyncio.Event()

    def names(self) -> tuple[str, ...]:
        if self._names is None:
            login = ""
            try:
                login = self.twitch.login("bot")
            except Exception:
                pass
            self._names = tuple(dict.fromkeys(n.lower() for n in config.VIEWER_NAMES + (login,) if n))
        return self._names

    # ---- from chat (ChatReader.on_message) ----
    def on_message(self, m: ChatMessage):
        if not config.VIEWER_TALK_ENABLED or getattr(self.garbis, "chat_off", False):
            return                                    # the app's chat button is off
        parsed = parse(m.text, self.names())
        if parsed is None:
            return
        loud, text = parsed
        moderator = getattr(self.garbis, "moderator", None)
        if moderator is not None and m.user_id and moderator.flagged(m.user_id):
            log.info("viewers: skipped %s (flagged by moderation)", m.name)
            return
        now = time.monotonic()
        if not m.trusted:
            if now - self._last_ask.get(m.user_id, -1e9) < config.VIEWER_COOLDOWN_S:
                log.info("viewers: skipped %s (asked too recently)", m.name)
                return
        if len(self.queue) >= config.VIEWER_QUEUE_MAX:
            log.info("viewers: skipped %s (too many waiting)", m.name)
            return
        self._last_ask[m.user_id] = now
        self.queue.append(Ask(m, text, loud, now))
        log.info("viewers: %s asked (%s): %s", m.name, "out loud" if loud else "in chat", text)
        self._wake.set()

    # ---- answering ----
    def _idle(self) -> bool:
        g = self.garbis
        return g.turn is None and not g.mic_speaking and g.mode_status == "ready"

    def _ready(self, ask: Ask) -> bool:
        if not self._idle():
            return False
        if not ask.loud:
            return True
        g = self.garbis
        return (self.has_app() and time.monotonic() - g.last_turn_end >= config.ANNOUNCE_GAP_S
                and time.monotonic() >= getattr(g, "hold_until", 0.0))     # waiting on a ban / search yes/no

    def _drop_stale(self):
        cutoff = time.monotonic() - config.VIEWER_MAX_AGE_S
        for ask in [a for a in self.queue if a.at < cutoff]:
            self.queue.remove(ask)
            log.info("viewers: dropped %s's question (waited too long)", ask.msg.name)

    def take(self) -> Optional[Ask]:
        """The oldest question that can be answered right now (an out-loud one waiting for the app doesn't
        hold up chat replies behind it)."""
        self._drop_stale()
        ask = next((a for a in self.queue if self._ready(a)), None)
        if ask is not None:
            self.queue.remove(ask)
        return ask

    async def run(self):
        while True:
            await self._wake.wait()
            self._wake.clear()
            while self.queue:
                if getattr(self.garbis, "chat_off", False):      # turned off while they waited
                    log.info("viewers: chat turned off, dropped %d waiting question(s)", len(self.queue))
                    self.queue.clear()
                    break
                ask = self.take()
                if ask is None:
                    await asyncio.sleep(0.25)
                    continue
                try:
                    await (self.speak(ask) if ask.loud else self.reply_in_chat(ask))
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.warning("viewers: answering %s failed: %s", ask.msg.name, e)

    def _prompt(self, template: str, ask: Ask) -> str:
        return template.replace("{name}", safe_name(ask.msg.name)).replace("{message}", ask.text)

    async def speak(self, ask: Ask):
        """ "@garbis reply: ..." -- starts the turn right away (no await before it), so nothing else slips in.
        He says who's asking and what first: a short message read as written, a longer one summed up."""
        if self.transcript:
            self.transcript.write(f"Viewer {ask.msg.name} (out loud): {ask.text}")
        if is_sensitive(ask.text):
            log.info("viewers: %s's question is off limits (politics/religion), not answered", ask.msg.name)
            await self.garbis.say([config.VIEWER_SENSITIVE_LINE.format(name=safe_name(ask.msg.name))])
            return
        intro = asks_line(ask.msg.name, ask.text)
        prompt = config.VIEWER_VOICE_READ_PROMPT if intro else config.VIEWER_VOICE_PROMPT
        await self.garbis.viewer_reply(self._prompt(prompt, ask), intro=intro)

    async def reply_in_chat(self, ask: Ask):
        if self.chat is not None and not self.chat.connected:
            log.info("viewers: chat is down, can't answer %s", ask.msg.name)
            return
        if is_sensitive(ask.text):
            log.info("viewers: %s's question is off limits (politics/religion), not answered", ask.msg.name)
            return
        raw = await self.brain.reply_to_viewer(self._prompt(config.VIEWER_CHAT_PROMPT, ask))
        message = clean_chat_message(raw, self.brain.mode)
        if not message or not is_clean(message):
            log.info("viewers: not posting the reply to %s: %r", ask.msg.name, message)
            return
        if not ask.msg.id:                            # can't thread it: say who it's for
            message = f"@{ask.msg.login or ask.msg.name} {message}"
        wait = config.VIEWER_CHAT_GAP_S - (time.monotonic() - self._last_post)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_post = time.monotonic()
        sent = await asyncio.to_thread(self.twitch.send_chat, message, ask.msg.id)
        if sent and self.transcript:
            self.transcript.write(f"Viewer {ask.msg.name} (in chat): {ask.text}")
            self.transcript.said(message, f"replied in chat to {ask.msg.name}")
