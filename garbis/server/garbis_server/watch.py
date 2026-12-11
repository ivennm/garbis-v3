"""
Constant watch (2026-12-10, BIG_UPDATE_PLAN.md §2, phase 6): while the switch is on, Garbis looks at the latest
screenshot every few seconds (the vision model, ~1.2 s at 1280 px) and gets one line of what's going on:

    "FIGHT | building a ramp while being shot at"

From that he decides whether to say something:
  - an event (a win, a death) is said right away, whatever the cooldown;
  - filler (a quick reaction) waits: 1-10 minutes normally, ~20 s in chatty mode; never in menus or off-game;
  - nothing while I'm talking, while he's busy, or for a few minutes after "garbis, quiet".
Comments are event turns: not stored in memory, logged as [callout].

It also drives chatty mode by itself (phase 7): on after a few fights in a row, off once it's calm again.
The Fortnite HUD reader (health, shield, heals: phases 3/5) will feed events in here too.
"""
import asyncio
import io
import logging
import random
import time
from typing import Callable

from . import config
from .callouts import Callouts, Hud, best, line_for

log = logging.getLogger(__name__)


def shrink(jpeg: bytes, width: int = config.SCENE_WIDTH) -> bytes:
    """The app's 1920 px screenshot at `width` px (fewer image tokens: ~1.2 s a look instead of ~2.2 s)."""
    from PIL import Image
    img = Image.open(io.BytesIO(jpeg))
    if img.width <= width:
        return jpeg
    img = img.convert("RGB").resize((width, round(img.height * width / img.width)), Image.BILINEAR)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=80)
    return out.getvalue()


def parse_scene(raw: str) -> tuple[str, str]:
    """ "FIGHT | building a ramp" -> ("FIGHT", "building a ramp"). Anything else -> ("OTHER", text): quiet."""
    line = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")
    if line.upper().startswith("STATE"):             # the template word copied back: "STATE | PLAYING (...)"
        line = line[5:].strip(" :|")
    state, sep, rest = line.partition("|")
    state = state.strip().strip("*[]:").upper()
    if sep and state in config.SCENE_STATES:
        return state, rest.strip().strip('"').rstrip(".")
    for s in config.SCENE_STATES:                   # "FIGHT: building a ramp" / "FIGHT - ..."
        if line.upper().startswith(s):
            return s, line[len(s):].strip(" :-|").rstrip(".")
    return "OTHER", line


class Watcher:
    def __init__(self, garbis, has_app: Callable[[], bool]):
        self.garbis = garbis
        self.has_app = has_app
        self.state = ""                  # last scene state ("" = not watching)
        self.line = ""
        self.last_look = -1e9
        self.next_filler_at = 0.0
        self.fight_streak = 0
        self._warned = False
        self.menu_streak = 0
        self.callouts = Callouts()        # phase 5: HUD reads -> danger callouts (on_hud)
        self.pending: list = []           # callouts.Event waiting for a moment to be said
        self._last_callout = ""
        self._speaking_callout = False

    async def run(self):
        while True:
            await asyncio.sleep(1.0)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("watch: %s", e)

    async def tick(self):
        g = self.garbis
        now = time.monotonic()
        self._chatty_calm(now)
        if not g.switches.get("constant_watch") or not self.has_app():
            self.state, self.fight_streak = "", 0
            return
        if not self.state and self.next_filler_at < now:
            self.next_filler_at = now + self._first_gap()       # just turned on: not straight away
        every = config.SCENE_EVERY_CHATTY_S if g.switches.get("chatty") else config.SCENE_EVERY_S
        if now - self.last_look < every:
            return
        shot = g.screenshot
        if shot is None or now - g.screenshot_at > config.SCENE_MAX_AGE_S:
            return                                               # screen vision off, or the app stopped sending
        if g.brain.mode != config.WATCH_MODE or g.mode_status != "ready" or g.turn is not None and g.turn.vision:
            return
        if not g.brain.vision_fits():
            if not self._warned:
                log.warning("watch: the talking model and the vision model don't fit together; no scene looks")
                self._warned = True
            return
        self.last_look = now
        image = await asyncio.to_thread(shrink, shot)
        t = time.monotonic()
        raw = await g.brain.scene(image)
        if not raw:
            return                                               # a screen question had the vision model: next time
        state, line = parse_scene(raw)
        log.info("watch: %s | %s (%.2f s)", state, line, time.monotonic() - t)
        await self.on_scene(state, line)
        if g.brain.vision_due() and self._free():
            await g.brain.refresh_vision()                       # quiet moment: planned reload, not a crash

    async def on_scene(self, state: str, line: str):
        g = self.garbis
        now = time.monotonic()
        prev, self.state, self.line = self.state, state, line
        self.menu_streak = self.menu_streak + 1 if state == "MENU" else 0
        if state in ("WIN", "DEAD") or self.menu_streak == 2:
            self.callouts.reset()          # match over / really in the lobby (one MENU look can be the in-game map)
        if state == "FIGHT":
            self.fight_streak += 1
            g.chatty_busy_at = now
            if self.fight_streak >= config.CHATTY_FIGHT_LOOKS and not g.switches.get("chatty"):
                g.set_switch("chatty", True, by="auto")           # silently: a big fight, he talks more
        else:
            self.fight_streak = 0
        if prev == "FIGHT" and state == "PLAYING":                # a fight just ended: a good moment for a word
            self.next_filler_at = min(self.next_filler_at, now + config.FILLER_MIN_S / 4)
        if state in config.WATCH_EVENT_PROMPTS and prev in ("PLAYING", "FIGHT"):
            await self.comment(config.WATCH_EVENT_PROMPTS[state], line, event=True)
            return
        if state in config.SCENE_QUIET or now < self.next_filler_at:
            return
        await self.comment(config.WATCH_COMMENT_PROMPT, line)

    async def comment(self, prompt: str, line: str, event: bool = False):
        g = self.garbis
        if time.monotonic() < g.watch_quiet_until:
            return
        wait_until = time.monotonic() + (config.WATCH_EVENT_WAIT_S if event else 0)
        while not self._free(lull=not event):
            if time.monotonic() >= wait_until:
                return                                            # stale (an event) / not now (filler: next look)
            await asyncio.sleep(0.25)
        self.next_filler_at = time.monotonic() + self._gap()
        scene = line or "a game"
        squad = g.voices.squad() if getattr(g, "voices", None) is not None else []
        if squad:                                                 # phase 8: friends he recognised on the call
            scene += f" (my squad on the call: {', '.join(squad)})"
        prompt = prompt.replace("{scene}", scene)
        recent = getattr(g, "recent_comments", [])
        if recent:                                                # "looting like a pro" three times in one match
            prompt = prompt.rstrip("]") + config.WATCH_NO_REPEAT.format(said=" / ".join(recent)) + "]"
        await g.watch_comment(prompt, scene)

    async def on_hud(self, hud: Hud):
        """A HUD read (phase 3's reader, every ~0.5-1 s): danger callouts right away, pre-written, no LLM. They skip
        the filler cooldown; "garbis, quiet" still silences them; never over me or over his answer to me."""
        g = self.garbis
        if not g.switches.get("constant_watch") or self.state in ("MENU", "DEAD"):
            return                                                # spectating shows a teammate's bars
        if "" in hud.teammates:                                   # the bar has no name: my one friend on the call
            squad = g.voices.squad() if getattr(g, "voices", None) is not None else []
            hud.teammates[squad[0] if len(squad) == 1 else config.MATE_FALLBACK] = hud.teammates.pop("")
        self.pending += self.callouts.update(hud)
        if self._speaking_callout or not self.pending:
            return
        self._speaking_callout = True
        try:
            wait_until = time.monotonic() + config.CALLOUT_WAIT_S
            while not self._free(callout=True):
                if time.monotonic() >= wait_until:
                    break
                await asyncio.sleep(0.05)
            while self.pending:
                now = time.monotonic()
                event = best(self.pending, now)
                burst, self.pending = self.pending, []
                if event is None or not self._free(callout=True) or now < g.watch_quiet_until:
                    return                                        # stale, or I'm talking: old news, dropped
                for e in burst:                                   # merged into the one that matters most
                    self.callouts.mark_said(e)
                line = line_for(event, g.brain.mode, self._last_callout)
                self._last_callout = line
                await g.callout(line)                             # newer events piled up meanwhile: loop
        finally:
            self._speaking_callout = False

    def _free(self, callout: bool = False, lull: bool = False) -> bool:
        g = self.garbis
        now = time.monotonic()
        if callout:                                              # danger: no gaps, only never over me / him
            return (self.has_app() and g.turn is None and not g.mic_speaking and g.mode_status == "ready"
                    and not (g.voices is not None and g.voices.learning is not None))
        if lull and now - getattr(g, "last_talk_at", -1e9) < config.WATCH_LULL_S:
            return False                  # filler waits for a lull, not a 1 s gap between my callouts to friends
        return (self.has_app() and g.turn is None and not g.mic_speaking and g.mode_status == "ready"
                and now - g.last_turn_end >= config.ANNOUNCE_GAP_S and now >= g.hold_until
                and now >= g.followup_until                      # mid-conversation: it's my turn to talk
                and not (g.voices is not None and g.voices.learning is not None))

    def _gap(self) -> float:
        if self.garbis.switches.get("chatty"):
            return config.FILLER_CHATTY_S
        return random.uniform(config.FILLER_MIN_S, config.FILLER_MAX_S)

    def _first_gap(self) -> float:
        return config.FILLER_CHATTY_S if self.garbis.switches.get("chatty") else config.FILLER_MIN_S

    def _chatty_calm(self, now: float):
        """Chatty he turned on himself goes off once nothing's happened for a while (silently)."""
        g = self.garbis
        if g.switches.get("chatty") and g.chatty_auto and now - g.chatty_busy_at > config.CHATTY_CALM_S:
            g.set_switch("chatty", False, by="auto")
