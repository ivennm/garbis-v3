"""
The conversation engine (ported from garbis-v2/conversation.py, ARCHITECTURE.md §6):
decides who is talking, when Garbis speaks, and what happens when you talk while he's talking.

Every reply is ONE asyncio task (a "turn") made of three workers running at the same time:

    Ollama stream --sentences--> edge-tts --clips--> app (RemotePlayer)

Cancelling the turn task stops all three at once (LLM stream closed, TTS dropped,
`stop_audio` sent so the app cuts playback).

When idle, "garbis" near the start or end of a phrase = talking to him: he answers. "garbis" mid-sentence
= mentioned in passing: a quick YES/NO check decides whether he chimes in (funny / a question he can answer).

Who's talking (2026-12-10, voices.py): once my voice is learned, commands only work in my voice, and someone else
on my mic is tagged [in the room] for the brain. Everything he hears that isn't for him goes into a short
overheard buffer (overheard.py) for "garbis, are you hearing this?" / "is she right?".

While Garbis is talking:
  - "stop" / "shut up" / other STOP_PHRASES -> he stops right away and stays quiet.
  - anything else you say                   -> ignored, he keeps going.
  - exception: if you only said "garbis" and he hasn't started talking yet,
    your next phrase is merged into the question ("garbis ... what's 5+5").
"""
import asyncio
import functools
import itertools
import random
import re
import logging
import time
from collections import deque
from typing import Callable, Optional

from . import PROTOCOL_VERSION, __version__, commands, config
from . import camera, league, search
from .reminders import Reminders, when_words
from . import tasks as tasks_mod
from .tasks import Tasks
from .moderation import answer_of
from .longterm import spoken_fact
from .obs import claims_stream
from .overheard import Overheard, wants_heard, wants_heard_search
from . import overheard as overheard_mod
from .vad import SpeechEvent, SpeechSegmenter
from .speech import (continues_dropped, drop_sir, has_sir, in_character, is_echo, is_figurative, is_filler_closer,
                     is_filler_question, is_simile, leans_on_previous, overlaps, reads_out)
from .wordfilter import is_clean, safe_name

log = logging.getLogger("garbis.conversation")

_DONE = object()


def is_stop(text: str) -> bool:
    t = " ".join(text.lower().replace(",", " ").replace(".", " ").replace("!", " ").split())
    if t in config.STOP_PHRASES:
        return True
    words = t.split()
    if len(words) > 4:
        return False
    return "stop" in words or any(p in t for p in config.STOP_PHRASES if " " in p)


def addressing(text: str) -> Optional[str]:
    """
    "direct": talking TO Garbis: a wake phrase ("hey garbis ...") or just "garbis". He always answers.
    "named": the name opens or ends the phrase, or it's a short one ("garbis, what's ...", "is garbis on").
             Enough for commands; for a reply, a quick check decides whether he butts in.
    "mentioned": his name came up mid-sentence; same check.
    None: no wake word.
    """
    words = re.findall(r"[a-z']+", text.lower())
    spots = [i for i, w in enumerate(words) if w.split("'")[0] == config.WAKE_WORD]
    if not spots:
        return None
    phrase = " " + " ".join(w.split("'")[0] if w.split("'")[0] == config.WAKE_WORD else w for w in words) + " "
    if len(words) == 1 or any(f" {p} " in phrase for p in config.WAKE_PHRASES):
        return "direct"
    if len(words) <= config.ADDRESS_SHORT:
        return "named"
    if any(i < config.ADDRESS_HEAD or i >= len(words) - config.ADDRESS_TAIL for i in spots):
        return "named"
    return "mentioned"


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z']+", text.lower().replace("’", "'"))


def ends_conversation(text: str) -> bool:
    """ "thanks" / "nothing" / "that's all, garbis": the conversation is over, no reply needed."""
    phrase = " ".join(_words(text))
    # "wow, thank you garbis" after a callout was routed to a screen look (2026-12-10)
    phrase = re.sub(r"^(?:(?:okay|ok|alright|nah|no|oh|well|wow|yeah|aw|ah|great|cool|haha|nice)\s+)+", "", phrase)
    return phrase in config.CONVO_END_PHRASES or phrase.replace("'", "") in config.CONVO_END_PHRASES


def is_reaction(text: str) -> bool:
    """ "haha." / "epic." / "oh my god" / "what the fuck?": reacting to something, not talking to Garbis."""
    words = [w.replace("'", "") for w in _words(text)]
    return bool(words) and len(words) <= 6 and all(w in config.REACTION_WORDS for w in words)


def wants_long(text: str) -> bool:
    """Asked for a story, an explanation, steps... (config.LONG_ASKS): more room than one sentence."""
    t = " " + " ".join(_words(text)) + " "
    return any(f" {a} " in t for a in config.LONG_ASKS)


def max_sentences(text: Optional[str], context: str = "") -> int:
    """How many sentences he may speak in this reply; the rest is cut off (the small models drift long)."""
    if text and wants_long(text):
        return config.LONG_REPLY_MAX_SENTENCES
    if context:
        return config.CONTEXT_REPLY_MAX_SENTENCES
    return config.REPLY_MAX_SENTENCES


_FULL_STOP = re.compile(r"[.!?…][\"')\]”’]*$")


async def capped(sentences, limit: int):
    """Passes `sentences` (pieces from the splitter) through until `limit` full sentences went by, then closes
    the stream, which stops Ollama generating. A first piece cut at a comma doesn't count as a sentence.
    Also stops at a repeated sentence (a stuck loop) and drops tacked-on filler ("Thanks. Got it." -> "Thanks.";
    a "Got it." on its own is still said)."""
    done, seen, held = 0, set(), None
    try:
        async for s in sentences:
            key = re.sub(r"\W+", " ", s.lower().replace("'", "").replace("’", "")).strip()
            if key in seen and len(key) > 3:
                break                    # "I'd rest. I'd rest. I'd rest.": stop at the repeat
            seen.add(key)
            if key in config.FILLER_PIECES:
                if done == 0 and held is None:
                    held = s             # said only if nothing else comes
                continue
            held = None
            yield s
            if _FULL_STOP.search(s.strip()):
                done += 1
                if done >= limit:
                    return
        if held is not None:
            yield held
    finally:
        aclose = getattr(sentences, "aclose", None)
        if aclose:
            await aclose()


def called(address: Optional[str]) -> bool:
    """Good enough for a command: "garbis, change the title to ..." needs no "hey"."""
    return address in ("direct", "named")


def clean_chat_message(raw: str, mode: str, exact: bool = False) -> str:
    """The model's chat message, ready to post: first line, no wrapping quotes / "Message:" label, no links,
    no emojis-only junk, in character for the mode, at most CHAT_POST_MAX_CHARS. `exact`: words I dictated --
    only links and the length limit apply (my "beep boop" stays mine)."""
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip()]
    msg = lines[0] if lines else ""
    msg = re.sub(r"(?i)^\s*\[posted in chat\]\s*", "", msg)                # copied from memory
    msg = re.sub(r"(?i)^(chat message|message|garbis)\s*:\s*", "", msg)
    msg = msg.strip().strip('"\'“”‘’').strip()
    msg = re.sub(r"(?i)\b(?:https?://|www\.)\S+", "", msg)                 # never post links
    msg = re.sub(r"(?<![\w@])[\w.-]+\.(?:com|net|org|gg|tv|ly|io|xyz)\b\S*", "", msg)
    msg = " ".join(msg.split()) if exact else in_character(" ".join(msg.split()), mode, chat=True)
    if len(msg) > config.CHAT_POST_MAX_CHARS:
        msg = msg[:config.CHAT_POST_MAX_CHARS].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    return msg if re.search(r"[a-zA-Z0-9]", msg) else ""


def _unquote(t: str) -> str:
    """Drops quotes around the whole thing only: 'Say "I Got This!"' keeps its closing quote."""
    t = t.strip()
    while len(t) >= 2 and t[0] in "\"'“‘" and t[-1] in "\"'”’":
        t = t[1:-1].strip()
    return t


def clean_title(raw: str, exact: bool = False) -> str:
    """A stream title, ready to set: first line, no "Title:" label or wrapping quotes, no links or hashtags,
    at most TITLE_MAX_CHARS. `exact` (your own words): only links and the length limit apply."""
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip()]
    t = lines[0] if lines else ""
    if not exact:
        for _ in range(2):                    # '"Title: ..."' and 'Title: "..."' both happen
            t = _unquote(t)
            t = re.sub(r"(?i)^\s*\[changed the title\]\s*", "", t)      # copied from memory
            t = re.sub(r"(?i)^(stream title|new title|title|garbis)\s*:\s*", "", t)
        t = re.sub(r"(?<!\w)#\w+", "", t)
    t = re.sub(r"(?i)\b(?:https?://|www\.)\S+", "", t)
    t = re.sub(r"(?<![\w@])[\w.-]+\.(?:com|net|org|gg|tv|ly|io|xyz)\b\S*", "", t)
    t = " ".join(t.split())
    if len(t) > config.TITLE_MAX_CHARS:
        t = t[:config.TITLE_MAX_CHARS].rsplit(" ", 1)[0].rstrip(",;:-")
    return t if re.search(r"[a-zA-Z0-9]", t) else ""


def pointed_word(text: str) -> Optional[str]:
    """The word after a "this" / "these" that points at a thing ("is this skin rare" -> "skin"; "who made this" ->
    ""), or None when nothing is pointed at ("this song", "this week", "this is so fun", "this can't suck")."""
    words = re.findall(r"[a-z']+", text.lower().replace("’", "'"))
    for i, w in enumerate(words):
        if w in ("this", "these"):
            nxt = words[i + 1] if i + 1 < len(words) else ""
            if nxt not in config.NOT_ON_SCREEN_AFTER_THIS and nxt != config.WAKE_WORD:
                return nxt
    return None


def points_at_something(text: str) -> bool:
    """ "this" / "these" pointing at a thing ("is this skin rare", "who made this", "how do I fix this code"):
    almost always something on the screen. Not "this song" (audio), "this week" (time) or "this is so fun".
    v3 (2026-11-22): beat the LLM check on new phrases, 16/16 vs 8-9/16, and costs nothing."""
    return pointed_word(text) is not None


def screen_phrase(text: str) -> bool:
    t = " " + " ".join(re.findall(r"[a-z']+", text.lower())) + " "
    return any(f" {p} " in t or f" {p}s " in t for p in config.SCREEN_PHRASES)


# "what are you talking about?" right after a callout (2026-12-10, three times): a question about what HE said, not
# about the screen. Callouts aren't in memory, so the talking model gets the line (and what he saw) as context.
_WHAT_HE_MEANT = re.compile(
    r"\bwhat(?: are| r)? you (?:talking|yapping|going|saying|on)(?: on)? about\b|\bwhat are you saying\b|"
    r"\bwhat do you mean\b|\bwhat did you (?:just )?say\b|\bsay that again\b|\bcome again\b|"
    r"\bwhat (?:was|is) that supposed to mean\b")     # not "what was that?": after a bang in the game it's the screen


def asks_what_he_meant(text: str) -> bool:
    return bool(_WHAT_HE_MEANT.search(" ".join(_words(text))))


# A question about HIM ("garbis do you wake up?", "are you watching?", "what are you doing?"): never a look, even
# while I play. "can you see / spot / read...", "do you think...", "are you sure?" (after a look) still can be, and
# so can one that points at a thing ("do you like this skin?").
_ABOUT_HIM = re.compile(
    r"\b(?:do|are|did|have|were|will|would|can|could) you (?!see|spot|find|read|tell|check|help|look|count|know "
    r"(?:where|what|which|who|how)|think|recognize|recognise|sure)[a-z']+")
# What a look is for: asking something, or wanting his eyes. A statement with neither ("rage-reading garbis is
# impossible", "now you go, garbis", "the storm is not shrinking", a story about a jump pad) is ANSWER.
_ASKS = re.compile(r"\b(?:what|what's|whats|which|where|who|who's|whos|how|why|should|any|is it|is that|is there|"
                   r"is this|are these|are there|are they|is he|is she)\b")
_WANTS_EYES = re.compile(r"\b(?:help|look|check|see|watch(?! out)|read|show|find|spot|count|rate|tell me)\b")


def about_him(text: str) -> bool:
    return bool(_ABOUT_HIM.search(" ".join(_words(text))))


def look_fits(text: str) -> bool:
    """Can "let him decide"'s LOOK be right for this? (2026-12-10: 9 of its looks were small talk or stories.)"""
    t = " ".join(_words(text))
    if (about_him(text) and not points_at_something(text)) or asks_what_he_meant(text) or just_reacting(text):
        return False
    return text.rstrip(" \"')”’").endswith("?") or bool(_ASKS.search(t)) or bool(_WANTS_EYES.search(t))


def has_question(text: str) -> bool:
    """More than a greeting: "garbis" / "hey garbis" / "garbis hi" have nothing to route (and the next phrase may
    still merge into them)."""
    words = [w for w in _words(text) if w.split("'")[0] != config.WAKE_WORD]
    return len([w for w in words if w not in ("hey", "hi", "hello", "yo", "ok", "okay", "oi")]) >= 2


def wants_screen(text: str) -> bool:
    """Is this a question about what's on the screen? (SCREEN_PHRASES on word boundaries, or "this" + a thing in a
    question or ask: "but this version of garbis is like not even a year old" is a remark, 2026-12-10)"""
    return screen_phrase(text) or (points_at_something(text) and look_fits(text))


_ASKS_WORDS = re.compile(r"\b(where|which|row|column|left|right|top|bottom|corner|color|colour|how many|"
                         r"what|who|is it|is that|are you sure)\b")


_JUST_REACTING = {"seriously", "really", "for real", "no way", "what", "huh", "wait what", "are you serious",
                  "you serious", "oh really", "oh", "wow", "bruh", "bro"}


def just_reacting(text: str) -> bool:
    """ "seriously?" / "really?" / "wait what?": a reaction, never a look (2026-12-10)."""
    return " ".join(w for w in _words(text) if w != config.WAKE_WORD) in _JUST_REACTING


def asks_about_look(text: str) -> bool:
    """A question right after a look ("give me the row and column, where is it?", "is that true?"). 2026-12-09:
    those went to the talking model, which can't see the screen, and it made up "row 4, column 7".
    Not "seriously?" (a reaction), "what are you talking about?" or a question about him (2026-12-10)."""
    t = text.lower().strip()
    if just_reacting(text) or (about_him(text) and not points_at_something(text)) or asks_what_he_meant(text):
        return False
    return t.rstrip(" \"')”’").endswith("?") or bool(_ASKS_WORDS.search(t))


class Turn:
    def __init__(self, turn_id: int, text: Optional[str], source: str, fixed: Optional[list[str]] = None):
        self.id = turn_id
        self.text = text
        self.source = source
        self.fixed = fixed            # pre-written lines (commands) -> no LLM call
        self.optional = False         # overheard mention: only speaks if should_chime_in() says yes
        self.vision = False           # a question about the screen: answered by the vision model
        self.search = False           # needs the internet: SearXNG results go in as context (search.py)
        self.who = None               # voices.Who of whoever asked (None: voices off, or not from a phrase)
        self.speaker = ""             # "room" / "room:NAME": someone else on my mic (voices.py); "" = the source
        self.heard = ""               # an ask about what was overheard: those lines (overheard.py)
        self.context = ""             # extra text for the LLM only (recent chat); not remembered
        self.event = False            # a stream-event thank-you: no memory, no follow-up window, no error line
        self.label = "stream event"   # transcript tag for an event turn
        self.filtered = False         # a viewer's question (viewers.py): sentences that fail the word filter are skipped
        self.route = False            # ask the brain first: ANSWER / SEARCH / LOOK / HEARD ("let him decide")
        self.long = False             # asked for a story / explanation: more sentences, LONG_REMINDER
        self.heard_label = ""         # routed turns post their "heard" line once the route is known
        self.look_text = ""           # a follow-up look: the question the vision model gets (with the earlier one)
        self.unaddressed = False      # a follow-up said without "garbis" (FOLLOWUP_MAX_CHAIN)
        self.check_for_me = False     # ...and it gets brain.for_me() first: was it said to him? (FOLLOWUP_CHECK)
        self.intro = ""               # said first, as written, before the model's reply (a viewer's question)
        self.limit = 0                # most sentences to speak (0: the usual rules); constant watch comments: 2
        self.avoid: list[str] = []    # constant watch: his recent comments; a sentence sharing 3 words is dropped
        self.comment = False          # constant watch talking by himself: no similes (config.SIMILE_EVERY), no read-outs
        self.known_numbers = False    # live commentary: a sentence with a number not in `about` is dropped
        self.avoid_words = 3          # ... this many words in a row (config.LEAGUE_REPEAT_WORDS)
        self.about = ""               # constant watch: what he saw on screen when he said it
        self.spoken: list[str] = []
        self.task: Optional[asyncio.Task] = None
        self.started_at = time.monotonic()
        self.t_heard = self.started_at   # when you stopped talking
        self.t_stt = self.started_at     # when transcription finished
        self.t_first_text = 0.0          # first sentence back from Ollama
        self.t_first_audio = 0.0         # the app started playing the first clip


def why_echo(g, task, text: str) -> bool:
    """A phrase trigger whose own reply says the phrase ("every time you hear bro, say bro"), heard while he's still
    talking or just after: his voice through my mic, not someone saying it."""
    if task.trigger != "phrase" or not task.say or not tasks_mod.phrase_in(task.phrase, task.say):
        return False
    just_spoke = time.monotonic() - max(g.last_turn_end, g.player.last_audio_end) < config.TASK_ECHO_S
    return g.player.active or just_spoke


class Garbis:
    def __init__(self, ui, brain, voice, player, stt, cmds, post: Callable[[dict | bytes], None],
                 on_memory_changed: Optional[Callable[[bool], None]] = None,
                 on_mode_changed: Optional[Callable[[str], None]] = None, chat=None, transcript=None,
                 searcher=None, voices=None, switches: Optional[dict] = None,
                 on_switches_changed: Optional[Callable[[], None]] = None, longterm=None):
        self.ui = ui
        self.brain = brain
        self.voice = voice
        self.player = player
        self.stt = stt
        self.cmds = cmds
        self.post = post
        self.on_memory_changed = on_memory_changed     # (evicted) -> save + maybe re-prime
        self.on_mode_changed = on_mode_changed         # (mode) -> save state
        self.chat = chat                               # twitch.ChatReader, or None (no Twitch)
        self.transcript = transcript                   # transcript.Transcript (daily logs), or None
        self.searcher = searcher                       # search.Searcher, or None (no internet search)
        self.voices = voices                           # voices.Voices, or None (no voice recognition)
        self.overheard = Overheard()                   # what was said near him, not to him (RAM only)
        self.longterm = longterm                       # longterm.LongTerm (permanent memory), or None
        self.lt_pending: Optional[list[str]] = None    # fact ids waiting for my yes to "forget this: ...?"
        self.lt_pending_until = 0.0                    # monotonic; the yes/no window
        # stackable modes (BIG_UPDATE_PLAN.md §1): Garbis's own state, the same on every app, saved by main.py
        self.switches = {name: bool((switches or {}).get(name, False)) for name in config.SWITCHES}
        self.chatty_auto = False                       # chatty was turned on by Garbis himself (§3)
        self.chatty_manual_at = -1e9                   # monotonic: I flipped chatty myself (he holds off auto)
        self.on_switches_changed = on_switches_changed
        if self.switches.get("constant_watch") and brain.mode != config.WATCH_MODE:
            self.switches["constant_watch"] = False     # saved mid-switch (a crash): watch needs locked in
        self.chatty_busy_at = -1e9                    # monotonic: last fight / help ask (chatty auto-off, watch.py)
        self.watch_took_mode: Optional[str] = None     # the mode constant watch switched away from (back when off)
        self._watch_mode_task: Optional[asyncio.Task] = None
        self.watch_quiet_until = 0.0                   # monotonic: "garbis, quiet" pauses constant watch comments
        self._learn_timer: Optional[asyncio.Task] = None
        self.guest_search: Optional[str] = None        # a guest's question waiting for my yes/no
        self.guest_search_until = 0.0                  # monotonic; the yes/no window
        self.moderator = None                          # moderation.Moderator, set by main.py (needs Twitch)
        self.reminders = Reminders()                   # main.py swaps in the saved ones (data/reminders.json)
        self.tasks = Tasks()                           # dynamic commands (tasks.py); main.py: data/tasks.json
        self.hold_until = 0.0                          # monotonic; no stream-event thank-yous before this
        self._last_chat_post = -1e9                    # monotonic time of Garbis's last chat post
        self.turn: Optional[Turn] = None
        self.followup_until = 0.0
        self.last_reply_question = False               # his last reply ended with a question to me
        self.last_long = False                         # his last reply was a story / long answer
        self.last_look = ""                            # what his last reply looked at the screen for ("" = not a look)
        self.last_said = ""                            # his last reply, for the follow-up check (brain.for_me)
        # what he said last, of anything (callouts too): (text, monotonic, in memory?, what he saw) for "what are you
        # talking about?"
        self.last_spoken: tuple[str, float, bool, str] = ("", 0.0, True, "")
        self.queued: Optional[tuple] = None            # a question to him while he talked: (text, t_heard, who)
        self.followup_chain = 0                        # replies in a row to things said without "garbis"
        self._last_sir_turn = -100                     # locked in: the last turn that kept a "sir" (SIR_EVERY_TURNS)
        self.last_turn_end = 0.0
        self.mic_speaking = False
        self.turn_end = None                           # turn_end.TurnEnd, set by main.py (None = a fixed pause)
        self._early: Optional[tuple[int, asyncio.Task]] = None   # (pause id, whisper on the phrase so far)
        self._waited_s = config.MIC_END_SILENCE_MS / 1000       # the pause before my last phrase counted as done
        self.last_talk_at = -1e9                       # monotonic: the last phrase anyone said (mic or call)
        self.recent_comments: list[str] = []           # his last constant-watch comments (WATCH_RECENT_KEEP)
        self.since_simile = 0             # comments since the last one with a simile
        self.mic_muted = False
        self.chat_off = False                          # the app's chat button: no chat recaps, no answers to viewers
        self.mode_status = "ready"
        # 2026-12-10: each run starts its turn numbers somewhere new. The app keeps a list of turns it was told to
        # cut off and skips their audio, and it survives a server restart: counting from 1 again reused those
        # numbers, so some answers after a restart were silently never played ("who am i?", "take a screenshot").
        self._turn_ids = itertools.count((int(time.time()) % 1_000_000) * 1000 + 1)   # stays well under u32
        self.screenshot: Optional[bytes] = None       # latest JPEG of the main monitor (RAM only)
        self.screenshot_at = 0.0
        self.frames: deque = deque(maxlen=16)          # (monotonic, JPEG): recent screenshots, RAM only (get_frames)
        self._prefetch: Optional[asyncio.Task] = None  # grabbing frames while I talk (LOOK_PREFETCH_EVERY_S)
        self.hud_crops: dict[str, bytes] = {}         # latest HUD crops from the app (RAM only), box id -> PNG
        self.hud_at = 0.0
        self.hud_reader = None                         # crops -> callouts.Hud | None (phase 3); None = not yet
        self.obs = None                                # obs.Scenes, set by main.py (OBS_HOST)
        self.camera = None                             # camera.Camera, set by main.py (needs OBS)
        self.pc = None                                 # pc.Pc, set by main.py (apps, videos, sounds on my PC)
        self.on_mic_speech = None                      # async seconds -> None: I said something, not to him (obs.py)
        self.on_app = None                             # conn | None -> None: the active app changed (ready.py)
        self.hud_league = lambda: False                # main.py: in a League match, the app sends the score boxes
        self.on_score_crops = None                     # async crops -> None: watch.py reads the score
        self.on_hud_read = None                        # async Hud -> None: the watcher's danger callouts (main.py)
        self.in_game = lambda: False                   # main.py: in a match ("what am I doing?" is about the game)
        self.game_notes = lambda: ""                   # main.py: what he knows about the game I'm in (watch.py)
        self.comment_now = False                       # I just asked for commentary: the first line comes right away
        self.hud_wanted = lambda: True                 # main.py: only in a Fortnite match (watch.in_fortnite)
        self._screen_requests: dict[int, asyncio.Future] = {}
        self._screen_ids = itertools.count(1)
        self.screen_reason = ""                        # why the app last couldn't send one
        self._last_lines: dict[str, str] = {}          # "open"/"bridge" -> last look line said
        self._tasks: set[asyncio.Task] = set()
        self.segmenters = {
            "mic": SpeechSegmenter("mic", config.MIC_END_SILENCE_MS, self._on_event),
            "desktop": SpeechSegmenter("desktop", config.DESKTOP_END_SILENCE_MS, self._on_event),
        }

    # =========================================================
    # Session handler (see session.py)
    # =========================================================
    def welcome(self) -> dict:
        return {"server_version": __version__, "protocol": PROTOCOL_VERSION,
                "mode": self.brain.mode, "mode_status": self.mode_status, "model": self.brain.model,
                "switches": self._switches_msg()}

    def on_audio(self, source: str, samples):
        self.on_samples(source, samples)

    def on_message(self, msg: dict):
        kind = msg.get("type")
        try:
            if kind == "clip_started":
                self.player.on_clip_started(int(msg["turn_id"]), int(msg["seq"]))
            elif kind == "clip_ended":
                self.player.on_clip_ended(int(msg["turn_id"]), int(msg["seq"]), bool(msg.get("interrupted")))
            elif kind == "set_mode":
                self._spawn(self.set_mode(str(msg.get("mode"))))
            elif kind == "mic_muted":
                self.mic_muted = bool(msg.get("muted"))
            elif kind == "chat_off":
                self.set_chat_off(bool(msg.get("off")), tell_app=False)
            elif kind == "set_switch":
                self.set_switch(str(msg.get("name")), bool(msg.get("on")), by="app")
            elif kind == "longterm_get":
                self._post_longterm()
            elif kind == "longterm_delete":
                self._longterm_removed(self.longterm.remove([str(msg["id"])]) if self.longterm else [])
            elif kind == "screen_unavailable":
                fut = self._screen_requests.pop(int(msg.get("request_id", 0)), None)
                if fut and not fut.done():
                    fut.set_result(None)
                self.screen_reason = str(msg.get("reason", ""))
                log.info("screen unavailable: %s", self.screen_reason or "?")
            else:
                log.debug("ignored message %r", kind)
        except (KeyError, TypeError, ValueError) as e:
            log.warning("bad %s message: %s", kind, e)

    def on_pc(self, conn, msg: dict):
        """pc_status / pc_result from any connected app (session.py)."""
        if self.pc is not None:
            self.pc.on_message(conn, msg)

    def on_pc_gone(self, conn):
        if self.pc is not None:
            self.pc.gone(conn)

    def set_chat_off(self, off: bool, tell_app: bool = True):
        """The chat switch (app button or "garbis, turn off chat commands"): no answers to viewers, in chat or
        out loud, and no chat recaps. A voice switch tells the app, which saves it and updates the button."""
        if off != self.chat_off:
            log.info("chat commands turned %s", "off" if off else "on")
        self.chat_off = off
        if tell_app:
            self.post({"type": "chat_off", "off": off})

    # ---- switches (BIG_UPDATE_PLAN.md §1) ----
    def _switches_msg(self) -> dict:
        return {**self.switches, "chatty_auto": self.chatty_auto}

    def set_switch(self, name: str, on: bool, by: str = "app") -> bool:
        """Flips a stackable mode. `by`: "app" (a button), "voice", "mode" (locking out ends constant watch), "auto"
        (Garbis himself, silently: chatty) or "help" ("garbis, I need help here": chatty on even right after I
        turned it off, and off again by itself once it's calm).
        Every app gets the new state; it's saved. Returns False for an unknown switch."""
        if name not in self.switches:
            log.warning("unknown switch %r", name)
            return False
        if by == "auto" and name == "chatty" and time.monotonic() - self.chatty_manual_at < config.CHATTY_MANUAL_HOLD_S:
            return False                                 # I just set it myself: he leaves it alone for a while
        changed = self.switches[name] != on
        self.switches[name] = on
        if name == "chatty":
            self.chatty_auto = on and by in ("auto", "help")    # "help": I asked for help; he turns it off later
            if by not in ("auto", "help"):
                self.chatty_manual_at = time.monotonic()
        if changed:
            log.info("%s %s (%s)", name.replace("_", " "), "on" if on else "off", by)
            if self.on_switches_changed:
                self.on_switches_changed()
        self.post({"type": "switches", **self._switches_msg()})
        if changed and name == "constant_watch":
            self._watch_mode(on)
            self._post_hud()
        return True

    def _watch_mode(self, on: bool):
        """Constant watch runs in locked in (config.WATCH_MODE, phase 4): on switches to it, off switches back."""
        if on and self.brain.mode != config.WATCH_MODE:
            self.watch_took_mode = self.brain.mode
            self._watch_mode_task = self._spawn(self.set_mode(config.WATCH_MODE))
        elif not on and self.watch_took_mode:
            back, self.watch_took_mode = self.watch_took_mode, None
            if self.brain.mode == config.WATCH_MODE:
                self._watch_mode_task = self._spawn(self.set_mode(back))

    def on_screen(self, request_id: int, jpeg: bytes):
        self.screenshot, self.screenshot_at = jpeg, time.monotonic()
        self.frames.append((self.screenshot_at, jpeg))
        fut = self._screen_requests.pop(request_id, None)
        if fut and not fut.done():
            fut.set_result(jpeg)

    async def get_screenshot(self, timeout: Optional[float] = None) -> Optional[bytes]:
        """A fresh shot of the main monitor if the app answers quickly, else the latest recent one."""
        request_id = next(self._screen_ids)
        fut = asyncio.get_running_loop().create_future()
        self._screen_requests[request_id] = fut
        self.post({"type": "capture_screen", "request_id": request_id})
        try:
            fresh = await asyncio.wait_for(fut, config.SCREEN_REQUEST_TIMEOUT_S if timeout is None else timeout)
            if fresh:
                return fresh
        except asyncio.TimeoutError:
            pass
        finally:
            self._screen_requests.pop(request_id, None)
        if self.screenshot and time.monotonic() - self.screenshot_at < config.SCREENSHOT_MAX_AGE_S:
            return self.screenshot
        return None

    async def get_frames(self) -> list[bytes]:
        """What a look sees (2026-12-14: one still missed what was going on): a fresh shot, one more LOOK_AFTER_S
        later, and the ones grabbed while I asked (_prefetch_frames). Up to LOOK_MAX_FRAMES from the last
        LOOK_WINDOW_S, at least LOOK_MIN_GAP_S apart, oldest first; all but the newest shrunk to LOOK_SMALL_WIDTH.
        [] if there's no screenshot at all."""
        shot = await self.get_screenshot()
        if shot is None:
            return []
        if config.LOOK_AFTER_S > 0:
            await asyncio.sleep(config.LOOK_AFTER_S)
            await self.get_screenshot(timeout=1.0)        # lands in self.frames; none in time: the ones we have
        now = time.monotonic()
        spaced: list[bytes] = []                          # newest first
        last_t = None
        for t, jpeg in reversed(self.frames):
            if now - t > config.LOOK_WINDOW_S:
                break
            if last_t is None or last_t - t >= config.LOOK_MIN_GAP_S:
                spaced.append(jpeg)
                last_t = t
        if not spaced:
            return [shot]                                 # the app didn't answer: the latest recent one
        n = config.LOOK_MAX_FRAMES
        if len(spaced) > n:                               # evenly over the window, newest and oldest kept
            spaced = [spaced[round(i * (len(spaced) - 1) / (n - 1))] for i in range(n)] if n > 1 else spaced[:1]
        spaced.reverse()
        if len(spaced) > 1:
            from .watch import shrink
            try:
                small = await asyncio.to_thread(lambda: [shrink(f, config.LOOK_SMALL_WIDTH) for f in spaced[:-1]])
            except Exception as e:                        # a frame PIL can't read: the newest one still works
                log.warning("look: couldn't shrink the earlier frames (%s); using the newest only", e)
                small = []
            spaced = small + spaced[-1:]
        return spaced

    async def _prefetch_frames(self):
        """While I talk, a frame every LOOK_PREFETCH_EVERY_S, so a look sees what was on screen while I asked, not
        only after. Only while the app is sending screenshots (screen vision on); RAM only, like every screenshot."""
        for _ in range(config.LOOK_PREFETCH_MAX):
            if not self.mic_speaking or time.monotonic() - self.screenshot_at > config.SCREENSHOT_MAX_AGE_S:
                return
            self.post({"type": "capture_screen", "request_id": next(self._screen_ids)})   # answer -> on_screen
            await asyncio.sleep(config.LOOK_PREFETCH_EVERY_S)

    def on_hud(self, crops: dict[str, bytes]):
        """HUD crops from the app (phase 5): read them into a Hud and hand it to the watcher's callouts."""
        if not self.hud_crops:                         # 2026-12-11: app 0.1.6 never sent any, and nothing said so
            log.info("hud: crops arriving (%s)", ", ".join(sorted(crops)))
        self.hud_crops, self.hud_at = crops, time.monotonic()
        if "score_l" in crops:                         # League of Legends' score (league.SCORE_BOXES)
            if self.on_score_crops is not None:
                self._spawn(self.on_score_crops(crops))
            return
        if self.hud_reader is None or self.on_hud_read is None:
            return
        try:
            hud = self.hud_reader(crops)
        except Exception as e:                        # a bad crop must never cost anything else
            log.warning("hud: couldn't read the crops (%s)", e)
            return
        if hud is not None:
            self._spawn(self.on_hud_read(hud))

    def _post_hud(self):
        """Tells the app which HUD rectangles to send, and how often (nothing while constant watch is off,
        or outside a match: the reads would be ignored, and each one is a full-resolution grab on the gaming PC)."""
        from . import hud
        if self.switches.get("constant_watch") and self.hud_league():
            self.post({"type": "hud_crops", "every_ms": config.LEAGUE_SCORE_MS, "boxes": league.SCORE_BOXES})
            return
        wanted = self.switches.get("constant_watch") and self.hud_wanted()
        boxes = (hud.BOXES if config.HUD_READER else config.HUD_BOXES) if wanted else []
        self.post({"type": "hud_crops", "every_ms": config.HUD_EVERY_MS, "boxes": boxes})

    async def _save_screenshot(self):
        """ "garbis, save a screenshot": a fresh one of what he sees, to DATA_DIR/screens (the only time a
        screenshot goes to disk; I ask for it)."""
        shot = await self.get_screenshot()
        if shot is None:
            await self.say([self._cant_see_line()])
            return
        folder = config.DATA_DIR / "screens"
        path = folder / time.strftime("%Y-%m-%d_%H%M%S.jpg")
        try:
            await asyncio.to_thread(lambda: (folder.mkdir(parents=True, exist_ok=True), path.write_bytes(shot)))
        except OSError as e:
            log.warning("screenshot: couldn't save (%s)", e)
            await self.say(["I couldn't save it."])
            return
        log.info("screenshot saved: %s", path)
        await self.say([self._mode_line(config.SCREENSHOT_SAVED_LINES)])

    def on_active_changed(self, conn):
        self._spawn(self._device_changed(conn))

    async def _device_changed(self, conn):
        """Another app took over, or the active one left: drop whatever was in flight."""
        await self._cancel_turn()
        self.player.reset()
        self.screenshot = None                         # a different device = a different screen
        self.frames.clear()
        self.overheard.clear()                         # ... and a different room
        for seg in self.segmenters.values():
            seg.discard()
        self.mic_speaking = False
        self.followup_until = 0.0
        self.last_look = ""
        self.hud_crops = {}                            # logs "crops arriving" again for the new app
        if conn is not None:
            self.ui.set_state("idle", force=True)      # the new app has no state yet
            self._post_mode()
            self._post_hud()
        if self.on_app is not None:
            self.on_app(conn)                          # ready.py loads the model, and keeps trying
        elif conn is not None:
            if self.mode_status != "loading":          # a mode switch loads its own model
                self._spawn(self.brain.wake())         # the model may have unloaded while no app was here

    # =========================================================
    # Audio in
    # =========================================================
    def on_samples(self, source: str, samples):
        seg = self.segmenters[source]
        if source == "mic":
            # while Garbis talks, react to "stop" faster
            seg.end_silence_ms = (config.STOP_END_SILENCE_MS if self.turn
                                  else config.MIC_END_SILENCE_MS)
            seg.pause_ms = config.TURN_CHECK_MS if self.turn_end is not None and self.turn is None else 0
        if source == "desktop" and self._desktop_muted():
            seg.discard()            # that's Garbis's own voice coming back through loopback
            return
        seg.feed(samples)

    async def watchdog(self):
        """Finishes a phrase when the app stops sending frames (muted mic, gated desktop audio)."""
        while True:
            now = time.monotonic()
            for seg in self.segmenters.values():
                seg.tick(now)
            await asyncio.sleep(0.1)

    def _desktop_muted(self) -> bool:
        return (
            self.turn is not None
            or self.player.active
            or time.monotonic() - max(self.last_turn_end, self.player.last_audio_end) < config.DESKTOP_TAIL_S
        )

    def _on_event(self, ev: SpeechEvent):
        if ev.source != "mic":
            if ev.kind == "utterance":
                self.last_talk_at = time.monotonic()
                self._spawn(self._on_utterance(ev, time.monotonic()))
            return
        if ev.kind == "start":
            self.mic_speaking = True
            if (config.LOOK_PREFETCH_EVERY_S > 0 and self.screenshot is not None
                    and time.monotonic() - self.screenshot_at <= config.SCREENSHOT_MAX_AGE_S
                    and (self._prefetch is None or self._prefetch.done())):
                self._prefetch = self._spawn(self._prefetch_frames())
            if self.turn is None:
                self.ui.set_state("listen", "mic")
        elif ev.kind == "pause":
            self._on_pause(ev)
        elif ev.kind == "noise":
            self._take_early(0)
            self.mic_speaking = False
            if self.turn is None:
                self.ui.set_state("idle")
        else:
            self.mic_speaking = False
            self.last_talk_at = time.monotonic()
            self._waited_s = ev.waited_s
            ev.text = self._take_early(ev.pause_id)
            self._spawn(self._on_utterance(ev, time.monotonic()))

    def _on_pause(self, ev: SpeechEvent):
        """I stopped for a moment: start whisper on what I've said so far, and judge whether I'm done (turn_end.py)."""
        self._take_early(0)                          # I went on after an earlier pause: that text is only half of it
        self._early = (ev.pause_id, asyncio.create_task(self.stt.transcribe(ev.audio)))
        self._spawn(self._judge_pause(ev))

    async def _judge_pause(self, ev: SpeechEvent):
        p = await self.turn_end.finished(ev.audio)
        if p is None or self.turn is not None:
            return
        if p >= config.TURN_DONE:
            self.segmenters[ev.source].settle(ev.pause_id, True)
        elif p <= config.TURN_NOT_DONE and len(ev.audio) >= config.TURN_HOLD_MIN_S * 16000:
            self.segmenters[ev.source].settle(ev.pause_id, False, config.MIC_HOLD_SILENCE_MS)

    def _take_early(self, pause_id: int) -> Optional[asyncio.Task]:
        """The transcription started in that pause; one from any other pause is dropped."""
        early, self._early = self._early, None
        if early is None:
            return None
        if pause_id and early[0] == pause_id:
            return early[1]
        early[1].cancel()
        return None

    async def _transcribe(self, ev: SpeechEvent) -> str:
        if ev.text is not None:
            try:
                return await ev.text
            except Exception as e:
                log.warning("early transcription failed (%s: %s)", type(e).__name__, e)
        return await self.stt.transcribe(ev.audio)

    # =========================================================
    # Deciding what to do with a finished phrase
    # =========================================================
    def _heard(self, source: str, text: str, action: str, who=None):
        """`who` (voices.Who, or None): who said it, when voices are on. Ignored phrases go to the overheard buffer."""
        room = self._room(source, who)
        speaker = (room.partition(":")[2] or "someone else") if room else ""
        log.info("[%s] heard%s: %s  -> %s", source, f" ({speaker})" if speaker else "", text, action)
        self.post({"type": "heard", "source": source, "text": text, "action": action, "speaker": speaker})
        if action == "ignored":                          # not meant for him: remembered briefly for "did you hear that"
            self.overheard.add(source, text, self._overheard_who(source, who))
        elif self.transcript:
            self.transcript.heard(source, text, action, speaker)

    # ---- who's talking (voices.py) ----
    def _room(self, source: str, who) -> str:
        """ "room" / "room:NAME" when someone other than me is on my mic, else "" (me, or can't tell)."""
        if source != "mic" or who is None or who.owner:
            return ""
        if who.name:                                     # a voice he learned (a friend)
            return f"room:{self.voices.display(who)}"
        return "room" if who.sure_not_owner else ""

    def _caller(self, source: str, who) -> str:
        """ "desktop:NAME" for a friend on the call he knows by voice (brain.tag: "[guest: NAME]"), else ""."""
        if source != "desktop" or who is None or not who.name or who.owner or self.voices is None:
            return ""
        return f"desktop:{self.voices.display(who)}"

    def _overheard_who(self, source: str, who) -> Optional[str]:
        if who is None:
            return None if source == "mic" else ""
        if who.owner:
            return "you"
        return self.voices.display(who) if who.name else ("" if who.sure_not_owner or source == "desktop" else None)

    def _owner_spoke(self, source: str, who) -> bool:
        """Commands only in my voice (config.OWNER_ONLY_COMMANDS), once my voice is learned. Unsure counts as me;
        desktop audio is never me."""
        if not (config.OWNER_ONLY_COMMANDS and self.voices is not None and self.voices.knows_owner):
            return True
        if source != "mic":
            return False
        return who is None or not (who.sure_not_owner or (who.name and not who.owner))

    def _src(self, turn: "Turn") -> str:
        """The source the brain sees: "room[:NAME]" for someone else on my mic (brain.tag), else the turn's."""
        return turn.speaker or turn.source

    async def _who(self, task):
        if task is None:
            return None
        try:
            return await task
        except Exception as e:                           # a bad phrase must never cost a reply
            log.warning("voices: couldn't tell who's talking (%s)", e)
            return None

    def _mode_line(self, lines: dict) -> str:
        return lines.get(self.brain.mode) or lines[config.DEFAULT_MODE]

    async def _voice_command(self, kind: str, text: str, who):
        """ "garbis, learn my voice" / "learn Christy's voice" / "forget Sam's voice" / "whose voice is this?" """
        if self.voices is None or not self.voices.ready:
            await self.say([config.VOICE_OFF_LINE])
            return
        _, name = commands.voice_command(text) or (kind, "")
        whose = f"{name}'s voice" if name else "your voice"
        if kind == "voice_learn":
            from_call = bool(name) and commands.voice_from_call(text)     # a friend on the call: desktop audio
            # 2026-12-10: "learn christi's voice" (no "from the call") listened to the mic only, while Christi read
            # for a minute on the call. Someone else's voice now comes from wherever they talk first (not my voice)
            source = ("mic" if not name or commands.voice_in_room(text) else "desktop" if from_call else "any")
            learning = self.voices.start_learning(name, source)
            lines = (config.VOICE_LEARN_CALL_LINES if from_call
                     else config.VOICE_LEARN_OTHER_LINES if name else config.VOICE_LEARN_LINES)
            line = lines[self.brain.mode].format(name=name)
            await self.say([line])
            if self.voices.learning is learning:
                learning.started = time.monotonic()      # the clock starts once he's done asking
                if self._learn_timer:
                    self._learn_timer.cancel()
                self._learn_timer = self._spawn(self._learning_timeout(learning))
        elif kind == "voice_forget":
            forgot = self.voices.forget(name)
            if forgot and name and self.longterm is not None:     # the fact he added when he learned it
                fact = _voice_fact(name).lower()
                self._longterm_removed(self.longterm.remove(
                    [f.id for f in self.longterm.facts if f.source == "voice" and f.text.lower() == fact]))
            await self.say([config.VOICE_FORGOT_LINE.format(who=whose) if forgot
                            else config.VOICE_UNKNOWN_NAME_LINE.format(name=name or "yours")])
        else:
            await self.say([self._who_line(who)])

    def _who_line(self, who) -> str:
        if not self.voices.people:
            return "I haven't learned anyone's voice yet. Say: garbis, learn my voice."
        if who is None:
            return "I couldn't tell from that."
        if who.owner:
            return f"That's you, {config.OWNER_REAL_NAME}. Match {round(who.score * 100)} out of 100."
        if who.name:
            return f"That sounds like {self.voices.display(who)}. Match {round(who.score * 100)} out of 100."
        if self.voices.knows_owner:
            return f"I don't know this voice. It's {max(0, round(who.owner_score * 100))} out of 100 like yours."
        return "I don't know this voice."

    async def _learning_phrase(self, ev: SpeechEvent, text: str):
        """While learning a voice, each phrase from the mic goes to it (and nothing else happens with it)."""
        learning = self.voices.learning
        if ev.source == "mic" and (is_stop(text) or ends_conversation(text)):
            self.voices.learning = None
            self._heard("mic", text, "stop")
            await self.say(["Okay, never mind."])
            return
        if self.turn is not None or self.player.active:
            return                                       # his own voice could be in it (speakers)
        self._heard(ev.source, text, "learning voice")
        try:
            done = await self.voices.learn_from(ev.audio)
        except Exception as e:
            log.warning("voices: learning failed (%s)", e)
            self.voices.learning = None
            await self.say([config.VOICE_LEARN_FAILED_LINE])
            return
        if done:
            if self._learn_timer:
                self._learn_timer.cancel()
            whose = "your voice" if learning.name == config.OWNER else f"{learning.display}'s voice"
            if learning.name != config.OWNER:
                self.longterm_add("person", _voice_fact(learning.display), "voice")
            await self.say([config.VOICE_LEARNED_LINE.format(who=whose)])

    async def _learning_timeout(self, learning):
        await asyncio.sleep(config.VOICE_LEARN_TIMEOUT_S)
        if self.voices.learning is learning:
            self.voices.learning = None
            await self.say([config.VOICE_LEARN_FAILED_LINE])

    async def _on_utterance(self, ev: SpeechEvent, t_heard: float):
        if ev.source == "desktop" and self.stt.busy:
            return                                   # mic gets priority on whisper
        # who's talking runs on the CPU while whisper runs on the GPU (~22 ms, so it's always done first)
        who_task = asyncio.ensure_future(self.voices.identify(ev.audio)) if self.voices is not None else None
        text = await self._transcribe(ev)
        t_stt = time.monotonic()
        who = await self._who(who_task)

        if ev.source == "desktop" and self._desktop_muted():
            return
        if not text:
            if ev.source == "mic" and self.turn is None and not self.mic_speaking:
                self.ui.set_state("idle")
            return
        if self.pc is not None and self.pc.deaf(ev.t_start or t_heard):
            # a Soundpad sound is playing: it's in my mic and in the desktop audio, so this is probably the sound
            if ev.source == "mic" and is_stop(text):
                self._heard("mic", text, "stop")
                self._spawn(self._stop_sound())
                if self.turn is not None:
                    await self._cancel_turn()
                    self._end_conversation()
                self.ui.set_state("idle")
                return
            if not (ev.source == "mic" and called(addressing(text)) and self.pc.sure_owner(self.voices, who)):
                log.info("[%s] heard during a sound: %s  -> ignored", ev.source, text)
                return
        learning = self.voices.learning if self.voices is not None else None
        if learning is not None and learning.source == "any" and not (who is not None and who.owner):
            if ev.source == "mic" and is_stop(text):
                await self._learning_phrase(ev, text)
                return
            if self.turn is None and not self.player.active:
                learning.source = ev.source           # first phrase that isn't me: the call or the room, then only that
                log.info("voices: learning %s from the %s", learning.display, ev.source)
        if learning is not None and ev.source == learning.source:
            await self._learning_phrase(ev, text)     # "garbis, learn my voice": this phrase is for that only
            return
        if learning is not None and ev.source == "mic" and is_stop(text):
            await self._learning_phrase(ev, text)     # learning from the call: "garbis, stop" still cancels it
            return
        if ev.source == "desktop" and self.voices is not None:
            self.voices.note_heard(who)              # a friend on the call (squad, phase 8)

        # the window counts from when you started talking, so a long reply that ends after it still counts
        in_followup = (ev.t_start or t_heard) < self.followup_until
        kind = commands.match(text)
        if kind and (kind.startswith("mode_") or kind == "chat_post") and ev.source != "mic":
            kind = None                              # guests can't switch modes or post in chat
        address = addressing(text)
        if kind == "chat_post" and not called(address):
            kind = None                              # posting to everyone needs "garbis", every time
        if kind in ("forget", "lt_remember", "lt_forget") and (ev.source != "mic" or not called(address)):
            kind = None                              # memory: from you, with "garbis"
        if kind and kind.startswith("switch:") and (ev.source != "mic" or not called(address)):
            kind = None                              # stackable modes: from you, with "garbis"
        if kind in ("chat_on", "chat_off") and (ev.source != "mic" or not called(address)):
            kind = None                              # chat on/off: from you, with "garbis"
        if kind and kind.startswith("mod_") and (self.moderator is None or ev.source != "mic" or not called(address)):
            kind = None                              # ban switches: from you, with "garbis"
        if kind == "screenshot_save" and (ev.source != "mic" or not called(address)):
            kind = None                              # saving my screen: from me, with "garbis"
        if kind in ("title_set", "title_write", "game_set", "channel_get") and (
                ev.source != "mic" or not called(address)):
            kind = None                              # your channel: from you, with "garbis"
        if kind and kind.startswith("remind_") and (ev.source != "mic" or not called(address)):
            kind = None                              # reminders: from you, with "garbis"
        if kind and kind.startswith("task_") and (ev.source != "mic" or not called(address)):
            kind = None                              # dynamic commands: from you, with "garbis"
        if kind in ("task_cancel", "task_list") and not self.tasks.items and not (
                kind == "task_list" and self.reminders.items):
            kind = None if kind == "task_cancel" else kind   # "stop that thing" with no commands: not one
        if kind and kind.startswith("voice_") and (ev.source != "mic" or not called(address)):
            kind = None                              # voices: from the mic, with "garbis"
        if kind == "chat" and not (address or in_followup):
            kind = None              # "what's chat saying" without "garbis" (anywhere): not for him
        if (kind == "clip" and "clip that" not in commands._phrase(text)) and not (
                called(address) or in_followup):
            kind = None              # "record that" without "garbis": not for him

        if self.obs is not None and ev.source == "mic" and (called(address) or in_followup) and not (
                kind and kind.startswith(("remind_", "task_"))):
            ask = self.obs.parse(text)               # OBS scenes; "switch to the chat scene" isn't a chat recap
            if ask is not None and (ask.explicit or (not kind and called(address))):
                kind = "obs"
        pc_ask = None                                # apps, videos, sounds on my PC
        if self.pc is not None and not kind and ev.source == "mic" and called(address):
            pc_ask = self.pc.parse(text)
            if pc_ask is not None and pc_ask.kind != "loose":
                kind = "pc"                          # (pc.py checks it's surely me)

        if kind and kind != "voice_who" and not self._owner_spoke(ev.source, who):
            # commands only in my voice (config.OWNER_ONLY_COMMANDS): refused out loud only when said to him
            # and he isn't busy, so a friend's "garbis, lock in" doesn't cut him off mid-sentence
            refuse = (called(address) or in_followup) and self.turn is None
            self._heard(ev.source, text, "refused" if refuse else "ignored", who)
            if refuse:
                self._spawn(self.say([self._mode_line(config.NOT_OWNER_LINES)]))
            return

        if not kind and self.tasks.items:              # a dynamic command goes off (tasks.py)
            name = self.voices.display(who) if (self.voices is not None and who is not None) else ""
            hit = self.tasks.match(text, name, owner=ev.source == "mic" and self._owner_spoke("mic", who))
            if hit and why_echo(self, hit[0], text):
                hit = None                         # his own words coming back through the mic
            if hit:
                task, why = hit
                self._heard(ev.source, text, f"command ({why})", who)
                self.tasks.fired(task)
                self._spawn(self._do_task(task, text, why, name))
                return

        owner = self._owner_spoke("mic", who)              # yes/no answers below: only mine
        if ev.source == "mic" and owner and not kind and called(address):
            calm = commands.chatty_phrase(text)
            if calm is True:                             # "garbis, I need help here": chatty on, silently; he answers
                self.chatty_busy_at = time.monotonic()
                address = "direct"                       # clearly for him, even with "garbis" up front
                if not self.switches.get("chatty"):
                    self.set_switch("chatty", True, by="help")
            elif calm is False and self.switches.get("chatty"):
                kind = "switch:chatty:off"               # "garbis, chill out": chatty off, said like the switch
        if ev.source == "mic" and owner and not kind and self.moderator and self.moderator.awaiting():
            yes = answer_of(text)                    # "should I ban them?" -> "yes" / "no", no "garbis" needed
            if yes is not None:
                self._heard("mic", text, "answer")
                self._spawn(self.moderator.answer(yes))
                return
        if ev.source == "mic" and owner and not kind and self.obs is not None and self.obs.awaiting():
            scene = self.obs.answer(text)            # "which one, Game or Game with chat?" -> "the second one"
            if scene is not None:
                self._heard("mic", text, "answer")
                self._spawn(self.obs.pick(scene))
                return
        if (self.on_mic_speech is not None and ev.source == "mic" and owner and not kind and address is None
                and not in_followup and self.turn is None and not self._room("mic", who)):
            self._spawn(self.on_mic_speech(len(ev.audio) / 16000))
        if ev.source == "mic" and owner and not kind and self._lt_awaiting():
            yes = answer_of(text)                    # "forget this: ...?" -> "yes" / "no"
            if yes is not None:
                self._heard("mic", text, "answer")
                self._spawn(self._lt_answer(yes))
                return
        if ev.source == "mic" and owner and not kind and self._guest_search_awaiting():
            yes = answer_of(text)                    # "should I look that up?" -> "yes" / "no"
            if yes is not None:
                self._heard("mic", text, "answer")
                self._spawn(self._answer_guest_search(yes))
                return

        if ev.source == "mic":
            turn = self.turn
            if turn is not None:
                # ---- Garbis is busy (thinking or talking) ----
                if config.INTERRUPTIONS_ENABLED and is_stop(text) and kind not in ("pc", "obs"):  # "stop the music" / "the stream"
                    self._heard("mic", text, "stop")
                    if turn.event and turn.label == "callout":
                        self.watch_quiet_until = time.monotonic() + config.WATCH_QUIET_S   # no more for a bit
                    await self._cancel_turn()
                    self._end_conversation()       # 2026-12-09: was a fresh window, so he answered the next remark
                    self.ui.set_state("idle")
                    return
                if (turn.source == "mic" and turn.fixed is None and not turn.spoken
                        and turn.text and len(turn.text.split()) <= 3):
                    # "garbis" ... "what's 5+5" -> one question
                    self._heard("mic", text, "merged")
                    merged = f"{turn.text} {text}"
                    await self._cancel_turn()
                    # "garbis" ... "can you see my screen?" is a screen question too
                    self._start_turn(merged, "mic", turn.t_heard, t_stt, vision=wants_screen(merged), who=turn.who)
                    return
                if kind:
                    self._heard("mic", text, "command", who)
                    self._spawn(self._run_command(kind, text, who))
                    return
                if address == "direct" or (address == "named" and text.rstrip().endswith("?")):
                    # 2026-12-10: "how did we do garbis?" said while he finished "Got 'em." was dropped
                    self._heard("mic", text, "queued", who)
                    self.queued = (text, t_heard, who)
                    return
                self._heard("mic", text, "ignored", who)
                return

            # ---- Garbis is idle ----
            if kind:
                self._heard("mic", text, "command", who)
                self._spawn(self._run_command(kind, text, who))
            elif (pc_ask is not None and self.pc.status.allowed and self.pc.sure_owner(self.voices, who)
                  and not wants_screen(text) and not self._about_camera(text, who)):
                self._spawn(self._pc_loose(text, t_heard, t_stt, who))
            elif ((self.switches.get("constant_watch") or self.switches.get("camera")) and called(address)
                  and commands.watch_quiet(text)):
                # "garbis, quiet" / "garbis stop" while he's watching: no comments for a few minutes (watch stays on)
                self._heard("mic", text, "quiet")
                self._end_conversation()
                self.watch_quiet_until = time.monotonic() + config.WATCH_QUIET_S
                self._spawn(self.say([self._mode_line(config.WATCH_QUIET_LINES)]))
            elif (address is not None or in_followup) and config.INTERRUPTIONS_ENABLED and is_stop(text):
                self._heard("mic", text, "stop")             # "garbis stop" after he finished: quiet, not "Stopped."
                self._end_conversation()
                if not self.mic_speaking:
                    self.ui.set_state("idle")
            elif (address in ("named", "mentioned") or (address is None and in_followup)) and ends_conversation(text):
                self._heard("mic", text, "ended")             # "thanks" / "nothing": no speech about it
                self.followup_until = 0.0
                if not self.mic_speaking:
                    self.ui.set_state("idle")
            elif address is None and in_followup and is_reaction(text) and not self.last_reply_question:
                self._heard("mic", text, "ignored", who)      # "haha" / "epic": the window stays open
                if not self.mic_speaking:
                    self.ui.set_state("idle")
            elif address == "direct" or (address == "named" and (in_followup or text.rstrip().endswith("?"))):
                # "garbis, what are you doing?" / mid-conversation "you're funny garbis, keep going": for him
                # (the logs had "garbis what are you doing?" left unanswered six times by the butt-in check)
                self._mic_turn(text, t_heard, t_stt, "reply", who=who)
            elif address in ("named", "mentioned"):              # he decides whether to butt in
                self._mic_turn(text, t_heard, t_stt, "mentioned", optional=True, who=who)
            elif in_followup and self._names_someone_else(text):
                self._heard("mic", text, "ignored", who)      # "kristi, what are you doing?": for her, not him
                if not self.mic_speaking:
                    self.ui.set_state("idle")
            elif in_followup:
                self._mic_turn(text, t_heard, t_stt, "followup", who=who)
                if self.turn is not None:
                    self.turn.unaddressed = True
                    self.turn.check_for_me = config.FOLLOWUP_CHECK_ENABLED and bool(self.last_said)
            else:
                self._heard("mic", text, "ignored", who)
                if not self.mic_speaking:
                    self.ui.set_state("idle")
            return

        # desktop: guests always need the wake word, and never cut Garbis off
        if self.turn is not None:
            self._heard("desktop", text, "ignored", who)
            return
        if kind:
            self._heard("desktop", text, "command")
            self._spawn(self._run_command(kind, text, who))
        elif address == "direct" and self._can_search() and search.wants_search(text):
            self._heard("desktop", text, "ask to search")      # guests only search with my OK
            self._spawn(self._ask_guest_search(text))
        elif address == "direct":
            self._heard("desktop", text, "reply")
            self._start_turn(text, "desktop", t_heard, t_stt, who=who)
        elif address in ("named", "mentioned"):
            self._heard("desktop", text, "mentioned")
            self._start_turn(text, "desktop", t_heard, t_stt, optional=True, who=who)
        else:
            self._heard("desktop", text, "ignored", who)

    def _mic_turn(self, text: str, t_heard: float, t_stt: float, label: str, optional: bool = False, who=None):
        """A question from the mic: exact overheard / search / screen phrases go right away; the rest gets the "let
        him decide" check first (config.DECIDE_ROUTE_PROMPT). In a conversation (follow-ups and replies right after
        he spoke) that check is skipped: it turned "why is that a problem?" and "garbis, watch out" into looks."""
        if not optional and self._about_camera(text, who):
            self._heard("mic", text, "camera", who)
            self._spawn(self._camera_look(text, t_heard, t_stt, who))
            return
        talking = label == "followup" or time.monotonic() < self.followup_until
        long = wants_long(text) or (talking and self.last_long and not optional)
        # a passing mention ("garbis clipped that", "look at garbis go") still gets the butt-in check first:
        # the logs had lots of looks nobody asked for, each one cut off with "garbis stop"
        said, said_at, remembered, about = self.last_spoken
        talked = wants_screen(text) and self._talked_about(text)     # "this drama" we just talked about: no look
        if asks_what_he_meant(text) and said and time.monotonic() - said_at <= config.WHAT_HE_MEANT_S:
            # "what are you talking about?": about what he just said, never a look (2026-12-10, after callouts)
            self._heard("mic", text, label, who)
            context = "" if remembered else config.WHAT_HE_MEANT_CONTEXT.format(
                said=said, about=config.WHAT_HE_MEANT_ABOUT.format(scene=about) if about else "")
            self._start_turn(text, "mic", t_heard, t_stt, optional=optional, context=context, who=who)
        elif wants_heard(text):
            self._heard_turn(text, t_heard, t_stt, optional, who)
        elif self._can_search() and search.wants_search(text):
            self._heard("mic", text, "search", who)
            self._start_turn(text, "mic", t_heard, t_stt, search=True, optional=optional, who=who)
        elif wants_screen(text) and not talked:
            self._heard("mic", text, "look", who)
            self._start_turn(text, "mic", t_heard, t_stt, vision=True, optional=optional, who=who)
        elif talking and not optional and self.last_look and asks_about_look(text) and not talked:
            # he just looked; a question about it needs a fresh look (with the earlier question, since the vision
            # model has no memory: "where is it?" alone doesn't say what "it" is)
            self._heard("mic", text, "look", who)
            turn = self._start_turn(text, "mic", t_heard, t_stt, vision=True, who=who)
            turn.look_text = f"{self.last_look} ... {text}"
        elif talking and not optional:
            self._heard("mic", text, label, who)
            self._start_turn(text, "mic", t_heard, t_stt, who=who).long = long
        elif config.ROUTE_ENABLED and self.brain.spec.get("route") and has_question(text) and not talked:
            turn = self._start_turn(text, "mic", t_heard, t_stt, optional=optional, who=who)
            turn.route, turn.heard_label, turn.long = True, label, long    # _heard() once the route is known
        else:
            self._heard("mic", text, label, who)
            self._start_turn(text, "mic", t_heard, t_stt, optional=optional, who=who).long = long

    def _aside(self, turn: Turn) -> str:
        """What he overheard (or said in a callout) that this message may refer to, for this turn only
        (config.REFERENCE_ASIDE, overheard.relevant). "" most of the time: then the turn costs nothing extra."""
        if turn.event or not turn.text:
            return ""
        said = f" {re.sub(r'[^a-z]+', ' ', turn.text.lower())} "
        notes = self.game_notes() or (config.LEAGUE_NOTES if any(f" {w} " in said for w in config.LEAGUE_WORDS) else "")
        lines = self.overheard.relevant(turn.text)
        if not lines:
            return notes
        log.info("Garbis: (with %d overheard lines it may refer to)", lines.count("\n") + 1)
        return notes + config.REFERENCE_ASIDE.format(lines=lines)

    def _talked_about(self, text: str) -> bool:
        """ "what's your opinion on this drama?" right after we talked about the drama (2026-12-10): "this" points at
        our conversation, not the screen. Only for a bare "this <word>"; SCREEN_PHRASES ("this boss") still look."""
        if screen_phrase(text):
            return False
        word = pointed_word(text)
        if not word or len(word) < 3:
            return False
        # only my own words, and not my screen questions: after a look said "skin", "is this skin rare?" still looks
        recent = getattr(getattr(self.brain, "memory", None), "messages", [])[-config.TALKED_ABOUT_MESSAGES:]
        mine = [str(m.get("content", "")) for m in recent if m.get("role") == "user"]
        said = " ".join(m for m in mine if not wants_screen(m)).lower()
        return re.search(rf"\b{re.escape(word)}", said) is not None

    def _heard_turn(self, text: str, t_heard: float, t_stt: float, optional: bool, who):
        """ "garbis, are you hearing this?" / "is she right?" / "look up if he's right": answered from what was
        overheard (and searched, with a search word). Nothing overheard lately: he says so."""
        optional = optional and addressing(text) == "mentioned"   # "garbis, did you hear that": clearly for him
        if not self.overheard.has_recent():
            if optional:                                   # a passing mention: nothing to chime in about
                self._heard("mic", text, "ignored", who)
                return
            self._heard("mic", text, "heard (nothing)", who)
            self._spawn(self.say([self._mode_line(config.HEARD_NOTHING_LINES)]))
            return
        searching = self._can_search() and wants_heard_search(text)
        self._heard("mic", text, "heard + search" if searching else "heard", who)
        turn = self._start_turn(text, "mic", t_heard, t_stt, search=searching, optional=optional, who=who)
        turn.heard = self.overheard.transcript()

    async def _route(self, turn: Turn) -> bool:
        """ "Let him decide" (brain.decide): answer, search, look at the screen, or answer from what was
        overheard. Always True (the turn goes on); kept as a bool so other routes can end the turn later."""
        if not turn.optional:
            self.ui.set_state("think")           # overheard mentions stay quiet until he decides to speak
        heard = self.overheard.has_recent()
        try:
            choice = await self.brain.decide(turn.text, self._src(turn), heard=heard)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("routing check failed (%s); answering normally", e)
            choice = "ANSWER"
        if choice == "SEARCH" and not self._can_search():
            choice = "ANSWER"
        if choice == "LOOK" and not look_fits(turn.text):
            log.info("Garbis: routed -> LOOK, but it's not a question about the screen; answering")
            choice = "ANSWER"
        log.info("Garbis: routed -> %s", choice)
        if choice == "LOOK":
            turn.vision, turn.optional = True, False
            self._heard(turn.source, turn.text, "look", turn.who)
        elif choice == "SEARCH":
            turn.search, turn.optional = True, False
            self._heard(turn.source, turn.text, "search", turn.who)
        elif choice == "HEARD":
            turn.heard, turn.optional = self.overheard.transcript(), False
            self._heard(turn.source, turn.text, "heard (decided)", turn.who)   # logged: wording for HEARD_PHRASES
        else:
            self._heard(turn.source, turn.text, turn.heard_label or "reply", turn.who)
        return True

    async def _run_command(self, kind: str, text: str, who=None):
        if kind.startswith("voice_"):
            await self._voice_command(kind, text, who)
        elif kind.startswith("switch:"):
            _, name, state = kind.split(":")
            self.set_switch(name, state == "on", by="voice")
            task = self._watch_mode_task
            if name == "constant_watch" and task is not None and not task.done():
                await asyncio.wait([task])               # "Locking in, sir." first, then "Constant watch on."
            line = config.SWITCH_LINES[(name, state == "on")]
            if name == "camera" and state == "on" and not (self.camera is not None and await self.camera.check()):
                line = config.CAMERA_ON_BLIND_LINES
            await self.say([self._mode_line(line)])
        elif kind.startswith("commentary_"):
            on = kind == "commentary_on"
            self.set_switch("constant_watch", on, by="voice")
            if on:
                self.watch_quiet_until, self.comment_now = 0.0, True
            task = self._watch_mode_task
            if task is not None and not task.done():
                await asyncio.wait([task])
            await self.say([self._mode_line(config.COMMENTARY_LINES[on])])
        elif kind == "pc":
            ask = self.pc.parse(text)
            if ask is not None:
                await self.pc.run(ask, who)
        elif kind == "obs":
            await self.obs.run(text, who)
        elif kind.startswith("mode_"):
            await self.set_mode(kind.removeprefix("mode_"))
        elif kind == "chat":
            await self._chat_recap(text)
        elif kind == "chat_post":
            await self._chat_post(text)
        elif kind == "screenshot_save":
            await self._save_screenshot()
        elif kind == "forget":
            await self._cancel_turn()
            self.brain.forget()
            self.overheard.clear()                       # "our conversation's wiped": what he overheard too
            self.last_long = False
            if self.on_memory_changed:
                self.on_memory_changed(True)             # save the empty memory + re-prime the cache
            await self.say([config.FORGET_LINE])
        elif kind == "lt_remember":
            await self._lt_remember(text)
        elif kind == "lt_forget":
            await self._lt_forget(text)
        elif kind in ("chat_on", "chat_off"):
            self.set_chat_off(kind == "chat_off")
            await self.say([config.CHAT_SWITCH_LINES[kind == "chat_on"]])
        elif kind.startswith("mod_"):
            await self.moderator.command(kind)
        elif kind in ("title_set", "title_write", "game_set", "channel_get"):
            await self._channel(kind, text)
        elif kind.startswith("remind_"):
            await self._reminder(text)
        elif kind.startswith("task_"):
            await self._task_command(kind, text)
        else:
            await self.cmds.run(kind, text, self.say)

    async def _reminder(self, text: str):
        """ "garbis, in 5 minutes remind me to ..." / "what are my reminders" / "cancel that reminder"."""
        from . import reminders as rem
        r = self.reminders
        parsed = rem.parse(text, now=r.clock()) or ("",)
        if parsed[0] == "remind_set":
            _, due, task = parsed
            act = re.match(r"^do (?P<x>.+?)(?: go| now)?$", task)    # "remind me to do say something funny": he does it
            if due is None:
                line = config.REMINDER_WHEN_LINE
            elif act:
                ok = r.add(due, "", do=act.group("x")) is not None
                line = config.REMINDER_DO_LINE.format(when=when_words(due, r.clock())) if ok else config.REMINDER_FULL_LINE
            elif r.add(due, task) is None:
                line = config.REMINDER_FULL_LINE
            else:
                line = config.REMINDER_SET_LINE.format(when=when_words(due, r.clock()))
        elif parsed[0] == "remind_cancel":
            gone = r.cancel(everything=parsed[1])
            if not gone:
                line = config.REMINDER_CANCEL_LINES[0]
            elif parsed[1] and len(gone) > 1:
                line = config.REMINDER_CANCEL_LINES["all"].format(n=len(gone))
            else:
                line = config.REMINDER_CANCEL_LINES[1].format(text=gone[0].text or "go off")
        else:
            line = r.summary()
        await self.say([line])

    async def _task_command(self, kind: str, text: str):
        """Dynamic commands (tasks.py): set one (the brain reads my sentence), list them, or stop one / all."""
        t = self.tasks
        if kind == "task_list":
            parts = [t.summary()] if t.items or not self.reminders.items else []
            if self.reminders.items:
                parts.append(self.reminders.summary())
            await self.say([" ".join(parts)])
            return
        if kind == "task_cancel":
            gone = t.cancel(text)
            if not gone:
                line = config.TASK_CANCEL_LINES[0]
            elif len(gone) > 1:
                line = config.TASK_CANCEL_LINES["all"].format(n=len(gone))
            else:
                line = config.TASK_CANCEL_LINES[1].format(what=tasks_mod.describe(gone[0]))
            await self.say([line])
            return
        try:
            parsed = tasks_mod.from_parsed(await self.brain.parse_task(tasks_mod._WAKE.sub("", text).strip()) or {}, text)
        except Exception as e:
            log.warning("tasks: couldn't read %r (%s)", text, e)
            parsed = None
        if parsed is None:                         # not an order after all: answer it like anything else
            log.info("tasks: not a command after all: %r", text)
            self._start_turn(text, "mic")
            return
        what, value = parsed
        if what == "timed":
            secs, say, do = value
            due = self.reminders.clock() + secs
            ok = self.reminders.add(due, "", say=say, do=do) is not None
            await self.say([config.REMINDER_DO_LINE.format(when=when_words(due, self.reminders.clock()))
                            if ok else config.REMINDER_FULL_LINE])
            return
        task = value
        if not t.add(task):
            await self.say([config.TASK_FULL_LINE])
            return
        line = tasks_mod.confirm_line(task)
        known = self.voices.names() if self.voices is not None else []
        if task.trigger == "person" and not any(tasks_mod.name_matches(task.person, n) for n in known):
            line += config.TASK_UNKNOWN_VOICE_LINE.format(name=task.person.title())
        await self.say([line])

    async def _do_task(self, task, said: str = "", why: str = "", name: str = ""):
        """A dynamic command went off: exact words at once, or the brain carries out the instruction (a new line
        every time). Like a callout: not remembered, no follow-up window."""
        if task.say:
            turn = self._start_turn(None, "mic", fixed=[task.say], event=True, label="command")
        else:
            reason = {"phrase": f'someone just said "{said}"', "voice": f'{name or "they"} just said "{said}"',
                      "back": f"I just told you {task.person.title()} is back",
                      "time": "the time I gave you is up"}.get(why, why or "now")
            turn = self._start_turn(config.TASK_DO_PROMPT.format(task=task.do, why=reason), "mic", event=True,
                                    label="command")
        await asyncio.wait([turn.task])
        if turn.spoken:
            self.overheard.said(" ".join(turn.spoken))

    async def do_timed(self, instruction: str):
        """A timed dynamic command came due (reminders.py)."""
        await self._do_task(tasks_mod.Task("time", do=instruction), why="time")

    async def remind(self, line: str):
        """A reminder that came due (reminders.py): one fixed line, like a callout. Not remembered, no follow-up."""
        turn = self._start_turn(None, "mic", fixed=[line], event=True, label="reminder")
        await asyncio.wait([turn.task])
        if turn.spoken:
            self.overheard.said(" ".join(turn.spoken))

    async def _pc_loose(self, text: str, t_heard: float, t_stt: float, who):
        """Sounds like something to do on my PC, worded freely: the model reads it, or he answers like always."""
        self.ui.set_state("think")
        ask = await self.pc.read(text)
        if ask is not None:
            self._heard("mic", text, "command", who)
            await self.pc.run(ask, who)
        elif self.turn is not None:
            self.queued = (text, t_heard, who)               # he started saying something meanwhile
        else:
            self._mic_turn(text, t_heard, t_stt, "reply", who=who)

    def _about_camera(self, text: str, who) -> bool:
        """ "how do I look?", from me. With the camera switch off only when I name the camera: he says it's off."""
        return (self.camera is not None and self._owner_spoke("mic", who)
                and camera.asks(text, in_game=self.in_game())
                and (self.camera.on or re.search(r"\bcam(?:era)?\b|\bwebcam\b|\bsee me\b", text.lower()) is not None))

    async def _camera_look(self, text: str, t_heard: float, t_stt: float, who):
        """ "garbis, how do I look?": what the camera shows (camera.py), then he answers from that."""
        if not self.camera.on:
            await self.say([self._mode_line(config.CAMERA_OFF_LINES)])
            return
        self.ui.set_state("think")
        seen = await self.camera.describe()
        if self.turn is not None:
            self.queued = (text, t_heard, who)               # he started saying something meanwhile
        elif seen is None:
            await self.say([self._mode_line(config.CAMERA_CANT_SEE_LINES)])
        else:
            log.info("camera: %s", seen)
            self._start_turn(text, "mic", t_heard, t_stt, context=config.CAMERA_CONTEXT.format(seen=seen), who=who)

    async def _stop_sound(self):
        try:
            await self.pc.stop_sound()
        except Exception as e:
            log.warning("pc: couldn't stop the sound (%s)", e)

    async def notice(self, line: str, label: str):
        """One fixed line he says by himself. Not remembered, no follow-up window."""
        turn = self._start_turn(None, "mic", fixed=[line], event=True, label=label)
        await asyncio.wait([turn.task])

    async def online(self):
        """The model is loaded and an app just opened (ready.py)."""
        await self.notice(self._mode_line(config.ONLINE_LINES), "online")

    async def _chat_post(self, text: str):
        """ "garbis, say hi to chat": he writes the message, posts it as the bot, and says what he posted."""
        twitch = getattr(self.chat, "twitch", None)
        if twitch is None or not self.chat.connected:
            await self.say([config.CHAT_POST_OFFLINE_LINE])
            return
        if time.monotonic() - self._last_chat_post < config.CHAT_POST_MIN_GAP_S:
            await self.say([config.CHAT_POST_TOO_SOON_LINE])
            return
        await self._cancel_turn()
        self.ui.set_state("think")
        try:
            dictated = commands.dictated_chat_message(text)        # "type test in the chat" -> exactly "test"
            if dictated:
                message = clean_chat_message(dictated, self.brain.mode, exact=True)
            else:
                message = clean_chat_message(await self.brain.compose_chat(text), self.brain.mode)
        except Exception as e:
            log.warning("chat post: couldn't write it (%s)", e)
            await self._speak_error()
            self.ui.set_state("idle")
            return
        if not message or not is_clean(message):
            log.info("chat post: refused %r", message)
            await self.say([config.CHAT_POST_REFUSED_LINE])
            return
        self._last_chat_post = time.monotonic()
        try:
            sent = await asyncio.to_thread(twitch.send_chat, message)
        except Exception as e:
            log.warning("chat post failed: %s", e)
            sent = False
        if not sent:
            await self.say([config.CHAT_POST_FAILED_LINE])
            return
        evicted = self.brain.remember(text, "mic", f"[posted in chat] {message}")   # so he knows he did it
        if self.on_memory_changed:
            self.on_memory_changed(evicted)
        if self.transcript:
            self.transcript.said(message, "posted in chat")
        await self.say([random.choice(config.CHAT_POSTED_LINES)])      # the message itself is in chat

    async def _channel(self, kind: str, text: str):
        """ "garbis, change the title to ..." / "change the game to ..." / "what's my title?" (v3)."""
        twitch = self.cmds.twitch
        if not twitch.ready("broadcaster"):
            await self.say([config.CHANNEL_OFFLINE_LINE])
            return
        _, arg = commands.channel_command(text) or ("", "")
        await self._cancel_turn()
        self.ui.set_state("think")
        try:
            if kind == "channel_get":
                info = await asyncio.to_thread(twitch.channel_info)
                title, game = info.get("title") or "nothing", info.get("game_name") or "not set"
                if not is_clean(title):
                    title = "something I won't read out"
                await self.say([config.CHANNEL_INFO_LINE.format(title=title, game=game)])
                return
            if kind == "game_set":
                try:
                    name = await self.brain.game_name(arg)          # "eldon ring" -> "Elden Ring"
                except Exception as e:
                    log.warning("game name check failed (%s); searching what I heard", e)
                    name = arg
                game = await asyncio.to_thread(twitch.find_game, name or arg)
                if game is None and name != arg:
                    game = await asyncio.to_thread(twitch.find_game, arg)
                if game is None:
                    await self.say([config.GAME_NOT_FOUND_LINE.format(query=arg)])
                    return
                ok = await asyncio.to_thread(twitch.update_channel, game_id=game["id"])
                if ok:
                    self.longterm_add("game", config.LONGTERM_GAME_FACT.format(game=game["name"]), "twitch")
                done, note = config.GAME_SET_LINE.format(game=game["name"]), f"[changed the game] {game['name']}"
            else:
                if kind == "title_write":
                    info = await asyncio.to_thread(twitch.channel_info)
                    title = clean_title(await self.brain.compose_title(text, info.get("game_name", "")))
                else:
                    title = clean_title(arg, exact=True)
                if not title or not is_clean(title):
                    log.info("title: refused %r", title)
                    await self.say([config.TITLE_REFUSED_LINE])
                    return
                ok = await asyncio.to_thread(twitch.update_channel, title=title)
                done, note = config.TITLE_SET_LINE.format(title=title), f"[changed the title] {title}"
        except Exception as e:
            log.warning("channel: %s failed: %s", kind, e)
            await self.say([config.CHANNEL_FAILED_LINE])
            return
        if not ok:
            await self.say([config.CHANNEL_FAILED_LINE])
            return
        evicted = self.brain.remember(text, "mic", note)          # so "what did you change it to?" works
        if self.on_memory_changed:
            self.on_memory_changed(evicted)
        await self.say([done])

    def _chat_prompt(self) -> tuple[str, str]:
        """(prompt with recent chat, "") or ("", a fixed line to say instead: chat turned off / offline / quiet)."""
        if self.chat_off:
            return "", config.CHAT_DISABLED_LINE
        if self.chat is None or not self.chat.connected:
            return "", config.CHAT_OFFLINE_LINE
        msgs = self.chat.since(config.CHAT_SUMMARY_WINDOW_S)[-config.CHAT_SUMMARY_MAX_MESSAGES:]
        if not msgs:
            return "", config.CHAT_QUIET_LINE
        lines = "\n".join(f"{'YOU' if m.mine else safe_name(m.name)}: {' '.join(m.text.split())}" for m in msgs)
        hidden = self.chat.hidden_since(config.CHAT_SUMMARY_WINDOW_S)
        note = config.CHAT_HIDDEN_NOTE.format(count=hidden) if hidden else ""
        return config.CHAT_SUMMARY_PROMPT.replace("{chat}", lines).replace("{hidden}", note), ""   # {question}: brain

    async def _chat_recap(self, text: str):
        """ "garbis, what's chat saying?": an LLM turn with recent chat around the question (v3)."""
        prompt, line = self._chat_prompt()
        if line:
            await self.say([line])
            return
        await self._cancel_turn()
        turn = self._start_turn(text, "mic", context=prompt)
        await asyncio.wait([turn.task])

    async def announce(self, prompt: str):
        """A stream-event thank-you (announcer.py). Waits until he's done saying it."""
        turn = self._start_turn(prompt, "mic", event=True)
        await asyncio.wait([turn.task])

    async def watch_comment(self, prompt: str, scene: str = "", repeat: int = 3) -> bool:
        """Constant watch (watch.py): one short line about the game. Like a thank-you: not remembered, no follow-up
        window, logged as [callout]. False: nothing was said (every sentence dropped, or interrupted)."""
        turn = self._start_turn(prompt, "mic", event=True, label="callout")
        turn.limit = config.WATCH_COMMENT_MAX_SENTENCES
        turn.about = scene
        turn.known_numbers = repeat == config.LEAGUE_REPEAT_WORDS
        shown = config.WATCH_RECENT_SHOWN if turn.known_numbers else config.WATCH_RECENT_KEEP
        turn.avoid, turn.avoid_words = self.recent_comments[-shown:], repeat
        turn.comment = True
        await asyncio.wait([turn.task])
        if turn.spoken:                                  # not in memory, so he'd repeat himself without this
            self.recent_comments = (self.recent_comments + [" ".join(turn.spoken)])[-config.WATCH_RECENT_KEEP:]
            self.overheard.said(" ".join(turn.spoken))   # "what did you say about the storm?" later
            self.since_simile = 0 if any(map(is_simile, turn.spoken)) else self.since_simile + 1
        return bool(turn.spoken)

    async def callout(self, *lines: str):
        """A danger callout (watch.py on_hud, phase 5) or a new score: pre-written, no LLM. Not remembered, no follow-up
        window, logged as [callout]."""
        turn = self._start_turn(None, "mic", fixed=list(lines), event=True, label="callout")
        await asyncio.wait([turn.task])
        if turn.spoken:
            self.overheard.said(" ".join(turn.spoken))

    async def viewer_reply(self, prompt: str, intro: str = ""):
        """A viewer's "@garbis reply: ..." (viewers.py), answered out loud. Like a thank-you (not remembered, no
        follow-up window), but every sentence goes through the word filter. `intro` ("iveann asks: ...") is said
        first, as written, while the answer is made. Waits until he's done."""
        turn = self._start_turn(prompt, "mic", event=True, filtered=True, label="viewer reply")
        turn.intro = intro
        await asyncio.wait([turn.task])

    # =========================================================
    # Modes (ARCHITECTURE.md §8)
    # =========================================================
    def _post_mode(self):
        self.post({"type": "mode", "mode": self.brain.mode, "status": self.mode_status, "model": self.brain.model})

    async def set_mode(self, mode: str):
        if mode not in config.MODES or self.mode_status == "loading":
            return
        if mode == self.brain.mode:
            self._post_mode()
            return
        lines = [config.SWITCHING_LINES[mode]]
        if mode != config.WATCH_MODE and self.switches.get("constant_watch"):
            self.watch_took_mode = None                  # I locked out myself: watch goes off, mode stays mine
            self.set_switch("constant_watch", False, by="mode")
            lines.append(config.WATCH_MODE_OFF_LINE)
        old = self.brain.mode
        self.mode_status = "loading"
        self.brain.mode = mode                   # so the badge shows the target model while loading
        self._post_mode()
        log.info("switching mode %s -> %s", old, mode)
        try:
            await asyncio.gather(self.say(lines), self.brain.switch_mode(mode))
        except Exception as e:
            log.warning("mode switch to %s failed: %s", mode, e)
            self.brain.mode = old
            self.post({"type": "error", "code": "brain_down", "message": f"couldn't load {mode} mode: {e}"})
        finally:
            self.mode_status = "ready"
            self._post_mode()
            if self.on_mode_changed:
                self.on_mode_changed(self.brain.mode)

    # =========================================================
    # Turns
    # =========================================================
    def _start_turn(self, text: Optional[str], source: str, t_heard: float = 0.0,
                    t_stt: float = 0.0, fixed: Optional[list[str]] = None, optional: bool = False,
                    vision: bool = False, context: str = "", event: bool = False, search: bool = False,
                    filtered: bool = False, label: str = "", who=None) -> Turn:
        prev = self.turn
        if prev and prev.task and not prev.task.done():
            prev.task.cancel()                    # two phrases raced -- newest wins
        turn = Turn(next(self._turn_ids), text, source, fixed)
        turn.optional = optional
        turn.vision = vision
        turn.search = search
        turn.context = context
        turn.event = event
        turn.filtered = filtered
        turn.label = label or turn.label
        turn.who, turn.speaker = who, self._room(source, who) or self._caller(source, who)
        if t_heard:
            turn.t_heard, turn.t_stt = t_heard, t_stt
        self.turn = turn
        turn.task = asyncio.create_task(self._run_turn(turn, prev.task if prev else None))
        return turn

    def _end_conversation(self):
        """After "stop": no follow-up window, so the next thing said without "garbis" isn't for him."""
        self.followup_until = 0.0
        self.followup_chain = 0
        self.last_reply_question = False
        self.queued = None
        self.last_look = ""

    async def _cancel_turn(self):
        turn = self.turn
        if turn and turn.task and not turn.task.done():
            turn.task.cancel()
            await asyncio.wait([turn.task])

    async def say(self, lines: list[str]):
        """Speak fixed lines (used by commands). Waits until done or interrupted."""
        await self._cancel_turn()
        turn = self._start_turn(None, "mic", fixed=lines)
        await asyncio.wait([turn.task])

    async def _run_turn(self, turn: Turn, prev_task: Optional[asyncio.Task] = None):
        if prev_task and not prev_task.done():
            await asyncio.wait([prev_task])       # never two turns playing at once
        if turn.route and turn.optional:
            # 2026-12-10: "garbis" mid-sentence asks "should I butt in?" BEFORE routing. Routing first let a LOOK
            # count as "clearly for him": "if i have three garbis running at the same time" (said to a friend)
            # and "i blame you, garbis." both became screen looks.
            if not await self._chime_in(turn):
                self._heard(turn.source, turn.text, turn.heard_label or "mentioned", turn.who)
                return
            turn.optional = False
        if turn.route:
            try:
                if not await self._route(turn):
                    return
            except asyncio.CancelledError:
                if self.turn is turn:
                    self.turn = None
                raise
        if turn.optional and not await self._chime_in(turn):
            return
        if turn.check_for_me and not await self._for_me(turn):
            return
        self.ui.set_state("think")
        sentences: asyncio.Queue = asyncio.Queue()
        clips: asyncio.Queue = asyncio.Queue(maxsize=2)    # synthesize up to 2 sentences ahead

        async def think():
            if turn.fixed is not None:
                for line in turn.fixed:
                    await sentences.put(line)
            elif turn.vision:
                await sentences.put(self._pick("open", config.LOOK_LINES))   # plays while the vision model loads
                bridge_at = time.monotonic() + config.LOOK_BRIDGE_AFTER_S
                frames = await self.get_frames()
                if not frames:
                    await sentences.put(self._cant_see_line())
                else:
                    log.info("look: %d frame%s", len(frames), "" if len(frames) == 1 else "s")
                    answer = aiter(capped(self.brain.stream_sentences(turn.look_text or turn.text, self._src(turn),
                                                                      image=frames if len(frames) > 1 else frames[0]),
                                          max_sentences(turn.text)))
                    first = asyncio.ensure_future(anext(answer, _DONE))
                    try:
                        # still nothing a few seconds after the opener: "hmm, this appears to be..."
                        await asyncio.wait({first}, timeout=max(0.0, bridge_at - time.monotonic()))
                        if not first.done():
                            await sentences.put(self._pick("bridge", config.LOOK_BRIDGES))
                        s = await first
                    finally:
                        first.cancel()
                    if s is not _DONE:
                        turn.t_first_text = time.monotonic()
                        await sentences.put(s)
                        async for s in answer:
                            await sentences.put(s)
            elif turn.search or turn.heard:
                if turn.search:
                    await sentences.put(self._pick("search", config.SEARCH_LINES))   # plays while it searches
                    ctx, instead = await (self._heard_search_context(turn) if turn.heard
                                          else self._search_context(turn.text))
                else:
                    ctx, instead = overheard_mod.context(turn.heard), ""
                if instead:
                    await sentences.put(instead)
                else:
                    async for s in capped(self.brain.stream_sentences(turn.text, self._src(turn), context=ctx),
                                          max_sentences(turn.text, ctx)):
                        if not turn.t_first_text:
                            turn.t_first_text = time.monotonic()
                        await sentences.put(s)
            else:
                if turn.intro:
                    await sentences.put(turn.intro)
                if turn.limit:
                    limit = turn.limit
                elif turn.event:
                    limit = config.CONTEXT_REPLY_MAX_SENTENCES
                elif turn.long:
                    limit = config.LONG_REPLY_MAX_SENTENCES
                else:
                    limit = max_sentences(turn.text, turn.context)
                stream = self.brain.stream_sentences(turn.text, self._src(turn), context=turn.context,
                                                     long=turn.long or wants_long(turn.text or ""),
                                                     aside=self._aside(turn))
                async for s in capped(stream, limit):
                    if not turn.t_first_text:
                        turn.t_first_text = time.monotonic()
                    await sentences.put(s)
            await sentences.put(_DONE)

        async def synthesize():
            told = False                                      # said that he didn't touch the stream
            kept = 0                                          # sentences of this reply already queued to speak
            lost = False                                      # a comment's opening sentence was dropped
            cut = False                                       # the last sentence was a dropped "not X—you're Y"
            while (s := await sentences.get()) is not _DONE:
                if told:
                    continue                                  # the rest of a made-up "Stream ended. That was it."
                s = in_character(s, self.brain.mode)          # locked in: no beeps, "sir"
                if s and turn.event and lost and not kept and (
                        leans_on_previous(s) or turn.comment and len(s.split()) <= 2):
                    log.info("Garbis: (dropped leftover %r)", s)
                    continue                                  # "And you're already on it.", "Got it." with nothing before it
                lost = lost or not kept                       # stays True only if this one is dropped below
                if s and turn.fixed is None and turn.text and not turn.event and claims_stream(turn.text, s):
                    log.warning("Garbis: (dropped %r: he didn't do anything to the stream)", s)
                    told, s = True, self._mode_line(config.OBS_NOT_DONE_LINES)
                if s and turn.fixed is None and (is_figurative(s) or (cut and continues_dropped(s))):
                    log.info("Garbis: (dropped figurative %r)", s)
                    cut = True
                    continue                                  # "You're not just playing—you're carving a legacy"
                cut = False
                if s and turn.comment and is_simile(s) and self.since_simile < config.SIMILE_EVERY:
                    log.info("Garbis: (dropped simile %r)", s)
                    continue                                  # "You're looting like you know where the drops are."
                if s and turn.comment and not turn.known_numbers and reads_out(s, turn.about):
                    log.info("Garbis: (dropped read-out %r)", s)
                    continue                                  # "I'm gliding over ruins in Weeping Waters."
                if s and self.brain.mode == "high" and turn.fixed is None and has_sir(s):
                    if turn.id - self._last_sir_turn < config.SIR_EVERY_TURNS:
                        s = drop_sir(s)                       # "Got it, sir." -> "Got it." (not every reply)
                    else:
                        self._last_sir_turn = turn.id
                if s and turn.fixed is None and kept and (is_filler_question(s) or is_filler_closer(s)):
                    log.info("Garbis: (dropped filler %r)", s)
                    continue                                  # "What's next?" after a reply asks nothing
                if (s and not kept and turn.fixed is None and not (turn.vision or turn.search or turn.event)
                        and turn.text and is_echo(s, turn.text)):
                    log.info("Garbis: (dropped echo %r)", s)
                    continue                                  # "bro said no." -> "Bro said no."
                if s and turn.known_numbers and league.invents_number(s, turn.about):
                    log.info("Garbis: (dropped made-up number %r)", s)
                    continue
                if s and turn.known_numbers and (league.claims(s, turn.about) or (
                        league.said_before(s, turn.avoid) and "VICTORY" not in turn.about)):
                    log.info("Garbis: (dropped old news %r)", s)
                    continue
                if s and turn.avoid and overlaps(s, turn.avoid, turn.avoid_words):
                    log.info("Garbis: (dropped repeat %r)", s)
                    continue                                  # constant watch: "looting like a pro" again
                if not s:
                    continue
                if turn.filtered and not is_clean(s):
                    log.info("Garbis: (skipped a sentence the word filter caught)")
                    continue
                try:
                    # the first clip is the one I'm waiting for; the rest are made while he talks
                    audio = await self.voice.synthesize(s, self.brain.mode, fast=not kept)
                except Exception as e:
                    log.warning("TTS error: %s", e)
                    continue
                if audio:
                    kept += 1
                    await clips.put((s, audio))
            await clips.put(_DONE)

        async def speak():
            seq = 0
            while (item := await clips.get()) is not _DONE:
                sentence, audio = item
                # counted as "said" once it starts playing, so an interrupted
                # sentence still goes into memory as what you heard
                self.player.enqueue(turn.id, seq, sentence, audio,
                                    on_start=functools.partial(self._on_audio_start, turn, sentence))
                seq += 1
            if seq:
                await self.player.finish(turn.id)

        interrupted = False
        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(think())
                tg.create_task(synthesize())
                tg.create_task(speak())
        except asyncio.CancelledError:
            interrupted = True
            self.player.stop(turn.id)
            log.info("Garbis: (interrupted)")
            raise
        except Exception as e:
            log.warning("turn error: %r", e)
            self.player.stop(turn.id)
            if not turn.spoken and not turn.event:      # a missed thank-you isn't worth an error line
                await self._speak_error()
        finally:
            if self.transcript and turn.spoken:
                tags = [turn.label] if turn.event else []
                if interrupted:
                    tags.append("interrupted")
                self.transcript.said(" ".join(turn.spoken), ", ".join(tags))
            if turn.spoken:
                remembered = turn.fixed is None and bool(turn.text) and not turn.event
                self.last_spoken = (" ".join(turn.spoken), time.monotonic(), remembered, turn.about)
            if turn.fixed is None and turn.text and not turn.event:
                said = " ".join(turn.spoken)
                if interrupted and said:
                    said += " ... [you got interrupted here]"
                if said:
                    evicted = self.brain.remember(turn.text, self._src(turn), said)
                    if self.on_memory_changed:
                        self.on_memory_changed(evicted)
            if turn.vision:
                self._spawn(self._restore_after_look())
            if self.turn is turn:
                self.turn = None
                self.last_turn_end = time.monotonic()
                if turn.spoken and not turn.event:   # no follow-up window if he never said anything (or thanked chat)
                    asked = turn.spoken[-1].rstrip(" \"')”’").endswith("?") and not interrupted
                    if turn.fixed is not None:
                        window = config.FIXED_FOLLOWUP_S       # "Clip made!" isn't the start of a conversation
                    else:
                        window = config.FOLLOWUP_AFTER_QUESTION_S if asked else config.FOLLOWUP_SECONDS
                    if turn.source == "mic":
                        self.followup_chain = self.followup_chain + 1 if turn.unaddressed else 0
                    if self.switches.get("chatty"):
                        window *= config.CHATTY_FOLLOWUP_X   # chatty: keep talking without "garbis" a bit longer
                    if self.followup_chain >= config.FOLLOWUP_MAX_CHAIN and not asked:
                        window = 0.0          # enough replies to things not said to him; "garbis" starts again
                    self.last_reply_question = asked
                    self.last_long = turn.fixed is None and (turn.long or wants_long(turn.text or ""))
                    self.last_look = (turn.look_text or turn.text or "") if turn.vision else ""
                    self.last_said = " ".join(turn.spoken)
                    self.followup_until = self.last_turn_end + window
                self.ui.set_state("idle")
                queued, self.queued = self.queued, None
                if queued and time.monotonic() - queued[1] <= config.QUEUED_MAX_AGE_S and not interrupted:
                    text, t_heard, who = queued                  # asked while he talked: answered now
                    self._mic_turn(text, t_heard, time.monotonic(), "reply", who=who)

    def _pick(self, kind: str, lines: dict) -> str:
        """A random line for the current mode, not the one he said last time."""
        options = lines.get(self.brain.mode) or lines[config.DEFAULT_MODE]
        last = self._last_lines.get(kind)
        line = random.choice([o for o in options if o != last] or options)
        self._last_lines[kind] = line
        return line

    # =========================================================
    # Internet search (search.py)
    # =========================================================
    def _can_search(self) -> bool:
        return self.searcher is not None and config.SEARCH_ENABLED

    async def _search_context(self, text: str, query: str = "",
                              template: str = config.SEARCH_CONTEXT) -> tuple[str, str]:
        """(the turn's context with the results, ""), or ("", the line to say instead: failed / nothing found)."""
        if not query:
            query = search.search_query(text)
            if search.is_vague(query):
                try:
                    better = await self.brain.search_rewrite(text)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.warning("couldn't rewrite the search query (%s)", e)
                    better = ""
                if better and not search.needs_context(better):
                    log.info("Garbis: search %r -> %r", query, better)
                    query = better
        try:
            results = await self.searcher.search(query)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("search for %r failed: %s", query, e)
            return "", config.SEARCH_FAILED_LINE
        if not results:
            return "", config.SEARCH_NOTHING_LINE
        return search.context(results, template=template), ""

    async def _heard_search_context(self, turn: Turn) -> tuple[str, str]:
        """ "look up if she's right": the brain turns what was overheard into a query, then the results and the
        overheard lines go in together (config.HEARD_SEARCH_CONTEXT)."""
        try:
            query = await self.brain.heard_query(turn.heard, turn.text)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("couldn't write a search query from what was heard (%s)", e)
            query = ""
        query = query or search.search_query(turn.text)
        log.info("Garbis: searching what was heard: %r", query)
        ctx, instead = await self._search_context(turn.text, query, config.HEARD_SEARCH_CONTEXT)
        return ctx.replace("{query}", query).replace("{heard}", turn.heard), instead

    # =========================================================
    # Permanent memory (longterm.py, BIG_UPDATE_PLAN.md §5)
    # =========================================================
    def _post_longterm(self):
        self.post({"type": "longterm", "facts": self.longterm.as_list() if self.longterm else [],
                   "max": self.longterm.max_facts if self.longterm else 0})

    def _longterm_changed(self):
        """Every app sees the new list; the system prompt changed, so the cache gets re-read when idle."""
        self._post_longterm()
        if self.on_memory_changed:
            self.on_memory_changed(True)

    def _longterm_removed(self, gone: list):
        if gone:
            self._longterm_changed()
        else:
            self._post_longterm()

    def longterm_add(self, kind: str, text: str, source: str):
        """Facts he picks up himself (a voice learned, the game set): quietly, never when full."""
        if self.longterm is None or self.longterm.find_same(text) or self.longterm.full:
            return
        if self.longterm.add(kind, text, source):
            self._longterm_changed()

    async def _lt_remember(self, text: str):
        """ "garbis, remember that my favorite game is Fortnite": the brain writes it as one fact, he says it back."""
        if self.longterm is None:
            await self.say([config.LONGTERM_FAILED_LINE])
            return
        if self.longterm.full:
            await self.say([config.LONGTERM_FULL_LINE])
            return
        await self._cancel_turn()
        self.ui.set_state("think")
        try:
            kind, fact = await self.brain.longterm_fact(text)
        except Exception as e:
            log.warning("permanent memory: couldn't write the fact (%s)", e)
            await self.say([config.LONGTERM_FAILED_LINE])
            return
        if not fact:
            await self.say([config.LONGTERM_NOTHING_LINE])
            return
        if self.longterm.find_same(fact):
            await self.say([config.LONGTERM_ALREADY_LINE])
            return
        saved = self.longterm.add(kind, fact, "me")
        if saved is None:
            await self.say([config.LONGTERM_FULL_LINE])
            return
        self._longterm_changed()
        await self.say([self._mode_line(config.LONGTERM_SAVED_LINES).format(fact=spoken_fact(saved.text))])

    async def _lt_forget(self, text: str):
        """ "garbis, forget that I play Valorant": the brain picks the matching facts, he reads them back and only a
        yes from me removes them. Never more than LONGTERM_FORGET_MAX at once."""
        if self.longterm is None or not self.longterm.facts:
            await self.say([config.LONGTERM_NO_MATCH_LINE])
            return
        await self._cancel_turn()
        self.ui.set_state("think")
        facts = list(self.longterm.facts)
        try:
            numbers = await self.brain.longterm_match(text, self.longterm.numbered())
        except Exception as e:
            log.warning("permanent memory: couldn't match %r (%s)", text, e)
            await self.say([config.LONGTERM_FAILED_LINE])
            return
        picked = [facts[n - 1] for n in numbers if 1 <= n <= len(facts)]
        if not picked:
            await self.say([config.LONGTERM_NO_MATCH_LINE])
            return
        if len(picked) > config.LONGTERM_FORGET_MAX:
            await self.say([config.LONGTERM_TOO_MANY_LINE])
            return
        ids = [f.id for f in picked]
        self.lt_pending = ids
        self.lt_pending_until = float("inf")           # a yes while he's still asking counts too
        self.hold_until = max(self.hold_until, self.lt_pending_until)
        line = (config.LONGTERM_ASK_ONE.format(fact=spoken_fact(picked[0].text)) if len(picked) == 1 else
                config.LONGTERM_ASK_MANY.format(facts="; ".join(spoken_fact(f.text) for f in picked)))
        try:
            await self.say([line])
        finally:
            if self.lt_pending == ids:
                self.lt_pending_until = time.monotonic() + config.LONGTERM_ANSWER_S
                self.hold_until = self.lt_pending_until

    def _lt_awaiting(self) -> bool:
        return self.lt_pending is not None and time.monotonic() < self.lt_pending_until

    async def _lt_answer(self, yes: bool):
        ids, self.lt_pending = self.lt_pending, None
        self.lt_pending_until = self.hold_until = 0.0
        if not ids:
            return
        if not yes:
            await self.say([config.LONGTERM_KEPT_LINE])
            return
        self._longterm_removed(self.longterm.remove(ids))
        await self.say([config.LONGTERM_FORGOT_LINE])

    def _guest_search_awaiting(self) -> bool:
        return self.guest_search is not None and time.monotonic() < self.guest_search_until

    async def _ask_guest_search(self, text: str):
        """A guest wants something looked up: ask me first, then a yes/no from the mic decides."""
        self.guest_search = text
        self.guest_search_until = float("inf")          # a yes while he's still asking counts too
        self.hold_until = max(self.hold_until, self.guest_search_until)    # no thank-yous in the middle
        try:
            await self.say([config.SEARCH_ASK_LINES.get(self.brain.mode, config.SEARCH_ASK_LINES["low"])])
        finally:
            if self.guest_search == text:
                self.guest_search_until = time.monotonic() + config.SEARCH_ANSWER_S
                self.hold_until = self.guest_search_until

    async def _answer_guest_search(self, yes: bool):
        text, self.guest_search = self.guest_search, None
        self.guest_search_until = self.hold_until = 0.0
        if text is None:
            return
        if yes:
            await self._cancel_turn()                   # e.g. still finishing "should I?"
            self._start_turn(text, "desktop", search=True)
        else:
            await self.say([config.SEARCH_DECLINED_LINE])

    def _cant_see_line(self) -> str:
        reason = self.screen_reason.lower()
        if "off" in reason or not reason:
            return config.CANT_SEE_LINE
        if "not allowed" in reason or "permission" in reason or "recording" in reason:
            return config.NO_PERMISSION_LINE
        return config.CANT_CAPTURE_LINE

    async def _restore_after_look(self):
        """Reload the mode's model once Garbis is idle, so the next normal answer is quick again."""
        await asyncio.sleep(0.3)
        while self.turn is not None or self.mode_status == "loading":
            if self.turn is not None and self.turn.vision:
                return                                   # another look is running; it restores afterwards
            await asyncio.sleep(0.3)
        try:
            await self.brain.restore()
        except Exception as e:
            log.warning("couldn't reload %s after looking: %s", self.brain.model, e)

    def _names_someone_else(self, text: str) -> bool:
        """The phrase starts or ends with the name of someone he knows (a learned voice, a person in permanent
        memory, config.FRIEND_NAMES): said to them."""
        words = _words(text)
        if not words:
            return False
        names = {n.lower() for n in config.FRIEND_NAMES}
        if self.voices is not None:
            owner = self.voices.people.get(config.OWNER, {}).get("name", "") if hasattr(self.voices, "people") else ""
            names |= {n.lower() for n in self.voices.names() if n and n != owner}
        if self.longterm is not None:
            names |= {f.text.split()[0].strip(",.'s").lower() for f in self.longterm.facts
                      if f.kind == "person" and f.text[:1].isupper()}
        names.discard(config.WAKE_WORD)
        return words[0] in names or words[-1] in names

    async def _for_me(self, turn: Turn) -> bool:
        """A follow-up without "garbis": ask the brain whether it was said to him (config.FOLLOWUP_CHECK). On no,
        the turn ends silently and the phrase goes to the overheard buffer. A failed check answers (as before)."""
        try:
            ok = await self.brain.for_me(turn.text, self._src(turn), self.last_said)
        except asyncio.CancelledError:
            if self.turn is turn:
                self.turn = None
            raise
        except Exception as e:
            log.warning("follow-up check failed (%s); answering", e)
            return True
        if not ok:
            log.info("Garbis: (not for him)")
            self.overheard.add("mic", turn.text, self._overheard_who("mic", turn.who))
            if self.turn is turn:
                self.turn = None
                if not self.mic_speaking:
                    self.ui.set_state("idle")
        return ok

    async def _chime_in(self, turn: Turn) -> bool:
        """Overheard "garbis" mid-sentence: ask the brain whether to speak up. On no, end the turn silently
        (no thinking face, no memory, no follow-up window)."""
        try:
            chime = await self.brain.should_chime_in(turn.text, self._src(turn))
        except asyncio.CancelledError:
            if self.turn is turn:
                self.turn = None
            raise
        except Exception as e:
            log.warning("chime-in check failed (%s); staying quiet", e)
            chime = False
        log.info("Garbis: %s", "(chiming in)" if chime else "(stayed quiet)")
        if not chime and turn.text:                      # 2026-12-11: kept, so "garbis, what I said earlier" works
            self.overheard.add(turn.source, turn.text, self._overheard_who(turn.source, turn.who))
        if not chime and self.turn is turn:
            self.turn = None
            if not self.mic_speaking:
                self.ui.set_state("idle")
        return chime

    def _on_audio_start(self, turn: Turn, sentence: str):
        if not turn.spoken:
            turn.t_first_audio = time.monotonic()
            self.ui.set_state("speak", turn.source)
            if turn.fixed is None and turn.t_first_text:
                heard = turn.t_stt - turn.t_heard
                first_text = turn.t_first_text - turn.t_stt
                first_audio = turn.t_first_audio - turn.t_first_text
                total = turn.t_first_audio - turn.t_heard
                self.post({"type": "timing", "turn_id": turn.id, "heard_s": round(heard, 3),
                           "first_text_s": round(first_text, 3), "first_audio_s": round(first_audio, 3),
                           "total_s": round(total, 3)})
                if config.SHOW_TIMINGS:
                    log.info("[timing] you stopped talking -> heard: %.2fs | server first words: %.2fs | "
                             "voice: %.2fs | total: %.2fs (+%.2fs waiting to be sure you finished)",
                             heard, first_text, first_audio, total, self._waited_s)
        turn.spoken.append(sentence)
        log.info("Garbis: %s", sentence)

    async def _speak_error(self):
        try:
            line = in_character("My brain server isn't answering, beep boop.", self.brain.mode)
            audio = await self.voice.synthesize(line, self.brain.mode)
            turn_id = next(self._turn_ids)
            self.player.enqueue(turn_id, 0, line, audio)
            await self.player.finish(turn_id)
        except Exception:
            pass

    def _spawn(self, coro):
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(_log_task_error)
        return task


def _log_task_error(task: asyncio.Task):
    if not task.cancelled() and task.exception():
        log.error("task error: %r", task.exception())


def _voice_fact(name: str) -> str:
    return config.LONGTERM_VOICE_FACT.format(name=name)
