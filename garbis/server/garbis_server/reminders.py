"""
Timed reminders (2026-12-19): "garbis, in 5 minutes remind me to drink water" -> five minutes later, "Reminder: drink
water." Plain parsing, no model. Also "remind me at 10:30 to ...", "what are my reminders?", "cancel that reminder"
(the last one set) and "cancel all my reminders".

Kept in data/reminders.json, so a restart doesn't lose them; one that came due while the server was down is still said
if it's less than config.REMINDER_LATE_MAX_S late. Said at a free moment (not over me, not over his own answer), but
after config.REMINDER_WAIT_S he only waits for his own answer to end. With no app connected it waits for one.

Whisper writes the times as digits ("In 5 minutes, remind me..."), so this reads the raw text: commands._phrase()
drops digits.
"""
import asyncio
import datetime as dt
import logging
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Awaitable, Callable, Optional

from . import config, store

log = logging.getLogger(__name__)

_NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
            "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "thirty": 30,
            "forty": 40, "forty five": 45, "fifty": 50, "sixty": 60, "ninety": 90, "a couple": 2, "a couple of": 2,
            "a few": 3, "couple": 2, "few": 3}
_NUM = r"(?P<n>\d+(?:\.\d+)?|" + "|".join(sorted((re.escape(k) for k in _NUMBERS), key=len, reverse=True)) + r")"
_UNIT = r"(?P<unit>seconds?|secs?|minutes?|mins?|hours?|hrs?)"
# "in 5 minutes" / "in an hour" / "in half an hour" / "for 10 minutes" / "in 5" (minutes)
_DURATION = re.compile(rf"\b(?:in|after|for)\s+(?:(?P<half>half an? hour)|{_NUM}(?:\s+{_UNIT})?(?P<andhalf>\s+and a half)?)\b")
# "at 10" / "at 10:30" / "at 10 pm" / "at 10.30 p.m."
_AT = re.compile(r"\bat\s+(?P<h>\d{1,2})(?:[:.](?P<m>\d{2}))?(?:\s*(?P<ap>[ap])\s?m\b)?")   # "p.m." is "p m" by now

_REMIND = re.compile(r"\bremind (?:me|us)\b|\bset (?:a |an )?(?:reminder|timer)\b|\breminder (?:to|for|that|about)\b")
_TASK = re.compile(r"\b(?:remind (?:me|us)|reminder|timer)\b(?:\s+(?:to|that|about|of|for))?\s+(?P<task>.+)$")
_LIST = re.compile(r"\b(?:what|which|list|read|tell me|any|do i have|how many)\b.*\breminders?\b|"
                   r"\breminders?\b.*\b(?:do i have|are there|left|set)\b")
_CANCEL = re.compile(r"\b(?:cancel|delete|remove|clear|forget|stop|drop|scrap)\b.*\breminders?\b")
_ALL = re.compile(r"\b(?:all|every|everything)\b")
_FILLER = re.compile(r"^(?:(?:please|okay|ok|just|so|and|then|real quick|quickly)\s+)+|"
                     r"(?:\s+(?:please|okay|ok|real quick|for me|thanks|thank you))+$")
# "remind me to check my oven" -> "Reminder: check your oven."
_SWAP = {"i": "you", "me": "you", "my": "your", "mine": "yours", "myself": "yourself", "i'm": "you're",
         "im": "you're", "am": "are", "was": "were", "i've": "you've", "i'll": "you'll", "i'd": "you'd"}


@dataclass
class Reminder:
    due: float           # time.time()
    text: str            # what to say after "Reminder: " ("" = just "Reminder!")
    set_at: float = 0.0
    say: str = ""        # a timed dynamic command (tasks.py): these exact words instead ...
    do: str = ""         # ... or this instruction, carried out by the brain ("in 5 seconds say something funny")


def _clean(text: str) -> str:
    t = text.lower().replace("’", "'")
    t = re.sub(r"^\W*(?:(?:hey|yo|okay|ok)\W+)?" + config.WAKE_WORD + r"\W*", "", t)
    t = re.sub(r"\W*\b" + config.WAKE_WORD + r"\W*$", "", t)
    t = re.sub(r"(\d)\.(?!\d)", r"\1", t)                         # "5." at a sentence end
    t = re.sub(r"[^a-z0-9:.' ]+", " ", t)
    t = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", t)                     # dots, except in "10.30"
    return " ".join(t.split())


def _seconds(m: re.Match) -> Optional[float]:
    if m.group("half"):
        return 1800.0
    word = m.group("n")
    n = float(word) if word[0].isdigit() else float(_NUMBERS[word])
    unit = m.group("unit") or ""
    if not unit and word in ("a", "an"):
        return None                                   # "for a ..." without a unit: not a time
    if m.group("andhalf"):
        n += 0.5
    scale = 3600 if unit.startswith("h") else 1 if unit.startswith("s") else 60
    return n * scale


def _at(m: re.Match, now: float) -> Optional[float]:
    h, mins, ap = int(m.group("h")), int(m.group("m") or 0), m.group("ap")
    if h > 23 or mins > 59 or (ap and not 1 <= h <= 12):
        return None
    base = dt.datetime.fromtimestamp(now)
    if ap:
        hours = [h % 12 + (12 if ap == "p" else 0)]
    elif h <= 12:
        hours = [h % 12, h % 12 + 12]                 # "at 10": the next 10 o'clock, morning or evening
    else:
        hours = [h]
    options = []
    for hour in hours:
        t = base.replace(hour=hour, minute=mins, second=0, microsecond=0)
        if t.timestamp() <= now:
            t += dt.timedelta(days=1)
        options.append(t.timestamp())
    return min(options)


def _you(task: str) -> str:
    words = task.split()
    out = []
    for i, w in enumerate(words):
        if w in ("am", "was") and not (i and words[i - 1] in ("i", "i'm", "im")):
            out.append(w)                             # "the game was" stays; only "I am / I was" becomes "you are"
        else:
            out.append(_SWAP.get(w, w))
    return " ".join(out)


def parse(text: str, now: Optional[float] = None) -> Optional[tuple]:
    """("remind_set", due or None, task) / ("remind_list",) / ("remind_cancel", all) or None.
    due None: "remind me to call mom" with no time (he asks when)."""
    now = time.time() if now is None else now
    t = _clean(text)
    if _CANCEL.search(t):
        return ("remind_cancel", bool(_ALL.search(t)))
    if not _REMIND.search(t):
        if _LIST.search(t):
            return ("remind_list",)
        return None
    due, span = None, None
    for m in _DURATION.finditer(t):
        s = _seconds(m)
        if s is not None and 0 < s <= config.REMINDER_MAX_S:
            due, span = now + s, m.span()
            break
    if due is None:
        m = _AT.search(t)
        if m:
            at = _at(m, now)
            if at is not None:
                due, span = at, m.span()
    rest = t if span is None else (t[:span[0]] + " " + t[span[1]:])
    rest = " ".join(rest.split())
    m = _TASK.search(rest)
    task = m.group("task") if m else ""
    task = re.sub(r"\b(?:to|about)$", "", task).strip()           # "clip that" keeps its "that"
    task = _FILLER.sub("", task).strip()
    if re.fullmatch(r"(?:me|us|it|something|so|then|later|again)?", task):
        task = ""
    return ("remind_set", due, _you(task))


def when_words(due: float, now: Optional[float] = None) -> str:
    """"in 5 minutes" / "in an hour and 10 minutes" / "at 10:30 PM" (more than 3 hours away)."""
    now = time.time() if now is None else now
    left = max(0.0, due - now)
    if left < 60:
        secs = int(round(left / 5) * 5) or int(left) or 1
        return f"in {secs} second{'s' if secs != 1 else ''}"
    if left > 3 * 3600:
        clock = dt.datetime.fromtimestamp(due).strftime("%I:%M %p").lstrip("0").replace(":00 ", " ")
        tomorrow = dt.datetime.fromtimestamp(due).date() != dt.datetime.fromtimestamp(now).date()
        return f"at {clock}" + (" tomorrow" if tomorrow else "")
    mins = int(round(left / 60))
    h, m = divmod(mins, 60)
    parts = []
    if h:
        parts.append("an hour" if h == 1 else f"{h} hours")
    if m:
        parts.append("a minute" if m == 1 else f"{m} minutes")
    return "in " + " and ".join(parts)


def spoken(r: Reminder) -> str:
    return f"Reminder: {r.text}." if r.text else "Reminder!"


class Reminders:
    def __init__(self, path: Optional[Path] = None, clock: Callable[[], float] = time.time):
        self.path = Path(path) if path else None
        self.clock = clock
        self.items: list[Reminder] = []
        self._changed = asyncio.Event()

    def load(self):
        if self.path is None:
            return
        raw = store.read_json(self.path, [])
        self.items = [Reminder(float(r["due"]), str(r.get("text", "")), float(r.get("set_at", 0)),
                               str(r.get("say", "")), str(r.get("do", "")))
                      for r in raw if isinstance(r, dict) and "due" in r]
        now = self.clock()
        late = [r for r in self.items if now - r.due > config.REMINDER_LATE_MAX_S]
        for r in late:
            log.info("reminders: dropped %r (came due while I was off, too long ago)", r.text)
        self.items = sorted((r for r in self.items if r not in late), key=lambda r: r.due)
        if self.items:
            log.info("reminders: %d waiting", len(self.items))

    def _save(self):
        if self.path is not None:
            store.write_json(self.path, [asdict(r) for r in self.items])
        self._changed.set()

    def add(self, due: float, text: str, say: str = "", do: str = "") -> Optional[Reminder]:
        if len(self.items) >= config.REMINDER_MAX:
            return None
        r = Reminder(due, text, self.clock(), say, do)
        self.items = sorted(self.items + [r], key=lambda x: x.due)
        self._save()
        log.info("reminders: %r %s", text, when_words(due, self.clock()))
        return r

    def cancel(self, everything: bool = False) -> list[Reminder]:
        """The last one set, or all of them."""
        if not self.items:
            return []
        gone = list(self.items) if everything else [max(self.items, key=lambda r: r.set_at)]
        self.items = [r for r in self.items if r not in gone]
        self._save()
        return gone

    def summary(self) -> str:
        now = self.clock()
        if not self.items:
            return "No reminders."
        parts = [f"{r.text or r.say or r.do or 'a reminder'} {when_words(r.due, now)}" for r in self.items[:5]]
        head = "One reminder: " if len(self.items) == 1 else f"{len(self.items)} reminders: "
        if len(parts) > 1:
            parts[-1] = "and " + parts[-1]
        return head + ", ".join(parts) + "."

    async def run(self, say: Callable[[str], Awaitable[None]], free: Callable[[], bool],
                  quiet: Callable[[], bool], has_app: Callable[[], bool], poll: float = 0.5,
                  act: Optional[Callable[[str], Awaitable[None]]] = None):
        """Says each reminder when it's due: at a free moment, or after REMINDER_WAIT_S as soon as he isn't talking
        (`quiet`). With no app it waits for one. A timed command's `do` goes to `act` (the brain carries it out)."""
        while True:
            if not self.items or self.items[0].due > self.clock():
                self._changed.clear()
                wait = min(poll, max(0.0, self.items[0].due - self.clock())) if self.items else None
                try:
                    await asyncio.wait_for(self._changed.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass
                continue
            r = self.items[0]
            started = None
            while True:
                if has_app():
                    started = started if started is not None else time.monotonic()
                    if free() or (time.monotonic() - started >= config.REMINDER_WAIT_S and quiet()):
                        break
                await asyncio.sleep(0.1)
            if r in self.items:                       # not cancelled while it waited
                self.items.remove(r)
                self._save()
                try:
                    if r.do and act is not None:
                        await act(r.do)
                    else:
                        await say(r.say or spoken(r))
                except Exception as e:
                    log.warning("reminders: couldn't say %r (%s)", r.text, e)
