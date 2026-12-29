"""
Keeps the talking model loaded, so the first reply is never the slow one, and says "I'm online" once it is.

2026-12-28: the app connected while the 3060 PC was still booting. The one load tried then (brain.wake) failed, nothing
tried again, and the first reply took 17 s (10.5 s of it loading the model). Now a loop watches Ollama:

  - the brain PC came (back) on      -> load the model and read the prompt at once, app open or not
  - an app is open, model not loaded -> the same (Ollama drops it after OLLAMA_KEEP_ALIVE without a question)
  - an app was opened, or the PC came back while one is open -> "I'm online", only after the model is ready

The line is pre-written, not a prompt to the model: nothing goes in his memory, and hearing it means he's ready.
"""
import asyncio
import logging
import time
from typing import Callable

from . import config

log = logging.getLogger(__name__)


class Ready:
    def __init__(self, garbis, has_app: Callable[[], bool]):
        self.g = garbis
        self.has_app = has_app
        self.up: bool | None = None          # Ollama answered last time (None: not asked yet)
        self.ready = False                   # the talking model was loaded at the last check
        self.load_wanted = False             # the PC came back: load even with no app open
        self.greet_at: float | None = None   # monotonic: "I'm online" is owed since then
        self.device: str | None = None       # the active app's device
        self.seen: dict[str, float] = {}     # device -> monotonic time it was last the active one
        self._kick = asyncio.Event()

    def on_app(self, conn):
        """The active app changed (None: the last one left). A short drop of the connection isn't "opened"."""
        now = time.monotonic()
        if self.device is not None:
            self.seen[self.device] = now
        self.device = None if conn is None else str(getattr(conn, "device_name", ""))
        self.greet_at = None
        if self.device is not None:
            last = self.seen.get(self.device)
            if last is None or now - last >= config.ONLINE_AGAIN_S:
                self.greet_at = now
            self._kick.set()

    async def run(self):
        while True:
            self._kick.clear()
            try:
                await self.check()
            except Exception:
                log.exception("ready: check failed")
            if not self.ready:
                wait = config.READY_RETRY_S
            else:
                wait = 1.0 if self.greet_at is not None else config.READY_CHECK_S
            try:
                await asyncio.wait_for(self._kick.wait(), wait)
            except asyncio.TimeoutError:
                pass

    async def check(self):
        g, brain = self.g, self.g.brain
        if g.mode_status != "ready" or brain.vision_used or brain.vision_lock.locked():
            return                           # a mode switch or a look is moving models around; it puts them back
        try:
            self.ready = await asyncio.wait_for(brain.loaded(), config.READY_TIMEOUT_S)
        except Exception as e:
            if self.up is not False:
                log.warning("ready: Ollama isn't answering (%s); trying every %d s",
                            e or type(e).__name__, config.READY_RETRY_S)
            self.up = self.ready = False
            return
        if self.up is False:
            log.info("ready: Ollama is back")
            self.load_wanted = True
            if self.has_app():               # from now: "I can't reach my brain" meanwhile doesn't count as talking
                self.greet_at = time.monotonic()
        self.up = True
        if not self.ready:
            if not (self.load_wanted or self.has_app()) or g.turn is not None:   # a reply is loading it already
                return
            started = time.monotonic()
            try:
                await asyncio.wait_for(brain.load(), config.READY_LOAD_S)
            except Exception as e:
                log.warning("ready: couldn't load the model (%s); trying again", e or type(e).__name__)
                return
            self.ready = True
            log.info("ready: model loaded in %.1f s", time.monotonic() - started)
        self.load_wanted = False
        await self._greet()

    async def _greet(self):
        g = self.g
        if self.greet_at is None or not self.has_app():
            return
        if g.last_turn_end > self.greet_at:  # he has already talked since: no need to say it
            self.greet_at = None
            return
        if g.turn is not None or g.mic_speaking or g.mode_status != "ready":
            return
        self.greet_at = None
        await g.online()
