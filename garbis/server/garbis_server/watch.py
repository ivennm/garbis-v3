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
The Fortnite HUD reader (health, shield, heals: phases 3/5) feeds danger callouts in here (on_hud).

Am I in a Fortnite match at all? (2026-12-14: "you're nearly dead" during a movie.) A yes/no look every
config.FORTNITE_CHECK_S, and right away when the scene goes from OTHER / MENU to a game state or back. Callouts,
comments and chatty mode only while the last answer was yes and recent (in_fortnite()).

League of Legends: Wreck the Nexus on Roblox (2026-12-25): commentary from the game's own on-screen text
(league.py, look_league()), instead of the scene look.
"""
import asyncio
import io
import logging
import random
import time
from typing import Callable

from . import config, league
from .callouts import Callouts, Hud, best, line_for

log = logging.getLogger(__name__)

_GAME = ("PLAYING", "FIGHT", "WIN", "DEAD")   # scene states that mean "in a match" (if the Fortnite check agrees)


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
        self.fortnite = False              # the Fortnite check says I'm in it
        self.fortnite_at = -1e9            # when it last answered (monotonic)
        self.fortnite_nos = 0              # no's in a row while it said yes (off at config.FORTNITE_OFF_AFTER)
        self.league_at = -1e9              # when he last read this game's text on screen (monotonic)
        self.league_checked = -1e9
        self.league_team = ""              # "red" / "blue", read in the chat at the start of a match
        self.league_last = league.Read()   # the last read with a score
        self.league_match = False          # from the champion select to the result
        self.league_shot_at = -1e9         # the screenshot he read last (each one once)
        self.league_angle = 0              # where he is in config.LEAGUE_ANGLES
        self.league_ended = False          # the result (or my card) of this match was already said
        self.league_carded = False
        self._hud_wanted = False           # what sync_hud last told the app

    async def run(self):
        while True:
            await asyncio.sleep(1.0)
            try:
                await self.tick()
                self.sync_hud()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("watch: %s", e)

    def sync_hud(self):
        """Into a match or out of one (or the last yes got too old): the app starts or stops sending HUD crops."""
        wanted = self.in_fortnite()
        if wanted != self._hud_wanted:
            self._hud_wanted = wanted
            self.garbis._post_hud()

    async def tick(self):
        g = self.garbis
        now = time.monotonic()
        self._chatty_calm(now)
        if not g.switches.get("constant_watch") or not self.has_app():
            self.state, self.fight_streak = "", 0
            self.fortnite, self.fortnite_at, self.fortnite_nos = False, -1e9, 0   # turned back on: check first
            self.league_at = self.league_checked = -1e9
            return
        if not self.state and self.next_filler_at < now:
            self.next_filler_at = now + self._first_gap()       # just turned on: not straight away
        if g.comment_now:                                       # "garbis, do commentary": not in a minute, now
            g.comment_now, self.next_filler_at = False, now
        every = config.LEAGUE_EVERY_S if self.in_league() else config.SCENE_EVERY_CHATTY_S if g.switches.get("chatty") else config.SCENE_EVERY_S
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
        if self.in_league() and g.screenshot_at == self.league_shot_at:
            return                                               # no new screenshot yet
        self.last_look, self.league_shot_at = now, g.screenshot_at
        if self.in_league() or (not self.in_fortnite() and now - self.league_checked >= config.LEAGUE_CHECK_S):
            self.league_checked = now
            if await self.look_league(shot) or self.in_league():
                if g.brain.vision_due() and self._free():
                    await g.brain.refresh_vision()
                return
        image = await asyncio.to_thread(shrink, shot)
        if now - self.fortnite_at >= config.FORTNITE_CHECK_S or self.fortnite_nos:
            await self.check_fortnite(image)                     # (a no while in a match: ask again right away)
        t = time.monotonic()
        raw = await g.brain.scene(image)
        if not raw:
            return                                               # a screen question had the vision model: next time
        state, line = parse_scene(raw)
        log.info("watch: %s | %s (%.2f s)", state, line, time.monotonic() - t)
        if ((state in _GAME) != (self.state in _GAME) and self.state
                and time.monotonic() - self.fortnite_at >= config.FORTNITE_CHECK_S / 2):
            await self.check_fortnite(image)     # into a game or out of one: ask sooner (a movie "FIGHT": not every look)
        await self.on_scene(state, line)
        if g.brain.vision_due() and self._free():
            await g.brain.refresh_vision()                       # quiet moment: planned reload, not a crash

    def in_fortnite(self) -> bool:
        return self.fortnite and time.monotonic() - self.fortnite_at <= config.FORTNITE_CHECK_MAX_AGE_S

    # ---- League of Legends: Wreck the Nexus ----

    def in_league(self) -> bool:
        return time.monotonic() - self.league_at <= config.LEAGUE_MAX_AGE_S

    def game_notes(self) -> str:
        """What he knows about the game I'm in, for my questions."""
        return config.LEAGUE_NOTES if self.in_league() else ""

    async def look_league(self, shot: bytes) -> bool:
        """Reads the game's text and comments on it. False: nothing of this game on screen."""
        scene = self.garbis.brain.scene
        text = await scene(await asyncio.to_thread(league.text_image, shot), league.TEXT_PROMPT, 60)
        if not text:
            return False                                      # a screen question had the vision model
        read = league.parse(text, await asyncio.to_thread(league.blue_left, shot))
        if read.state == "SCORES" and not self.in_league():   # "MVP" alone: any website
            return False
        if not read.state:
            if not self.league_match or not self.in_league():
                return False
            # mid-match but no text read (2026-12-25: a whole match went by like that, silent): still the game?
            log.info("watch: League, couldn't read the screen: %r", text[:80])
            image = await asyncio.to_thread(shrink, shot)
            if "LEAGUE" not in (await scene(image, league.WHICH_PROMPT, 5)).upper():
                return False
            read.state = "PLAYING"
        if not self.in_league():
            log.info("watch: in League of Legends (Wreck the Nexus)")
        self.league_at = time.monotonic()
        self.fortnite = False
        if read.state in ("PLAYING", "DEAD"):
            read.enemies = await asyncio.to_thread(league.enemies_near, shot)
        log.info("watch: League %s %s", read.state, league.score_line(read, self.league_team) or "")
        card = None
        if read.state == "MENU" and not self.league_team:
            self.league_team = league.parse_team(
                await scene(await asyncio.to_thread(league.chat_image, shot), league.TEXT_PROMPT, 60))
            if self.league_team:
                log.info("watch: League, I'm on the %s team", self.league_team)
        elif read.state == "SCORES" and not self.league_carded:
            for image in await asyncio.to_thread(league.card_images, shot):     # both teams get a page: mine or not
                card = league.parse_card(await scene(image, league.TEXT_PROMPT, 40), config.LEAGUE_PLAYER)
                if card:
                    break
        await self.on_league(read, card)
        return True

    async def on_league(self, read: league.Read, card=None):
        """Something happened (kills, a death, a turret, the lead, the result): called right away. Nothing new: he
        keeps talking about the match every few seconds, from a different angle each time."""
        prev, last = self.state, self.league_last
        self.state = read.state
        self.league_match = read.state in ("MENU", "PLAYING", "DEAD")
        if read.clock is not None and (last.clock is None or read.clock < last.clock):       # a new match
            self.league_ended = self.league_carded = False
            last = league.Read()
        facts, now = [], time.monotonic()
        if read.state in ("WIN", "LOSS"):
            if not self.league_ended:
                self.league_ended = True
                facts.append("VICTORY, my team just won the match" if read.state == "WIN"
                             else "DEFEAT, my team just lost the match")
            self.league_team, self.league_last = "", league.Read()           # the next match can be the other side
        elif read.state == "SCORES":
            if card:
                self.league_carded = True
                facts.append(f"the match is over and I finished number {card[1]} on my team as {card[0]}"
                             + (", the MVP" if card[1] == 1 else ""))
        elif read.state != "MENU":
            if read.state == "DEAD" and prev != "DEAD":
                facts.append("I just died and I'm waiting to respawn")
            elif read.state == "PLAYING" and prev == "DEAD":
                facts.append("I just respawned and I'm heading back in")
            facts += [f for f in read.feed if f not in last.feed]             # still up from the last read: said
            facts += league.news(last, read, self.league_team)
            if (read.gold or 0) >= config.LEAGUE_AUGMENT_GOLD > (last.gold or 0):
                facts.append(f"I have {read.gold} gold, enough to buy an augment in base")
            if read.clock is not None:
                self.league_last = read
        event = bool(facts)
        if not event and (read.state not in ("PLAYING", "DEAD") or now < self.next_filler_at):
            return
        if event:
            angle = config.LEAGUE_NEWS_ANGLE
        else:
            angle = config.LEAGUE_ANGLES[self.league_angle % len(config.LEAGUE_ANGLES)]
            if read.state == "DEAD":
                facts.append("I'm dead, waiting to respawn")
            elif read.enemies >= 2:
                facts.append("a fight is going on right now")
        score = league.score_line(read if read.clock is not None else self.league_last, self.league_team)
        if score and read.state in ("PLAYING", "DEAD"):
            facts.append(score)
        elif not facts:
            facts.append("the match is going on")
        said = await self.comment(config.LEAGUE_PROMPT.replace("{angle}", angle), "; ".join(facts), event=event,
                                  fresh=read.state in ("WIN", "LOSS"), repeat=config.LEAGUE_REPEAT_WORDS)
        if said and not event:
            self.league_angle += 1

    async def check_fortnite(self, image: bytes):
        """ "Is this Fortnite?" on the vision model. A yes turns it on; off takes FORTNITE_OFF_AFTER no's in a row
        (one look in a match can say no). No answer (busy, or not YES / NO): keeps the last one until it's too old
        (in_fortnite())."""
        t = time.monotonic()
        raw = (await self.garbis.brain.scene(image, config.FORTNITE_CHECK_PROMPT)).strip().strip("*.!").upper()
        if not raw.startswith(("YES", "NO")):
            return
        yes, was, self.fortnite_at = raw.startswith("YES"), self.fortnite, time.monotonic()
        self.fortnite_nos = 0 if yes or not was else self.fortnite_nos + 1
        if yes or not was or self.fortnite_nos >= config.FORTNITE_OFF_AFTER:
            self.fortnite, self.fortnite_nos = yes, 0
        if self.fortnite != was:
            log.info("watch: %s (%.2f s)", "in a Fortnite match" if self.fortnite else "not in a Fortnite match",
                     time.monotonic() - t)
        if was and not self.fortnite:
            self.callouts.reset()          # left the match: nothing old carries into the next one
            self.pending = []

    async def on_scene(self, state: str, line: str):
        g = self.garbis
        now = time.monotonic()
        if state in _GAME and not self.in_fortnite():
            state = "OTHER"                # a movie scene the look called FIGHT: no comments, no chatty, no events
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

    async def comment(self, prompt: str, line: str, event: bool = False, fresh: bool = False,
                      repeat: int = 3) -> bool:
        """`fresh`: a match result, said even if it sounds like the last comment (it copied that one instead).
        `repeat`: a sentence sharing this many words in a row with a recent comment is dropped. True: he tried."""
        g = self.garbis
        if time.monotonic() < g.watch_quiet_until:
            return False
        wait_until = time.monotonic() + (config.WATCH_EVENT_WAIT_S if event else 0)
        while not self._free(lull=not event):
            if time.monotonic() >= wait_until:
                return False                                      # stale (an event) / not now (filler: next look)
            await asyncio.sleep(0.25)
        self.next_filler_at = time.monotonic() + self._gap()
        scene = line or "a game"
        squad = g.voices.squad() if getattr(g, "voices", None) is not None else []
        if squad:                                                 # phase 8: friends he recognised on the call
            scene += f" (my squad on the call: {', '.join(squad)})"
        prompt = prompt.replace("{scene}", scene)
        if fresh:
            g.recent_comments = []
        recent = getattr(g, "recent_comments", [])
        if recent:                                                # "looting like a pro" three times in one match
            prompt = prompt.rstrip("]") + config.WATCH_NO_REPEAT.format(said=" / ".join(recent)) + "]"
        await g.watch_comment(prompt, scene, repeat)
        return True

    async def on_hud(self, hud: Hud):
        """A HUD read (phase 3's reader, every ~0.5-1 s): danger callouts right away, pre-written, no LLM. They skip
        the filler cooldown; "garbis, quiet" still silences them; never over me or over his answer to me."""
        g = self.garbis
        if not g.switches.get("constant_watch") or self.state in ("MENU", "DEAD") or not self.in_fortnite():
            return                         # spectating shows a teammate's bars; a movie has no HUD (just colours)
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
        if lull and now - getattr(g, "last_talk_at", -1e9) < (
                config.LEAGUE_LULL_S if self.in_league() else config.WATCH_LULL_S):
            return False                  # filler waits for a lull, not a 1 s gap between my callouts to friends
        return (self.has_app() and g.turn is None and not g.mic_speaking and g.mode_status == "ready"
                and now - g.last_turn_end >= config.ANNOUNCE_GAP_S and now >= g.hold_until
                and now >= g.followup_until                      # mid-conversation: it's my turn to talk
                and not (g.voices is not None and g.voices.learning is not None))

    def _gap(self) -> float:
        if self.in_league():
            return random.uniform(*config.LEAGUE_FILLER_S)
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
