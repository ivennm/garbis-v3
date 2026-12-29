"""
PC control (CONTROL_PLAN.md step 2, 2026-12-28): apps, videos, sounds and media on my Windows PC, done by the Garbis app.

    "garbis, open Discord" / "play the MrBeast squid game video" / "not that one" / "search cats on youtube"
    "play the bruh sound" / "stop the sound" / "pause" / "turn the volume down"

The app sends what its PC has (pc_status: Start menu apps, Soundpad sounds) and does one named thing at a time
(pc_action -> pc_result). It refuses everything unless "Let Garbis control this PC" is on there, and looks every app and
sound up again itself. There's no action for raw commands, typing, clicking or files.

parse()  spots a request (no model) against the real lists. Requests worded some other way (LOOSE) go to the talking
         model, which may only fill in one of ACTIONS; code checks its answer against the same lists.
Only my learned voice counts (sure_owner), stricter than the other commands. While a sound plays he's deaf to what comes
in (deaf), since Soundpad plays into my mic.
"""
import asyncio
import difflib
import itertools
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import quote_plus

from . import config
from .obs import _POLITE, _TAIL, _WAKE, _clean
from .search import SearchError
from .wordfilter import is_clean

log = logging.getLogger(__name__)


class PcError(Exception):
    """The PC didn't do it: "off", "no_pc", "no_answer", or the app's own reason."""


# =========================================================
# Names
# =========================================================
_SMALL = {"the", "my", "a", "an", "app", "application", "program", "sound", "sounds", "effect", "soundbite", "clip"}


_LETTERS = {"cue": "q", "queue": "q"}       # whisper writes the letter for a sound called "cue" (2026-12-28)


def _words(text: str) -> list[str]:
    words = [_LETTERS.get(w, w) for w in _clean(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text)).split()]      # "OneNote", "TikTok" -> two words
    return [w for w in words if w not in _SMALL] or words


def score(said: str, name: str) -> float:
    a, b = _words(said), _words(name)
    if not a or not b:
        return 0.0
    one, two = "".join(a), "".join(b)
    if one == two:
        return 1.0                                       # "one note" = "OneNote"
    if set(a) <= set(b):
        return 0.88 + 0.1 * len(one) / len(two)          # "chrome" -> "Google Chrome"; the closest name wins
    close = difflib.SequenceMatcher(None, one, two).ratio()
    return close * 0.95 if close >= 0.85 and min(len(one), len(two)) >= 4 else 0.0


def find(said: str, names: list[str]) -> Optional[str]:
    best = max(names, key=lambda n: (score(said, n), -len(n)), default=None)
    return best if best is not None and score(said, best) > 0.8 else None


# =========================================================
# Spotting a request
# =========================================================
@dataclass
class Ask:
    kind: str                # app | site | tab | video | youtube | google | sound | maybe_sound | stop_sound | sounds | next | media | loose
    name: str = ""


SITES = {"youtube": "https://www.youtube.com/", "twitch": "https://www.twitch.tv/", "google": "https://www.google.com/",
         "netflix": "https://www.netflix.com/", "reddit": "https://www.reddit.com/", "github": "https://github.com/",
         "twitter": "https://x.com/", "tiktok": "https://www.tiktok.com/", "tik tok": "https://www.tiktok.com/",
         "instagram": "https://www.instagram.com/", "wikipedia": "https://www.wikipedia.org/"}

_BROWSER = r"(?:(?:google )?chrome|google|firefox|edge|opera|brave|(?:my |the |a )?(?:web )?browser|the internet)"
_AND_SEARCH = r"(?: up)? and (?:then )?(?:search|look|google)(?: up| for)*"
_YT_SEARCH = (
    re.compile(rf"^{_POLITE}(?:search|look)(?: up| for)* (?P<x>.+) (?:on|in) (?:youtube|you tube)$"),
    re.compile(rf"^{_POLITE}search (?:youtube|you tube)(?: for)? (?P<x>.+)$"),
    re.compile(rf"^{_POLITE}(?:open|go to|pull up|bring up)(?: up)? (?:youtube|you tube){_AND_SEARCH} (?P<x>.+)$"),
)
_WEB_SEARCH = (
    re.compile(rf"^{_POLITE}(?:search|look)(?: up| for)* (?P<x>.+) (?:on|in) {_BROWSER}$"),
    re.compile(rf"^{_POLITE}(?:open|go to|pull up|bring up)(?: up)? {_BROWSER}{_AND_SEARCH} (?P<x>.+)$"),
)
# a new tab in the default browser. Starting Chrome itself showed the profile picker instead (2026-12-28).
_TAB = re.compile(rf"^{_POLITE}(?:open|make|give|get|pull up|bring up|start)(?: up)?(?: me)? (?:a |an |the )?(?:new |another |blank |empty )*"
                  rf"(?:(?P<where>youtube|you tube|{_BROWSER}) )?tab(?: (?:on|in) {_BROWSER})?"
                  rf"(?: and (?:then )?(?:search|look|google)(?: up| for)* (?P<x>.+))?$")
_OPEN = re.compile(rf"^{_POLITE}(?P<verb>open|launch|start|run|boot|fire|pull|bring)(?: up)? (?P<x>.+)$")
_PLAY = re.compile(rf"^{_POLITE}(?:play|put on)(?: me| us)? (?P<x>.+)$")
_SHOW = re.compile(rf"^{_POLITE}(?:show|find|get|pull up|bring up|open|search|look|watch)(?: me| us)?(?: up| for)* "
                   rf"(?P<x>.*\b(?:video|music video|trailer)\b.*)$")
_ON_YT = re.compile(r" (?:on|from|in) (?:youtube|you tube)$")
_VIDEO = re.compile(r"\b(?:videos?|songs?|music|trailer|youtube|playlist|podcast|episode)\b")
_SOUND = re.compile(r"\b(?:sounds?|sound ?(?:effect|bite|byte)s?)\b")
_NOT_THAT = re.compile(rf"^{_POLITE}(?:no )?(?:not (?:that|this)(?: one| video)?|(?:that s |thats |that is )?(?:the )?wrong"
                       r"(?: one| video)?|(?:play |try |show me )?(?:the )?(?:next|another|other|different)"
                       r"(?: one| video| result))$")
_THING = r"(?:the |this |that |my )?(?:video|music|song|movie|youtube|spotify|playback|stream|track|podcast|show)"
_MEDIA = (
    ("pause", re.compile(rf"^{_POLITE}(?:pause(?: (?:it|{_THING}))?|stop {_THING})$")),
    ("play", re.compile(rf"^{_POLITE}(?:(?:resume|unpause|continue)(?: (?:it|{_THING}))?|(?:keep|start) playing(?: it)?|"
                        rf"press play|play it(?: again)?|play (?:the|this|that) (?:video|music|song|movie|track))$")),
    ("next", re.compile(rf"^{_POLITE}(?:(?:next|skip)(?: (?:the |this |that )?(?:song|track))|skip it)$")),
    ("previous", re.compile(rf"^{_POLITE}(?:(?:previous|last) (?:song|track)|go back (?:a|one) (?:song|track))$")),
    ("volume_down", re.compile(rf"^{_POLITE}(?:(?:turn|bring) (?:it|the volume|the (?:music|video|song|sound)) down|"
                               rf"turn down (?:the )?(?:volume|music|video|song|sound)|(?:the )?volume down|"
                               rf"lower the volume)$")),
    ("volume_up", re.compile(rf"^{_POLITE}(?:(?:turn|bring) (?:it|the volume|the (?:music|video|song|sound)) up|"
                             rf"turn up (?:the )?(?:volume|music|video|song|sound)|(?:the )?volume up|"
                             rf"raise the volume)$")),
)
_STOP_SOUND = re.compile(rf"^{_POLITE}(?:stop|cut|kill|end) (?:the |that |this )?(?:sounds?|sound effects?|sound ?bites?|soundpad)$")
_SOUNDS = re.compile(r"^(?:what|which) sounds (?:do you have|have you got|do i have|are there|can you play)$|"
                     r"^(?:list|name|tell me) (?:my |the |your )?sounds$")
# "play a game with me", "play dead", "play along": talk, not a video
_NOT_MEDIA = re.compile(r"^(?:as|a (?:game|prank|joke|trick|character|role)|(?:the|your) (?:role|part)|some games?|games?|dead|dumb|along|nice|fair|with|it|that|this|them|him|her|pretend|the game|chess|"
                        r"(?:hide|truth|rock|would you|twenty|20))\b|\bwith (?:me|us|him|her|them)$")
# "play some music", "a good song", "your favorite video": there's nothing to search for yet, the model picks words
_VAGUE = re.compile(r"^(?:your .*|(?:(?:some|any|a|an|the|this|that|my|good|nice|cool|fun|random|other|new|something|music|"
                    r"songs?|videos?|youtube|playlist|podcast) ?)+)$")
_LOOSE = re.compile(rf"^{_POLITE}(?:open|launch|start|play|put|pull|bring|show|find|search|look(?! at)|pause|skip|turn|go|get|"
                    r"i (?:want|wanna|need)|let me|queue)\b.*\b(?:pc|computer|browser|chrome|youtube|you tube|videos?|"
                    r"app|songs?|music|sounds?|soundpad|website|tab|google)\b")


def parse(text: str, apps: list[str], sounds: list[str], videos: bool = False) -> Optional[Ask]:
    """`videos`: he just played one, so "not that one" means the next result."""
    phrase = _TAIL.sub("", _WAKE.sub("", _clean(text)).strip())
    phrase = re.sub(r" (?:on|for) (?:my |the )?(?:pc|computer)$", "", phrase)
    if _STOP_SOUND.match(phrase):
        return Ask("stop_sound")
    if _SOUNDS.match(phrase):
        return Ask("sounds")
    if videos and _NOT_THAT.match(phrase):
        return Ask("next")
    for what, pattern in _MEDIA:
        if pattern.match(phrase):
            return Ask("media", what)
    for kind, patterns in (("youtube", _YT_SEARCH), ("google", _WEB_SEARCH)):
        for p in patterns:
            m = p.match(phrase)
            if m:
                return Ask(kind, m.group("x"))
    m = _TAB.match(phrase)
    if m:
        youtube = (m.group("where") or "").startswith("you")
        if m.group("x"):
            return Ask("youtube" if youtube else "google", m.group("x"))
        return Ask("site", "youtube") if youtube else Ask("tab")
    m = _PLAY.match(phrase)
    if m:
        x = m.group("x")
        if _SOUND.search(x) and not _VIDEO.search(x):
            return Ask("sound", x)
        if find(x, sounds) and not _VIDEO.search(x):
            return Ask("sound", x)
        query = _ON_YT.sub("", x)
        if _VAGUE.match(query):
            return Ask("loose") if _VIDEO.search(x) else None     # "play some music"
        if query != x or _VIDEO.search(x) or (len(x.split()) >= 3 and not _NOT_MEDIA.search(x)):
            return Ask("video", query)
        # "play drums": maybe a sound added or renamed since the app's last list (it sends one a minute)
        return None if _NOT_MEDIA.search(x) else Ask("maybe_sound", x)
    m = _SHOW.match(phrase)
    if m and not re.match(r"(?:at|this|that|your|my|what|how|if|whether|in|into|out)\b", m.group("x")) \
            and not _VAGUE.match(m.group("x")):
        return Ask("video", _ON_YT.sub("", m.group("x")))
    m = _OPEN.match(phrase)
    if m:
        x, verb = m.group("x"), m.group("verb")
        name = find(x, apps)
        site = re.sub(r"^(?:the |my )| (?:website|site|page|dot com|com)$", "", x)
        if name and (score(x, name) == 1.0 or site not in SITES):
            return Ask("app", name)
        if site in SITES and verb not in ("run", "start", "boot", "fire"):
            return Ask("site", site)
        if verb in ("open", "launch") and len(_words(x)) <= 3 and not _LOOSE.match(phrase):
            return Ask("app", x)                                  # not on the PC: he says so instead of pretending
    return Ask("loose") if _LOOSE.match(phrase) else None


ACTIONS = {"open_app": "app", "open_site": "site", "play_video": "video", "search_youtube": "youtube",
           "search_google": "google", "play_sound": "sound", "pause": "media", "resume": "media"}


def from_model(reply: Optional[dict], apps: list[str], sounds: list[str]) -> Optional[Ask]:
    """The model's {"do", "what"} -> an Ask, only if it's a known action on something that's really there."""
    if not isinstance(reply, dict):
        return None
    do, what = str(reply.get("do", "")), " ".join(str(reply.get("what") or "").split())[:100]
    kind = ACTIONS.get(do)
    if kind == "media":
        return Ask("media", "pause" if do == "pause" else "play")
    if kind is None or not what:
        return None
    if kind == "app":
        name = find(what, apps)
        return Ask("app", name) if name else (Ask("site", what.lower()) if what.lower() in SITES else None)
    if kind == "site":
        return Ask("site", what.lower()) if what.lower() in SITES else None
    if kind == "sound" and not find(what, sounds):
        return None
    return Ask(kind, what)


# =========================================================
# Doing it
# =========================================================
@dataclass
class Status:
    allowed: bool = False
    soundpad: bool = False
    apps: dict[str, str] = field(default_factory=dict)       # name -> id
    sounds: dict[str, float] = field(default_factory=dict)   # title -> seconds


def read_status(msg: dict) -> Status:
    def items(key: str, limit: int) -> list[dict]:
        raw = msg.get(key)
        return [x for x in raw[:limit] if isinstance(x, dict)] if isinstance(raw, list) else []
    s = Status(bool(msg.get("allowed")), bool(msg.get("soundpad")))
    for a in items("apps", 500):
        if a.get("name") and a.get("id"):
            s.apps[str(a["name"])[:80]] = str(a["id"])[:400]
    for x in items("sounds", 2000):
        secs = x.get("seconds")
        if x.get("title"):
            s.sounds[str(x["title"])[:120]] = float(secs) if isinstance(secs, (int, float)) else 0.0
    return s


_YT_URL = re.compile(r"https://www\.youtube\.com/watch\?v=[\w-]{6,20}")


def spoken_title(title: str) -> str:
    """ "Rick Astley - Never Gonna Give You Up (Official Video) (4K)" -> without the brackets, not too long."""
    t = re.sub(r"\([^)]*\)|\[[^\]]*\]|#\w+", " ", title).split("|")[0]
    t = " ".join(re.sub(r"[^\w$&%+'.,!?: -]+", " ", t).split()).strip(" -,:")
    words = t.split()
    return " ".join(words[:config.PC_TITLE_WORDS]).strip(" -,:") if is_clean(title) else ""


class Pc:
    def __init__(self, garbis, active=lambda: None):
        self.g = garbis
        self.active = active                       # the active app's connection
        self.pcs: dict[object, Status] = {}        # connection -> what its PC offers
        self._ids = itertools.count(1)
        self._waiting: dict[int, tuple[object, asyncio.Future]] = {}
        self.videos: list = []                     # the last search's results, for "not that one"
        self.video = 0
        self.videos_until = 0.0
        self.deaf_from = self.deaf_until = -1e9    # monotonic: a sound is playing

    # ---- the app's side (session.py: from any connected app, not only the active one) ----
    def on_message(self, conn, msg: dict):
        if msg.get("type") == "pc_status":
            s = self.pcs[conn] = read_status(msg)
            log.info("pc: %s: control %s, %d apps, %d sounds%s", getattr(conn, "device_name", "?"),
                     "on" if s.allowed else "off", len(s.apps), len(s.sounds),
                     f": {', '.join(list(s.sounds)[:20])}" if s.sounds else "" if s.soundpad else " (no Soundpad)")
        elif msg.get("type") == "pc_result":
            owner, fut = self._waiting.get(msg.get("id"), (None, None))
            if fut is not None and owner is conn and not fut.done():
                fut.set_result((bool(msg.get("ok")), str(msg.get("reason") or "")[:200]))

    def gone(self, conn):
        self.pcs.pop(conn, None)
        for owner, fut in self._waiting.values():
            if owner is conn and not fut.done():
                fut.set_result((False, "no_answer"))

    def _pc(self) -> tuple[object, Status]:
        """The PC to use: the app I'm talking to if it's one, else any other that's connected (I'm on my phone)."""
        now = self.active()
        order = ([now] if now in self.pcs else []) + [c for c in self.pcs if c is not now]
        if not order:
            raise PcError("no_pc")
        for conn in order:
            if self.pcs[conn].allowed:
                return conn, self.pcs[conn]
        raise PcError("off")

    @property
    def status(self) -> Status:
        try:
            return self._pc()[1]
        except PcError:
            return Status()

    async def act(self, action: str, **args):
        conn, _ = self._pc()
        rid = next(self._ids)
        fut = asyncio.get_running_loop().create_future()
        self._waiting[rid] = (conn, fut)
        try:
            conn.post({"type": "pc_action", "id": rid, "action": action, "args": args})
            ok, reason = await asyncio.wait_for(fut, config.PC_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise PcError("no_answer") from None
        finally:
            self._waiting.pop(rid, None)
        if not ok:
            raise PcError(reason or "failed")

    # ---- a sound is playing: it's in my mic and in the desktop audio ----
    def deaf(self, t: float) -> bool:
        return self.deaf_from <= t < self.deaf_until

    async def stop_sound(self):
        self.deaf_until = min(self.deaf_until, time.monotonic() + config.PC_SOUND_TAIL_S)
        await self.act("stop_sound")

    # ---- requests ----
    def parse(self, text: str) -> Optional[Ask]:
        if not self.pcs:
            return None                                       # no Windows app with this: everything as before
        s = self.status
        return parse(text, list(s.apps), list(s.sounds), bool(self.videos) and time.monotonic() < self.videos_until)

    @staticmethod
    def sure_owner(voices, who) -> bool:
        """My learned voice, positively. Unsure isn't enough here (other commands let that through)."""
        return bool(voices is not None and voices.knows_owner and who is not None and who.owner)

    async def read(self, text: str) -> Optional[Ask]:
        """A loose request, read by the talking model. None: not a request after all."""
        s = self.status
        try:
            reply = await self.g.brain.pc_request(_WAKE.sub("", _clean(text)), list(s.sounds))
        except Exception as e:
            log.warning("pc: couldn't read %r (%s)", text, e)
            return None
        ask = from_model(reply, list(s.apps), list(s.sounds))
        log.info("pc: %r -> %s", text, ask)
        return ask

    async def run(self, ask: Ask, who=None):
        try:
            self._pc()                                        # off / not there comes before "is that you?"
            if ask.kind not in ("stop_sound", "sounds") and not self.sure_owner(self.g.voices, who):
                known = self.g.voices is not None and self.g.voices.knows_owner
                await self._say(config.PC_UNSURE_LINES if known else config.PC_LEARN_FIRST_LINES)
                return
            await self._do(ask)
        except PcError as e:
            log.warning("pc: %s: %s", ask, e)
            await self._say(config.PC_ERROR_LINES.get(str(e), config.PC_ERROR_LINES["failed"]))

    async def _do(self, ask: Ask):
        s = self.status
        if ask.kind == "app":
            name = find(ask.name, list(s.apps))
            if name is None:
                await self._say(config.PC_NO_APP_LINES, name=ask.name if is_clean(ask.name) else "that")
                return
            await self.act("open_app", id=s.apps[name])
            await self._say(config.PC_OPENED_LINES, name=spoken_title(name) or "it")
        elif ask.kind == "site":
            await self.act("open_url", url=SITES[ask.name])
            await self._say(config.PC_OPENED_LINES, name=ask.name.title())
        elif ask.kind == "tab":
            await self.act("open_url", url=SITES["google"])
            await self._say(config.PC_TAB_LINES)
        elif ask.kind == "youtube":
            await self.act("open_url", url="https://www.youtube.com/results?search_query=" + quote_plus(ask.name))
            await self._say(config.PC_SEARCHED_LINES)
        elif ask.kind == "google":
            await self.act("open_url", url="https://www.google.com/search?q=" + quote_plus(ask.name))
            await self._say(config.PC_SEARCHED_LINES)
        elif ask.kind == "video":
            await self._video(ask.name)
        elif ask.kind == "next":
            self.video += 1
            await self._play_video()
        elif ask.kind in ("sound", "maybe_sound"):
            await self._sound(ask.name, sure=ask.kind == "sound")
        elif ask.kind == "stop_sound":
            await self.stop_sound()
        elif ask.kind == "sounds":
            await self._list_sounds()
        elif ask.kind == "media":
            await self.act("media", do=ask.name)              # hearing it stop is the answer

    async def _video(self, query: str):
        if self.g.searcher is None:
            raise PcError("no_search")
        try:
            found = await self.g.searcher.videos(query)
        except SearchError as e:
            log.warning("pc: video search failed (%s)", e)
            raise PcError("no_search") from None
        self.videos = [r for r in found if _YT_URL.fullmatch(r.url)][:config.PC_VIDEOS_KEEP]
        self.video = 0
        await self._play_video()

    async def _play_video(self):
        if self.video >= len(self.videos):
            self.videos = []
            await self._say(config.PC_NO_VIDEO_LINES)
            return
        v = self.videos[self.video]
        self.videos_until = time.monotonic() + config.PC_NOT_THAT_ONE_S
        try:
            await self.act("media", do="pause")               # two videos at once otherwise
        except PcError as e:
            if str(e) in ("off", "no_pc", "no_answer"):
                raise
        await self.act("open_url", url=v.url)
        log.info("pc: playing %r %s", v.title, v.url)
        title = spoken_title(v.title)
        await self._say(config.PC_VIDEO_LINES if title else config.PC_VIDEO_UNNAMED_LINES, title=title)

    async def _sound(self, name: str, sure: bool = True):
        """`sure`: I said "sound", or it matched one. Otherwise it may be anything ("play despacito")."""
        if find(name, list(self.status.sounds)) is None:
            await self.act("status")                          # opened, added or renamed since the last list
        s = self.status
        title = find(name, list(s.sounds))
        if title is None:
            if sure and not s.soundpad:
                raise PcError("no_soundpad")
            await self._say(config.PC_NO_SOUND_LINES if sure else config.PC_NOT_A_SOUND_LINES,
                            name=name if is_clean(name) else "that")
            return
        now = time.monotonic()
        secs = s.sounds[title] or config.PC_SOUND_GUESS_S
        self.deaf_from = now
        self.deaf_until = now + min(secs, config.PC_SOUND_DEAF_MAX_S) + config.PC_SOUND_TAIL_S
        try:
            await self.act("sound", title=title)              # no words: the sound is the answer
        except PcError:
            self.deaf_until = now
            raise
        log.info("pc: sound %r (%.0f s)", title, secs)

    async def _list_sounds(self):
        await self.act("status")                              # with the names as they are now
        s = self.status
        if not s.soundpad:
            raise PcError("no_soundpad")
        names = [t for t in (spoken_title(x) for x in s.sounds) if t]
        some = ", ".join(names[:config.PC_SOUNDS_NAMED])
        await self._say(config.PC_SOUNDS_LINES if names else config.PC_NO_SOUND_LINES, n=len(s.sounds), some=some)

    async def _say(self, lines: dict, **values):
        await self.g.say([self.g._mode_line(lines).format(**values)])


def parse_reply(reply: str) -> Optional[dict]:
    try:
        out = json.loads(reply)
    except ValueError:
        return None
    return out if isinstance(out, dict) else None
