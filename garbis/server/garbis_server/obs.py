"""
OBS (CONTROL_PLAN.md step 1, 2026-12-28): scenes by voice, starting and ending the stream, the muted-mic warning.

    "garbis, switch to BRB" / "change the scene to just chatting" / "go back to the last scene"
    "garbis, what scene am I on?" / "what scenes do I have?"
    "garbis, start the stream" -> "Go live on stream starting?" -> "yes"      (that scene is put up first)
    "garbis, end the stream" -> "Are you sure?" -> "yes" -> the "stream over" scene, 10 s, then it ends

Obs      the connection: OBS's own WebSocket server (obs-websocket 5, port 4455). Reconnects quietly forever;
         without OBS everything else carries on.
parse()  spots a scene command (no model). Without the word "scene" it only counts when the name really is one of
         my scenes, so "garbis, go to sleep" stays talk.
find()   what I said -> my scene names, forgiving about how whisper writes them ("be right back" = "BRB").
Scenes   carries a command out, and asks "which one?" when two scenes fit.
MicGuard "your mic's muted on stream": live, muted, and I've been talking (not to him) for a while.
"""
import asyncio
import base64
import difflib
import hashlib
import json
import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional

import websockets

from . import config

log = logging.getLogger(__name__)


# =========================================================
# Connection
# =========================================================
class ObsError(Exception):
    """OBS isn't there, or said no."""


def auth_string(password: str, salt: str, challenge: str) -> str:
    def b64sha(s: str) -> str:
        return base64.b64encode(hashlib.sha256(s.encode()).digest()).decode()
    return b64sha(b64sha(password + salt) + challenge)


_MIC_KINDS = ("wasapi_input_capture", "coreaudio_input_capture", "pulse_input_capture")


class Obs:
    def __init__(self, host: str = config.OBS_HOST, port: int = config.OBS_PORT, password: str = config.OBS_PASSWORD):
        self.url = f"ws://{host}:{port}"
        self.password = password
        self.connected = asyncio.Event()
        self.scenes: list[str] = []             # as in OBS, top first; kept while OBS is off
        self._ws = None
        self._ids = 0
        self._waiting: dict[str, asyncio.Future] = {}
        self._kick = asyncio.Event()
        self._said = ""                         # the last problem logged (each one once)

    async def run(self):
        while True:
            self._kick.clear()
            wait = config.OBS_RETRY_S
            try:
                async with websockets.connect(self.url, open_timeout=config.OBS_TIMEOUT_S, max_size=8_000_000,
                                              proxy=None) as ws:
                    await self._session(ws)
                self._problem("OBS closed the connection")
            except websockets.ConnectionClosed as e:
                code = e.rcvd.code if e.rcvd else None
                if code == 4009:
                    self._problem("wrong password (OBS_PASSWORD in server/.env)")
                    wait = config.OBS_RETRY_S * 4
                else:
                    self._problem(f"connection lost ({code})")
            except (OSError, asyncio.TimeoutError, websockets.WebSocketException, ObsError, ValueError, KeyError) as e:
                self._problem(f"not reachable ({type(e).__name__})")
            finally:
                self.connected.clear()
                self._ws = None
                for fut in self._waiting.values():
                    if not fut.done():
                        fut.set_exception(ObsError("connection lost"))
                self._waiting.clear()
            try:
                await asyncio.wait_for(self._kick.wait(), wait)
            except asyncio.TimeoutError:
                pass

    def _problem(self, what: str):
        if what != self._said:
            log.warning("obs: %s; trying again quietly", what)
        self._said = what

    async def _session(self, ws):
        hello = json.loads(await asyncio.wait_for(ws.recv(), config.OBS_TIMEOUT_S))["d"]
        identify = {"rpcVersion": 1, "eventSubscriptions": 0}
        if hello.get("authentication"):
            a = hello["authentication"]
            identify["authentication"] = auth_string(self.password, a["salt"], a["challenge"])
        await ws.send(json.dumps({"op": 1, "d": identify}))
        if json.loads(await asyncio.wait_for(ws.recv(), config.OBS_TIMEOUT_S))["op"] != 2:
            raise ObsError("not identified")
        self._ws, self._said = ws, ""
        self.connected.set()
        log.info("obs: connected (%s)", self.url)
        names = asyncio.ensure_future(self._learn_scenes())
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("op") == 7:
                    fut = self._waiting.pop(msg["d"]["requestId"], None)
                    if fut and not fut.done():
                        fut.set_result(msg["d"])
        finally:
            names.cancel()

    async def _learn_scenes(self):
        try:
            await self.scene_list()
            log.info("obs: %d scenes: %s", len(self.scenes), ", ".join(self.scenes))
        except ObsError as e:
            log.warning("obs: couldn't read the scenes (%s)", e)

    async def ready(self) -> bool:
        """Connected, or connected within a moment (OBS was just opened)."""
        if not self.connected.is_set():
            self._kick.set()
            try:
                await asyncio.wait_for(self.connected.wait(), config.OBS_WAIT_S)
            except asyncio.TimeoutError:
                return False
        return True

    async def request(self, kind: str, **data) -> dict:
        ws = self._ws
        if ws is None:
            raise ObsError("not connected")
        self._ids += 1
        rid = str(self._ids)
        fut = self._waiting[rid] = asyncio.get_running_loop().create_future()
        try:
            await ws.send(json.dumps({"op": 6, "d": {"requestType": kind, "requestId": rid, "requestData": data}}))
            d = await asyncio.wait_for(fut, config.OBS_TIMEOUT_S)
        except (websockets.ConnectionClosed, asyncio.TimeoutError) as e:
            raise ObsError(f"{kind}: {type(e).__name__}") from e
        finally:
            self._waiting.pop(rid, None)
        status = d["requestStatus"]
        if not status.get("result"):
            raise ObsError(f"{kind}: {status.get('comment') or status.get('code')}")
        return d.get("responseData") or {}

    # ---- what the rest uses ----
    async def scene_list(self) -> str:
        """Refreshes `scenes` and returns the one that's live."""
        d = await self.request("GetSceneList")
        self.scenes = [s["sceneName"] for s in reversed(d["scenes"])]        # OBS sends them bottom first
        return d.get("currentProgramSceneName") or ""

    async def set_scene(self, name: str):
        await self.request("SetCurrentProgramScene", sceneName=name)

    async def live(self) -> bool:
        return bool((await self.request("GetStreamStatus")).get("outputActive"))

    async def set_live(self, on: bool) -> bool:
        """Starts or ends the stream. OBS says OK before Twitch has answered, so this waits until it's really so."""
        await self.request("StartStream" if on else "StopStream")
        end = time.monotonic() + config.OBS_STREAM_WAIT_S
        while await self.live() != on:
            if time.monotonic() > end:
                return False
            await asyncio.sleep(config.OBS_STREAM_CHECK_S)
        return True

    async def mics(self) -> list[str]:
        """My mic in OBS: OBS_MIC_INPUT, else every microphone source. By kind, not OBS's Mic/Aux slots: mine is a
        source called "mic" while the Mic/Aux one stays muted, and StreamElements fills the other slots with
        wrappers that aren't audio (2026-12-28)."""
        if config.OBS_MIC_INPUT:
            return [config.OBS_MIC_INPUT]
        inputs = (await self.request("GetInputList")).get("inputs", [])
        return [i["inputName"] for i in inputs if str(i.get("inputKind", "")).startswith(_MIC_KINDS)]

    async def mic_muted(self) -> bool:
        """Every mic is muted (one open mic is enough for viewers to hear me)."""
        mics = await self.mics()
        for name in mics:
            if not (await self.request("GetInputMute", inputName=name)).get("inputMuted"):
                return False
        return bool(mics)


# =========================================================
# What I said -> a scene
# =========================================================
_NUMBERS = dict(zip("one two three four five six seven eight nine ten".split(), map(str, range(1, 11))))
_ARTICLES = {"the", "my", "a", "our", "scene", "scenes"}
_SMALL = _ARTICLES | {"screen", "soon"}


def _clean(text: str) -> str:
    return " ".join(re.sub(r"[^\w ]+", " ", text.lower().replace("’", "'").replace("'", "")).replace("_", " ").split())


def _stem(word: str) -> str:
    w = re.sub(r"(?:ing|s|e)$", "", word) if len(word) > 3 else word
    return w[:-1] if len(w) > 3 and w[-1] == w[-2] else w                     # chatting -> chatt -> chat


def words(name: str) -> list[str]:
    t = f" {_clean(name)} ".replace(" be right back ", " brb ").replace(" b r b ", " brb ")
    t = t.replace(" ending ", " over ")                                       # "stream over"
    all_words = [_NUMBERS.get(w, w) for w in t.split()]
    return [_stem(w) for w in all_words if w not in _SMALL] or all_words      # a scene just called "Scene"


def score(said: str, scene: str) -> float:
    a, b = words(said), words(scene)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    raw = set(_clean(said).split()) - _ARTICLES
    if raw and raw <= set(_clean(scene).split()):
        return 0.97      # "fortnite" -> "Fortnite + Cam"; the very word beats a similar one ("chatting", "chat")
    if set(a) <= set(b):
        return 0.9
    if set(b) <= set(a):
        return 0.75                                         # "the game with chat" -> "Game"
    one, two = "".join(a), "".join(b)
    close = difflib.SequenceMatcher(None, one, two).ratio()
    if close >= 0.83 and min(len(one), len(two)) >= 6:      # one letter off: "webcam" -> "wemcam"
        return max(0.86, close * 0.95)
    return close * 0.95 if close >= 0.8 else 0.0


SURE, MAYBE = 0.85, 0.7      # without / with the word "scene"


def find(said: str, scenes: list[str], least: float = MAYBE) -> list[str]:
    """The scenes I may mean, best first: one = that's it, several = ask, none = no such scene."""
    scored = sorted(((score(said, s), s) for s in scenes), key=lambda x: -x[0])
    if not scored or scored[0][0] < least:
        return []
    best = scored[0][0]
    if best == 1.0:
        return [scored[0][1]]
    return [s for n, s in scored if n >= best - 0.05]


def usual(names: tuple, scenes: list[str]) -> str:
    """My scene for a moment (config.OBS_START_SCENES / OBS_END_SCENES), "" if I have none like that."""
    return next((hit[0] for hit in (find(n, scenes, SURE) for n in names) if hit), "")


def spoken(scene: str) -> str:
    return " ".join(re.sub(r"[^\w&+' ]+", " ", scene).replace("_", " ").split()) or "that scene"


# =========================================================
# Spotting a command
# =========================================================
@dataclass
class Ask:
    kind: str                # "go_live" | "end_stream" | "switch" | "back" | "choose" | "current" | "list"
    name: str = ""
    explicit: bool = False   # said "scene" or "OBS": surely about OBS


_WAKE = re.compile(rf"^(?:(?:hey|yo|okay|ok) )?{config.WAKE_WORD} |(?: |^){config.WAKE_WORD}$")
# 2026-12-29: "no, hey garbis, end the stream" wasn't seen as a command, and the chat model said "Stream ended."
_LEAD = re.compile(rf"^(?:(?:no|oh|um|uh|so|and|wait|well|alright|yeah|sorry|please) )+(?=(?:(?:hey|yo|okay|ok) )?{config.WAKE_WORD} )")
_POLITE = r"(?:(?:can you|could you|would you|will you|please|go ahead and|now|okay|ok|just|quickly|lets|let us) )*"
_TAIL = re.compile(r"(?: (?:please|for me|now|right now|real quick|quickly|again|on obs|in obs|on stream))+$")
_WHAT = r"(?:me|us|it|this|things|obs|(?:the |my )?stream|(?:the |my )?scenes?)"
_SWITCH = re.compile(rf"^{_POLITE}(?:switch|change|swap|cut|go|move|flip|take|bring|put|set|get) (?:{_WHAT} )?"
                     rf"(?:(?:over|back) )*(?:to|on|onto) (?P<x>.+)$")
_SHOW = re.compile(rf"^{_POLITE}(?:show|put up|pull up|bring up|open|turn on|use|load|start) (?:(?:me|us) )?"
                   rf"(?P<x>.+ scene)$")
_BACK = re.compile(rf"^{_POLITE}(?:(?:switch|change|go|put it|take us|take me) )(?:back )?(?:(?:to|on) )?"
                   rf"(?:the )?(?:last|previous|old|other) scene$|^{_POLITE}(?:switch|change) (?:the |my )?scenes? back$")
_CHOOSE = re.compile(rf"^{_POLITE}(?:switch|change|swap) (?:the |my )?scenes?$")
_CURRENT = re.compile(r"^(?:what|which)(?:s| is)? (?:my |the )?(?:current |obs )?scene(?: (?:am i|are we)(?: on| in| at)?"
                      r"| is (?:live|up|on|active)| right now| now)*$")
_LIST = re.compile(r"^(?:(?:what|which) (?:obs )?scenes (?:do i have|are there|have i got|can you (?:use|switch to))|"
                   r"(?:list|read|tell me|what are|name)(?: me)? (?:all )?(?:of )?(?:my |the )?(?:obs )?scenes)$")
_STREAM = r"(?:the |my |our |this )?(?:live ?)?stream"
_STREAM_TAIL = re.compile(r"(?: (?:on twitch|for (?:today|tonight|the (?:day|night))|in (?:a|\w+)(?: \w+)? seconds?|please|for me|now|right now|again|on obs|in obs))+$")
_GO_LIVE = re.compile(rf"^{_POLITE}(?:(?:start|begin|launch|fire up|turn on)(?: up)? (?:{_STREAM}|(?:live ?)?streaming)|"
                      rf"(?:start|turn) {_STREAM} (?:up|on)|(?:go|(?:take|put|get|bring) (?:us|me)) live)$")
_END_STREAM = re.compile(rf"^{_POLITE}(?:(?:stop|end|finish|kill|cut|shut down|shut off|turn off|close) "
                         rf"(?:{_STREAM}|(?:live ?)?streaming)|(?:shut|turn|cut) {_STREAM} (?:down|off)|"
                         r"(?:go|take (?:us|me)) offline)$|^and (?:the |my )?stream$")      # whisper's "end stream"
# the whole phrase has to be a yes: he hears bits of talk too, and this can't be undone. "Okay" alone isn't one.
_YES = r"(?:yes|yeah|yep|yup|yea|sure|absolutely|definitely|do it|go ahead|go for it|go live|start it|end it|im sure)"
_IS_YES = re.compile(rf"^(?:(?:okay|ok|um|uh|oh) )*{_YES}(?: (?:{_YES}|please|now|sir|man|bro|dude|lets go))*$")
_IS_NO = re.compile(r"^(?:(?:okay|ok|um|uh|oh) )*(?:no|nope|nah|not|dont|do not|never ?mind|cancel|wait|hold on|stop|forget it)\b")


_ABOUT_STREAM = re.compile(r"\b(?:start|begin|end|stop|finish|kill|cut|shut|turn|close|and)\b.*\bstream(?:ing)?\b|"
                           r"\bstream (?:over|off|down|end|stop)\b|\bgo (?:live|offline)\b")
_ASKS_ABOUT = re.compile(r"^(?:when|why|how|did|do|does|is|are|was|should|who|where|if)\b")
_CLAIMS_STREAM = re.compile(r"(?i)\bstream(?:['’]s| is| has)?(?: now| been)? (?:over|end(?:s|ed|ing)?|stopp(?:ed|ing)|off(?:line)?|live|start(?:s|ed|ing)?)\b|"
                            r"\b(?:end|stopp|start)(?:ed|ing) (?:the |your )?stream\b|\b(?:we|you)(?:['’]re| are) (?:now )?(?:live|offline)\b")


def claims_stream(said: str, reply: str) -> bool:
    """The chat model says it started or ended the stream after something like a request to. It can't: only _set_live does."""
    asked = _WAKE.sub("", _LEAD.sub("", _clean(said))).strip()
    return bool(_ABOUT_STREAM.search(asked) and not _ASKS_ABOUT.match(asked) and _CLAIMS_STREAM.search(reply))


def sure_owner(voices, who) -> bool:
    """My learned voice, positively. Unsure isn't enough here (other commands let that through)."""
    return bool(voices is not None and voices.knows_owner and who is not None and who.owner)


# what a scene is usually called: enough to say "I can't reach OBS" when he has never seen my list
_USUAL = {tuple(words(w)) for w in ("brb", "just chatting", "starting soon", "ending", "intro", "outro", "intermission")}


def parse(text: str, scenes: list[str]) -> Optional[Ask]:
    phrase = _WAKE.sub("", _LEAD.sub("", _clean(text))).strip()
    stream = _STREAM_TAIL.sub("", phrase)
    if _GO_LIVE.match(stream):
        return Ask("go_live")
    if _END_STREAM.match(stream):
        return Ask("end_stream")
    explicit = re.search(r"\b(?:scenes?|obs)\b", phrase) is not None
    phrase = _TAIL.sub("", phrase)
    for kind, pattern in (("current", _CURRENT), ("list", _LIST), ("back", _BACK), ("choose", _CHOOSE)):
        if pattern.match(phrase):
            return Ask(kind, explicit=True)
    m = _SWITCH.match(phrase) or _SHOW.match(phrase)
    if not m:
        return None
    name = m.group("x")
    if name.endswith(" mode"):                              # "switch to regular mode" is his, not OBS's
        return None
    if explicit or find(name, scenes, SURE) or (not scenes and tuple(words(name)) in _USUAL):
        return Ask("switch", name, explicit)
    return None


# =========================================================
# Doing it
# =========================================================
class Scenes:
    def __init__(self, obs: Obs, garbis):
        self.obs = obs
        self.g = garbis
        self.previous = ""                   # the scene before his last switch
        self.options: list[str] = []         # "Which one?" was asked
        self.options_until = 0.0
        self.ending: Optional[asyncio.Event] = None      # the "stream over" countdown; set = called off
        self.confirm: Optional[bool] = None  # "Go live?" (True) / "End the stream?" (False) was asked

    def parse(self, text: str) -> Optional[Ask]:
        return parse(text, self.obs.scenes)

    # ---- "Which one, Game or Game with chat?" ----
    def awaiting(self) -> bool:
        if self.ending is not None and not self.ending.is_set():
            return True
        return (bool(self.options) or self.confirm is not None) and time.monotonic() < self.options_until

    def answer(self, text: str) -> Optional[str]:
        """My answer to "which one?": a scene, "" for never mind, None if it isn't an answer. To "go live?": "yes"."""
        said = _WAKE.sub("", _clean(text)).strip()
        if self.ending is not None:              # I'm saying goodbye now: only "garbis, wait" calls it off
            return "" if said != _clean(text) and _IS_NO.match(said) else None
        if self.confirm is not None:
            return "yes" if _IS_YES.match(said) else "" if _IS_NO.match(said) else None
        if re.match(r"^(?:no|nope|never ?mind|nothing|none|neither|cancel|forget it)\b", said):
            return ""
        nth = re.match(r"^(?:the )?(first|second|third|last)(?: one)?$", said)
        if nth:
            i = {"first": 0, "second": 1, "third": 2, "last": -1}[nth.group(1)]
            return self.options[i] if i < len(self.options) else None
        said = re.sub(r"^(?:(?:the|to|go to|switch to|um|uh) )+|(?: one| please)+$", "", said)
        hit = find(said, self.options, SURE)
        return hit[0] if len(hit) == 1 else None

    async def pick(self, scene: str):
        self.options = []
        if self.ending is not None:
            self.ending.set()
            return
        if self.confirm is not None:
            on, self.confirm = self.confirm, None
            if scene == "yes":
                await self._do(lambda: self._set_live(on))
            else:
                await self._say(config.OBS_STREAM_NO_LINES)
            return
        if not scene:
            await self._say(config.OBS_NEVER_MIND_LINES)
            return
        await self._do(lambda: self._switch(scene))

    # ---- commands ----
    async def run(self, text: str, who=None):
        self.options, self.confirm = [], None
        ask = self.parse(text)
        if ask is not None and ask.kind in ("go_live", "end_stream"):
            if not sure_owner(self.g.voices, who):
                known = self.g.voices is not None and self.g.voices.knows_owner
                await self._say(config.PC_UNSURE_LINES if known else config.PC_LEARN_FIRST_LINES)
                return
            await self._do(lambda: self._ask_live(ask.kind == "go_live"))
        elif ask is not None:
            await self._do(lambda: self._carry_out(ask))

    async def _do(self, action: Callable):
        if not await self.obs.ready():
            await self._say(config.OBS_OFFLINE_LINES)
            return
        try:
            await action()
        except ObsError as e:
            log.warning("obs: %s", e)
            await self._say(config.OBS_FAILED_LINES)

    async def _carry_out(self, ask: Ask):
        now = await self.obs.scene_list()                    # fresh: I may have renamed or added one
        if ask.kind == "current":
            await self._say(config.OBS_CURRENT_LINES, scene=spoken(now))
        elif ask.kind == "list":
            await self._say(config.OBS_LIST_LINES, scenes=self._names(self.obs.scenes, "and"))
        elif ask.kind == "choose":
            await self._which([s for s in self.obs.scenes if s != now])
        elif ask.kind == "back":
            if self.previous in self.obs.scenes and self.previous != now:
                await self._switch(self.previous, now)
            else:
                await self._which([s for s in self.obs.scenes if s != now])
        else:
            hits = find(ask.name, self.obs.scenes)
            if len(hits) == 1:
                await self._switch(hits[0], now)
            elif hits:
                await self._which(hits)
            else:
                await self._say(config.OBS_UNKNOWN_LINES, scenes=self._names(self.obs.scenes, "and"))

    async def _switch(self, scene: str, now: Optional[str] = None):
        now = await self.obs.scene_list() if now is None else now
        if scene == now:
            await self._say(config.OBS_ALREADY_LINES, scene=spoken(scene))
            return
        await self.obs.set_scene(scene)
        self.previous = now
        log.info("obs: scene %r -> %r", now, scene)
        await self._say(config.OBS_SWITCHED_LINES, scene=spoken(scene))

    async def _ask_live(self, on: bool):
        if self.ending is not None:
            return                                           # it's ending already
        if await self.obs.live() == on:
            await self._say(config.OBS_ALREADY_LIVE_LINES if on else config.OBS_NOT_LIVE_LINES)
            return
        now = await self.obs.scene_list()
        scene = spoken(usual(config.OBS_START_SCENES, self.obs.scenes) or now)
        muted = on and await self.obs.mic_muted()
        self.confirm = on
        self.options_until = time.monotonic() + 60
        await self._say(config.OBS_GO_LIVE_MUTED_LINES if muted else config.OBS_GO_LIVE_LINES if on
                        else config.OBS_END_LINES, scene=scene)
        self.options_until = time.monotonic() + config.OBS_ANSWER_S

    async def _set_live(self, on: bool):
        if await self.obs.live() != on:
            before = await self._put_up(config.OBS_START_SCENES if on else config.OBS_END_SCENES)
            if not on and before is not None and not await self._countdown(before):
                return
        done = await self.obs.live() == on or await self.obs.set_live(on)
        log.info("obs: stream %s: %s", "start" if on else "end", "done" if done else "OBS didn't do it in time")
        if done:
            await self._say(config.OBS_LIVE_LINES if on else config.OBS_ENDED_LINES)
        else:
            await self._say(config.OBS_LIVE_FAILED_LINES if on else config.OBS_END_FAILED_LINES)

    async def _put_up(self, names: tuple) -> Optional[str]:
        """Shows my scene for this moment; returns the one before it. None: I have no such scene (or OBS refused:
        that's no reason not to start or end)."""
        try:
            now = await self.obs.scene_list()
            scene = usual(names, self.obs.scenes)
            if scene and scene != now:
                await self.obs.set_scene(scene)
                self.previous = now
                log.info("obs: scene %r -> %r", now, scene)
            return now if scene else None
        except ObsError as e:
            log.warning("obs: couldn't change the scene (%s)", e)
            return None

    async def _countdown(self, before: str) -> bool:
        """Viewers see "stream over" for a bit. False: I called it off, so the scene goes back."""
        self.ending = asyncio.Event()
        try:
            await self._say(config.OBS_ENDING_LINES, seconds=config.OBS_END_SCENE_S)
            try:
                await asyncio.wait_for(self.ending.wait(), config.OBS_END_SCENE_S)
            except asyncio.TimeoutError:
                return True
        finally:
            self.ending = None
        log.info("obs: ending called off")
        await self.obs.set_scene(before)
        await self._say(config.OBS_STILL_LIVE_LINES)
        return False

    async def _which(self, scenes: list[str]):
        self.options = list(scenes)
        self.options_until = time.monotonic() + 60           # he's still talking; the real clock starts after
        await self._say(config.OBS_WHICH_LINES, scenes=self._names(scenes, "or"))
        self.options_until = time.monotonic() + config.OBS_ANSWER_S

    @staticmethod
    def _names(scenes: list[str], word: str) -> str:
        names = [spoken(s) for s in scenes[:config.OBS_NAMES_MAX]]
        if len(scenes) > len(names):
            names.append(f"{len(scenes) - len(names)} more")
            word = "and"
        return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} {word} {names[-1]}" if names else "no scenes"

    async def _say(self, lines: dict, **values):
        await self.g.say([self.g._mode_line(lines).format(**values)])


# =========================================================
# "Your mic's muted on stream"
# =========================================================
class MicGuard:
    """Gets every phrase I say that isn't for him. Muting to talk to him, or on a BRB scene, is on purpose."""

    def __init__(self, obs: Obs, garbis):
        self.obs = obs
        self.g = garbis
        self.talk: deque = deque()                           # (monotonic, seconds) said while muted and live
        self.warned_at: Optional[float] = None               # None: not since I muted
        self._busy = False

    async def spoke(self, seconds: float):
        if self._busy or not self.obs.connected.is_set():
            return
        self._busy = True
        try:
            if not await self._unheard():
                self.talk.clear()
                self.warned_at = None
                return
            now = time.monotonic()
            self.talk.append((now, seconds))
            while self.talk and now - self.talk[0][0] > config.MUTED_MIC_WINDOW_S:
                self.talk.popleft()
            if sum(s for _, s in self.talk) < config.MUTED_MIC_SPEECH_S or (
                    self.warned_at is not None and now - self.warned_at < config.MUTED_MIC_AGAIN_S):
                return
            if await self._free() and await self._unheard():     # still muted after waiting for a gap
                self.warned_at = time.monotonic()
                self.talk.clear()
                log.info("obs: live with the mic muted, warning")
                await self.g.notice(self.g._mode_line(config.MUTED_MIC_LINES), "warning")
        except ObsError as e:
            log.warning("obs: mic check failed (%s)", e)
        finally:
            self._busy = False

    async def _unheard(self) -> bool:
        if not await self.obs.live() or not await self.obs.mic_muted():
            return False
        scene = await self.obs.scene_list()
        return not set(words(scene)) & {w for s in config.MUTED_OK_SCENES for w in words(s)}

    async def _free(self) -> bool:
        end = time.monotonic() + config.MUTED_MIC_WAIT_S
        while self.g.turn is not None or self.g.mic_speaking or self.g.mode_status != "ready":
            if time.monotonic() > end:
                return False
            await asyncio.sleep(0.2)
        return True
