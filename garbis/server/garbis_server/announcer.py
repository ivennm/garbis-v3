"""
Stream events read out loud (v3): follows, subs, gift subs, raids and cheers, thanked by name in
Garbis's own words.

Events wait in a queue until Garbis is free (not talking, you're not mid-sentence, an app is connected),
then each becomes a short LLM turn that isn't remembered and doesn't open the follow-up window.
A burst of follows becomes one thank-you. Events that waited too long are dropped (a thank-you
for a raid ten minutes ago is just confusing).
"""
import asyncio
import logging
import time
from collections import deque
from typing import Callable

from . import config
from .twitch import StreamEvent
from .wordfilter import safe_name

log = logging.getLogger(__name__)


def _n(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def describe(events: list[StreamEvent]) -> str:
    """The prompt for one announcement (several events only for a burst of follows)."""
    ev = events[0]
    name = safe_name(ev.name, "an anonymous viewer" if not ev.name else "someone")
    # no real name to say: don't ask for one, or the model invents a username
    by_name = f"Thank {name} by name" if name not in ("someone", "an anonymous viewer") else (
        "Thank them (you don't know their name, so don't make one up)")
    if ev.kind == "follow":
        names = [safe_name(e.name) for e in events]
        shown = names[:config.ANNOUNCE_FOLLOW_NAMES]
        others = len(names) - len(shown)
        who = ", ".join(shown) + (f" and {_n(others, 'other')}" if others else "")
        what = f"{who} just followed the channel"
        thank = "Thank them by name"
    elif ev.kind == "sub":
        what = f"{name} just subscribed" + (f" with {ev.tier}" if ev.tier else "")
        thank = by_name
    elif ev.kind == "resub":
        what = f"{name} just resubscribed" + (f", {_n(ev.amount, 'month')} in total" if ev.amount else "")
        thank = by_name
    elif ev.kind == "gift":
        what = f"{name} gifted a sub to {safe_name(ev.recipient)}"
        thank = by_name
    elif ev.kind == "community_gift":
        what = f"{name} just gifted {_n(ev.amount, 'sub')} to other viewers in chat"
        thank = by_name + ", it's a big deal"
    elif ev.kind == "raid":
        what = f"{name} just raided the channel with {_n(ev.amount, 'viewer')}"
        thank = by_name + " and welcome the raiders"
    elif ev.kind == "bits":
        what = f"{name} just cheered {_n(ev.amount, 'bit')}, supporting the stream with their own money"
        thank = by_name
    else:
        what, thank = f"something happened on stream ({ev.kind})", "React"
    return (f"[Stream event, not something I said: {what}. {thank} in one short, excited sentence, "
            f"spoken to them. Say nothing else.]")


class Announcer:
    def __init__(self, garbis, has_app: Callable[[], bool]):
        self.garbis = garbis
        self.has_app = has_app
        self.queue: deque[StreamEvent] = deque(maxlen=50)
        self._wake = asyncio.Event()

    def push(self, ev: StreamEvent):
        if not config.ANNOUNCE.get(ev.kind):
            return
        if ev.kind == "bits" and ev.amount < config.ANNOUNCE_MIN_BITS:
            return
        if ev.kind == "raid" and ev.amount < config.ANNOUNCE_MIN_RAIDERS:
            return
        ev.at = ev.at or time.time()
        self.queue.append(ev)
        self._wake.set()

    def take(self) -> list[StreamEvent]:
        """Next announcement's events (fresh ones only); all queued follows go together."""
        cutoff = time.time() - config.ANNOUNCE_MAX_AGE_S
        while self.queue and self.queue[0].at < cutoff:
            log.info("announce: dropped a stale %s event", self.queue.popleft().kind)
        if not self.queue:
            return []
        first = self.queue.popleft()
        if first.kind != "follow":
            return [first]
        follows = [first] + [e for e in self.queue if e.kind == "follow" and e.at >= cutoff]
        rest = [e for e in self.queue if e.kind != "follow"]
        self.queue.clear()
        self.queue.extend(rest)
        return follows

    def _free(self) -> bool:
        g = self.garbis
        return (self.has_app() and g.turn is None and not g.mic_speaking and g.mode_status == "ready"
                and time.monotonic() - g.last_turn_end >= config.ANNOUNCE_GAP_S
                and time.monotonic() >= getattr(g, "hold_until", 0.0))     # waiting on a ban yes/no

    async def run(self):
        while True:
            await self._wake.wait()
            self._wake.clear()
            while self.queue:
                while not self._free():
                    await asyncio.sleep(0.25)
                    if not self.queue:
                        break
                await asyncio.sleep(config.ANNOUNCE_BATCH_S)   # let a burst of follows pile up
                events = self.take()
                if not events:
                    continue
                if not self._free():                          # you started talking meanwhile
                    self.queue.extendleft(reversed(events))
                    continue
                try:
                    await self.garbis.announce(describe(events))
                except Exception as e:
                    log.warning("announce failed: %s", e)
