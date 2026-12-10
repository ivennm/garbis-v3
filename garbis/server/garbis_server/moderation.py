"""
Garbis watches chat for people to ban (v3, 2026-11-23). Settings and lines: config.py MODERATION.

Every chat message (the word filter's hidden ones included) goes through two checks:

  sure        right away, on each message: a severe word (slurs, hate, threats; see wordfilter.py),
              a viewer-bot ad (MOD_SPAM_PHRASES), the same message over and over, or a link flood
  suspected   while Garbis is free, the AI answers YES/NO (plus a reason) about each message the sure checks
              let through, one at a time; only a YES is flagged. Short clean messages ("gg", "pog") are skipped.

Then, with the two switches you say to him ("garbis, auto ban on" / "garbis, read out loud mode off"):

                      auto ban off (default)          auto ban on
  sure                ask you                         ban right away
  suspected           ask you                         ask you            (the AI alone never bans anyone)

"Ask you" means: read out loud on -> as soon as he's free, "Heads up, X is spamming. Should I ban them?",
and a yes/no in the next MOD_ANSWER_S (no "garbis" needed) decides. Read out loud off -> it waits in the log
(data/mod_flags.json and the day's file in logs/) until "garbis, read the ban log", which asks the same way.
Auto bans are announced with read out loud on, or listed the next time you read the log.

Broadcaster, mods and VIPs are never flagged. "garbis, unban them" undoes the last ban.
"""
import asyncio
import logging
import re
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import config, store
from .twitch import ChatMessage
from .wordfilter import is_clean, is_severe, safe_name

log = logging.getLogger(__name__)

_LINK = re.compile(r"(https?://|www\.|\b[a-z0-9-]+\s?\.\s?(?:com|net|org|tv|gg|io|ru|xyz|ly|me|co|shop|store|live)\b)",
                   re.I)
_YES = ("yes", "yeah", "yep", "yup", "ya", "ban", "ban them", "ban him", "ban her", "ban em", "do it", "go ahead",
        "sure", "absolutely", "definitely", "get rid of them", "bye")
_NO = ("no", "nope", "nah", "dont", "do not", "leave", "leave them", "skip", "not", "never", "cancel", "wait", "hold on")
FLAGS_FILE = "mod_flags.json"
KEEP_FLAGS = 200


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", text.lower()).split())


def answer_of(text: str) -> Optional[bool]:
    """A short yes/no to "should I ban them?" (True / False), or None if it's something else."""
    words = [w for w in _norm(text.replace("'", "")).split() if w != config.WAKE_WORD]
    if not words or len(words) > 6:
        return None
    phrase = f" {' '.join(words)} "
    if any(f" {w} " in phrase for w in _NO):
        return False                                   # "no", "don't ban them"
    if any(f" {w} " in phrase for w in _YES):
        return True
    return None


@dataclass
class Flag:
    user_id: str
    login: str
    name: str
    text: str
    reason: str                    # a MOD_REASONS key
    sure: bool
    at: float = field(default_factory=time.time)
    status: str = "pending"        # pending | banned | dismissed
    by: str = ""                   # banned: "auto" or "you"
    told: bool = False             # auto ban already announced / read from the log

    @property
    def spoken_name(self) -> str:
        return safe_name(self.name, "someone with a rude name")


def _names(flags: list[Flag]) -> str:
    names = [f.spoken_name for f in flags]
    shown = names[:config.MOD_NAMES_SAID]
    rest = len(names) - len(shown)
    if rest:
        return ", ".join(shown) + f" and {rest} other{'s' if rest > 1 else ''}"
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]


class Moderator:
    def __init__(self, twitch, brain, garbis, has_app: Callable[[], bool] = lambda: True,
                 path: Optional[Path] = None, auto_ban: bool = config.MOD_DEFAULT_AUTO_BAN,
                 read_out: bool = config.MOD_DEFAULT_READ_OUT,
                 on_settings_changed: Optional[Callable[[], None]] = None, transcript=None):
        self.twitch = twitch
        self.brain = brain
        self.garbis = garbis
        self.has_app = has_app
        self.path = path
        self.auto_ban = auto_ban
        self.read_out = read_out
        self.on_settings_changed = on_settings_changed
        self.transcript = transcript
        self.flags: list[Flag] = []
        self.asking: list[Flag] = []          # what "should I ban them?" is about
        self.answer_until = 0.0               # monotonic; a yes/no counts until then
        self._to_ask: deque[Flag] = deque()
        self._to_announce: deque[Flag] = deque()
        self._to_check: deque[ChatMessage] = deque(maxlen=config.MOD_CHECK_QUEUE)   # for the AI's YES/NO
        self._recent: dict[str, deque] = {}   # user_id -> (time, normalized text, has link)
        self._tasks: set[asyncio.Task] = set()
        self._wake = asyncio.Event()
        self.load()

    # ---- the log on disk ----
    def load(self):
        if self.path is None:
            return
        for d in store.read_json(self.path, []):
            try:
                self.flags.append(Flag(**d))
            except TypeError:
                continue

    def _save(self):
        if self.path is None:
            return
        self.flags = self.flags[-KEEP_FLAGS:]
        data = [asdict(f) for f in self.flags]
        self._spawn(asyncio.to_thread(store.write_json, self.path, data))

    def _note(self, line: str):
        log.info("mod: %s", line)
        if self.transcript:
            self.transcript.write(f"Mod: {line}")

    # ---- watching chat (ChatReader.on_any) ----
    def on_chat(self, m: ChatMessage):
        if m.trusted or not m.user_id or not config.MOD_ENABLED:
            return
        reason = self.sure_reason(m)
        if reason:
            self.flag(m, reason, sure=True)
        elif worth_checking(m.text) and not self._known(m.user_id):
            self._to_check.append(m)

    def sure_reason(self, m: ChatMessage) -> Optional[str]:
        text = _norm(m.text)
        now = m.at or time.time()
        hist = self._recent.setdefault(m.user_id, deque(maxlen=20))
        has_link = bool(_LINK.search(m.text))
        hist.append((now, text, has_link))
        cutoff = now - config.MOD_REPEAT_WINDOW_S
        while hist and hist[0][0] < cutoff:
            hist.popleft()
        if len(self._recent) > 2000:                    # forget people who went quiet
            for uid in [u for u, h in self._recent.items() if not h or h[-1][0] < cutoff]:
                del self._recent[uid]
        if is_severe(m.text):
            return "severe"
        if any(p in text for p in (_norm(p) for p in config.MOD_SPAM_PHRASES)):
            return "spam"
        if len(text) >= config.MOD_REPEAT_MIN_CHARS and sum(t == text for _, t, _ in hist) >= config.MOD_REPEAT_COUNT:
            return "spam"
        if has_link and sum(link for _, _, link in hist) >= config.MOD_LINK_COUNT:
            return "links"
        return None

    def flagged(self, user_id: str) -> bool:
        """Waiting on a ban yes/no or banned (viewers.py doesn't answer them)."""
        return any(f.user_id == user_id and f.status in ("pending", "banned") for f in self.flags)

    def _known(self, user_id: str, severe: bool = False) -> bool:
        """Already flagged (waiting or banned), or you said to leave them alone (unless it's severe now)."""
        for f in self.flags:
            if f.user_id == user_id and (f.status in ("pending", "banned") or not severe):
                return True
        return False

    def flag(self, m: ChatMessage, reason: str, sure: bool) -> Optional[Flag]:
        if self._known(m.user_id, severe=reason == "severe"):
            return None
        f = Flag(m.user_id, m.login, m.name, m.text, reason, sure, at=m.at or time.time())
        self.flags.append(f)
        self._note(f"flagged {m.name} ({config.MOD_REASON_NOUNS.get(reason, reason)}, "
                   f"{'sure' if sure else 'suspected'}): {' '.join(m.text.split())}")
        if sure and self.auto_ban:
            self._spawn(self._auto_ban(f))
        elif self.read_out:
            self._to_ask.append(f)
            self._wake.set()
        self._save()
        return f

    # ---- banning ----
    async def ban(self, flags: list[Flag], by: str) -> bool:
        ok = True
        for f in flags:
            noun = config.MOD_REASON_NOUNS.get(f.reason, "trouble")
            try:
                done = await asyncio.to_thread(self.twitch.ban, f.user_id, f"Garbis: {noun}")
            except Exception as e:
                log.warning("mod: ban failed: %s", e)
                done = False
            if done:
                f.status, f.by = "banned", by
                self._note(f"banned {f.name} ({'auto' if by == 'auto' else 'you said yes'})")
            ok = ok and done
        self._save()
        return ok

    async def _auto_ban(self, f: Flag):
        if await self.ban([f], "auto"):
            if self.read_out:
                self._to_announce.append(f)
                self._wake.set()
        elif self.read_out:                           # couldn't ban: ask instead, so it isn't lost
            self._to_ask.append(f)
            self._wake.set()

    # ---- talking about it ----
    def awaiting(self) -> bool:
        return bool(self.asking) and time.monotonic() < self.answer_until

    async def ask(self, flags: list[Flag]):
        """ "Should I ban them?" and open the yes/no window once he's said it."""
        self.asking = flags
        self.answer_until = float("inf")             # a yes while he's still asking counts too
        self.garbis.hold_until = float("inf")        # no thank-yous in the middle of this
        if len(flags) == 1:
            line = config.MOD_ASK_ONE.format(name=flags[0].spoken_name,
                                             reason=config.MOD_REASONS.get(flags[0].reason, "looks like trouble"))
        else:
            line = config.MOD_ASK_MANY.format(count=len(flags), names=_names(flags))
        try:
            await self.garbis.say([line])
        finally:
            if self.asking is flags:
                self.answer_until = time.monotonic() + config.MOD_ANSWER_S
                self.garbis.hold_until = self.answer_until

    async def answer(self, yes: bool):
        flags, self.asking = self.asking, []
        self.answer_until = self.garbis.hold_until = 0.0
        flags = [f for f in flags if f.status == "pending"]
        if not flags:
            return
        if yes:
            ok = await self.ban(flags, "you")
            await self.garbis.say([config.MOD_BAN_DONE if ok else config.MOD_BAN_FAILED])
        else:
            for f in flags:
                f.status = "dismissed"
                self._note(f"left {f.name} alone (you said no)")
            self._save()
            await self.garbis.say([config.MOD_DISMISSED])

    async def command(self, kind: str):
        """Voice commands (commands.match): mod_auto_on/off, mod_read_on/off, mod_log, mod_unban."""
        if kind in ("mod_auto_on", "mod_auto_off", "mod_read_on", "mod_read_off"):
            setting = "auto_ban" if kind.startswith("mod_auto") else "read_out"
            value = kind.endswith("_on")
            setattr(self, setting, value)
            self._note(f"{setting.replace('_', ' ')} {'on' if value else 'off'}")
            if self.on_settings_changed:
                self.on_settings_changed()
            await self.garbis.say([config.MOD_SETTING_LINES[(setting, value)]])
        elif kind == "mod_log":
            await self.read_log()
        elif kind == "mod_unban":
            await self.unban_last()

    async def read_log(self):
        auto = [f for f in self.flags if f.status == "banned" and f.by == "auto" and not f.told]
        for f in auto:
            f.told = True
        pending = [f for f in self.flags if f.status == "pending"]
        self._to_ask = deque(f for f in self._to_ask if f not in pending)
        lines = [config.MOD_LOG_AUTO.format(names=_names(auto))] if auto else []
        if auto:
            self._save()
        if not pending:
            await self.garbis.say([config.MOD_LOG_EMPTY] + lines)
            return
        if lines:
            await self.garbis.say(lines)
        await self.ask(pending)

    async def unban_last(self):
        banned = [f for f in self.flags if f.status == "banned"]
        if not banned:
            await self.garbis.say([config.MOD_NOTHING_TO_UNBAN])
            return
        f = banned[-1]
        try:
            ok = await asyncio.to_thread(self.twitch.unban, f.user_id)
        except Exception as e:
            log.warning("mod: unban failed: %s", e)
            ok = False
        if ok:
            f.status = "dismissed"
            self._note(f"unbanned {f.name}")
            self._save()
            await self.garbis.say([config.MOD_UNBANNED.format(name=f.spoken_name)])
        else:
            await self.garbis.say([config.MOD_BAN_FAILED])

    # ---- the AI's look at chat ----
    async def check(self):
        """The AI's YES/NO, one message at a time, oldest first; stops as soon as Garbis is needed."""
        while self._to_check and self._idle():
            m = self._to_check.popleft()
            if self._known(m.user_id):
                continue
            prompt = config.MOD_CONFIRM_PROMPT.replace("{message}", " ".join(m.text.split()))
            try:
                reply = await self.brain.moderate(prompt, num_predict=5)
            except Exception as e:
                log.warning("mod: chat check failed: %s", e)
                self._to_check.appendleft(m)
                return
            label = verdict(reply)
            if label:
                self.flag(m, label, sure=False)

    def _idle(self) -> bool:
        g = self.garbis
        return g.turn is None and not g.mic_speaking and g.mode_status == "ready"

    # ---- main loop ----
    def _free(self) -> bool:
        g = self.garbis
        return (self.has_app() and g.turn is None and not g.mic_speaking and g.mode_status == "ready"
                and time.monotonic() - g.last_turn_end >= config.ANNOUNCE_GAP_S
                and time.monotonic() >= getattr(g, "hold_until", 0.0))

    def _fresh(self, queue: deque) -> list[Flag]:
        cutoff = time.time() - config.MOD_ASK_MAX_AGE_S
        out = [f for f in queue if f.at >= cutoff]
        queue.clear()
        return out

    async def run(self):
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("mod: loop error")

    async def _tick(self):
        if self._to_check:
            await self.check()
        if not self._free() or self.awaiting():
            return
        if self._to_announce:
            banned = [f for f in self._fresh(self._to_announce) if f.status == "banned"]
            for f in banned:
                f.told = True
            if len(banned) == 1:
                await self.garbis.say([config.MOD_BANNED_ONE.format(
                    name=banned[0].spoken_name, why=config.MOD_REASON_NOUNS.get(banned[0].reason, "trouble"))])
            elif banned:
                await self.garbis.say([config.MOD_BANNED_MANY.format(count=len(banned), names=_names(banned))])
            if banned:
                self._save()
            return
        if self._to_ask:
            flags = [f for f in self._fresh(self._to_ask) if f.status == "pending"]
            if flags:
                await self.ask(flags)

    def _spawn(self, coro):
        try:
            task = asyncio.ensure_future(coro)
        except RuntimeError:                          # no loop (plain unit test): run nothing
            coro.close()
            return None
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task


_LABELS = {"spam": "spam", "spamming": "spam", "ad": "spam", "ads": "spam", "scam": "scam", "scams": "scam",
           "phishing": "scam", "harassment": "harassment", "harassing": "harassment", "bullying": "harassment",
           "hate": "hate", "racism": "hate", "racist": "hate", "threat": "threat", "threats": "threat",
           "violence": "threat", "sexual": "sexual"}


def worth_checking(text: str) -> bool:
    """Short clean messages ("gg", "pog", "W") never need the AI; anything with a link or a mild word does."""
    return (len(text.split()) >= config.MOD_CHECK_MIN_WORDS or bool(_LINK.search(text)) or not is_clean(text))


def verdict(reply: str) -> Optional[str]:
    """ "YES — spam" -> "spam", "YES" -> "other", "NO" / junk -> None."""
    words = re.findall(r"[a-z]+", reply.lower())
    if not words or words[0] != "yes":
        return None
    return next((_LABELS[w] for w in words[1:] if w in _LABELS), "other")
