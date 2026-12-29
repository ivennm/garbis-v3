"""
Voice commands that skip the LLM: Twitch clips (v2), mode switching and moderation switches (v3).
"""
import asyncio
import logging
import re
from typing import Optional

from . import config, reminders, tasks
from .twitch import Twitch

log = logging.getLogger(__name__)

CLIP_WAIT_S = (3, 3, 4, 5, 5)     # clips take a few seconds to exist; check this often before linking


def _phrase(text: str) -> str:
    return " ".join(re.sub(r"[^a-z' ]+", " ", text.lower()).split())


def match(text: str) -> Optional[str]:
    """Returns "clip", "chat_post", "chat", "chat_on"/"chat_off" (chat_switch), "mode_high" (locked in),
    "mode_low" (regular), a "mod_..." (moderation_command) or None."""
    remind = reminders.parse(text)                  # first: "remind me to clip that" is a reminder, not a clip
    if remind:
        return remind[0]
    task = tasks.command(text)                      # "every time you hear X, say Y" (dynamic commands)
    if task:
        return task
    phrase = _phrase(text)
    voice = voice_command(text)
    if voice:
        return voice[0]
    commentary = commentary_command(phrase)
    if commentary:
        return commentary
    flip = camera_command(phrase) or switch_command(phrase)
    if flip:
        return flip
    mod = moderation_command(phrase)
    if mod:
        return mod
    switch = chat_switch(phrase)
    if switch:
        return switch
    if any(f" {p} " in f" {phrase} " for p in config.FORGET_PHRASES):
        return "forget"
    lt = longterm_command(phrase)
    if lt:
        return lt
    # "save your screen shot" / "save his screenshot" / "save with screenshot": whisper's takes (2026-12-10 logs)
    if re.search(r"\b(?:save|take|grab|keep)\s+(?:a\s+|the\s+|this\s+|my\s+|your\s+|his\s+|with\s+|another\s+|"
                 r"one more\s+)?(?:screenshot|screen shot|screen cap|picture of (?:my |the )?screen)\b|"
                 r"\bscreenshot (?:this|that)\b", phrase):
        return "screenshot_save"       # 2026-12-10: for HUD calibration (phase 3) and for Claude to look at
    channel = channel_command(text)
    if channel:
        return channel[0]
    if any(p in phrase for p in config.CLIP_PHRASES) and not re.search(
            r"\b(?:don't|dont|do not|didn't|didnt|never|not|no need to|stop)\s+(?:\w+\s+)?clip", phrase):
        return "clip"                  # whisper writes "Clip that." / "Clip, that!"; "don't clip that" isn't one
    bare = f" {phrase.replace(chr(39), '')} "
    has = lambda words: any(f" {w.replace(chr(39), '')} " in bare for w in words)   # noqa: E731
    if has(config.CHAT_POST_VERBS) and has(config.CHAT_POST_TARGETS):
        return "chat_post"             # before "chat": "say hi to chat" isn't a recap
    about_him = re.search(r"\b(?:why (?:would|did|do|does|are)(?:nt)? you|whyd you|why you|what did you|you just)\b",
                          phrase.replace("'", ""))      # "say bye chat. why would you say that?" (2026-12-19)
    if not about_him and ((has(config.CHAT_WORDS) and has(config.CHAT_ASKS))
                          or (twitch_chat(bare) and has(config.CHAT_NOUN_ASKS))):
        return "chat"                  # the conversation checks the wake word
    lead = re.sub(r"^(?:hey there|yo yo|hey|hi|hello|yo|ok|okay|oi|ay|aye) (?=garbis\b)", "", phrase)  # "hey garbis lock in"
    for mode, phrases in config.MODE_PHRASES.items():
        if phrase in phrases or lead in phrases:
            return f"mode_{mode}"
    return None


_NAME = r"([a-z][a-z-]{1,20})"
_PRONOUNS = ("her", "his", "their", "them", "him", "this", "that", "the", "a", "your", "our")
_VOICE_VERBS = r"(?:learn|remember|save|memorize|memorise|recognize|recognise)"


def _voice_name(word: str) -> str:
    """ "christy's" / "christys" -> "Christy"; "" for "my" / "her" / ... (no name in it)."""
    if word in _PRONOUNS or word in ("my", "me", "garbis"):
        return ""
    name = word.removesuffix("'s")
    if name == word and len(name) > 3 and name.endswith("s"):
        name = name[:-1]                           # whisper's "christys voice"
    return name.capitalize()


def voice_from_call(text: str) -> bool:
    """ "learn Christy's voice from the call" / "on discord" / "in vc": learn from desktop audio (phase 8)."""
    return bool(re.search(r"\b(?:from|on|in|over|through) (?:the |my |our )?(?:call|discord|desktop|desktop audio|vc|"
                          r"voice chat|party|party chat)\b", _phrase(text)))


def voice_in_room(text: str) -> bool:
    """ "learn Sam's voice, she's here" / "in the room" / "on my mic": learn from the mic only."""
    return bool(re.search(r"\b(?:in (?:the|my) room|on (?:my|the) mic|through (?:my|the) mic|from (?:my|the) mic|"
                          r"(?:she'?s|he'?s|they'?re|is) (?:right )?here)\b", _phrase(text)))


def voice_command(text: str) -> Optional[tuple[str, str]]:
    """Voices (2026-12-10, voices.py): ("voice_learn" | "voice_forget", name) with "" = mine, or ("voice_who", "").
      "learn my voice", "garbis, learn Christy's voice", "this is Christy, learn her voice", "forget Sam's voice",
      "whose voice is this", "who's talking", "do you know my voice"."""
    p = _phrase(text)
    if re.search(r"\b(?:whose voice|who'?s talking|who is talking|who'?s speaking|who is speaking|"
                 r"do you know my voice|do you recognize my voice|who am i)\b", p):
        return "voice_who", ""
    for kind, verbs in (("voice_forget", r"(?:forget|delete|remove|erase)"), ("voice_learn", _VOICE_VERBS)):
        m = re.search(rf"\b{verbs}\s+(?:the\s+voice\s+of\s+([a-z'-]+)|([a-z'-]+)\s+voice)\b", p)
        if not m:
            continue
        word = m.group(1) or m.group(2)
        if word in ("my", "me"):
            return kind, ""
        name = _voice_name(word)
        if not name:                                 # "learn her voice": "this is Christy, ..." says who
            intro = re.search(rf"\b(?:this is|meet|here'?s|it'?s)\s+{_NAME}\b", p)
            name = _voice_name(intro.group(1)) if intro else ""
        return (kind, name) if name else None
    return None


# Permanent memory (2026-12-10, longterm.py). "remember" needs something after it that's a fact ("remember that
# ...", "remember my ...", "remember Christy plays support"), and not a question to him ("do you remember when").
_LT_MEMORY = r"(?:your |the |my )?(?:(?:long term|longterm|long-term|permanent|forever) )?memory"
_LT_REMEMBER = re.compile(
    r"\b(?:(?:please |always |)remember|memorize|memorise|don'?t forget|never forget|keep in mind|note|make a note)"
    r"\s+(?:that|this|my|i|i'm|im|i've|ive|we|we're|our|me|he|she|they|[a-z]+ is|[a-z]+ plays|[a-z]+ likes)\s+[a-z']+"
    rf"|\b(?:add|put|save|store|write)\b.*\b(?:to|in|into) {_LT_MEMORY}"
    r"|\bremember (?:this|that) (?:for good|forever|permanently)")
_LT_NOT_REMEMBER = re.compile(r"\b(?:do|did|can|could|will|would|you|u) (?:you |u )?remember\b|\bremember (?:when|what|who|how|"
                              r"where|why|if|the time|that time)\b|\bremember to\b|\bremember me\b")
_LT_FORGET = re.compile(
    rf"\b(?:forget|delete|remove|erase|drop)\b.*\b(?:from|out of) {_LT_MEMORY}"
    r"|\b(?:forget|stop remembering)\s+(?:that|about|my|i|i'm|im|we|our)\s+\w+"
    r"|\bforget\s+(?:what you know about|everything (?:you know )?about)\s+\w+")
_LT_NOT_FORGET = re.compile(r"\bforget (?:it|that|about it|about that|what i said|i said that|i asked)$|"
                            r"\b(?:don'?t|never|didn'?t|did you|you) forget\b|\bforget about it\b")


def longterm_command(phrase: str) -> Optional[str]:
    """ "lt_remember" ("garbis, remember that my favorite game is Fortnite") / "lt_forget" ("garbis, forget that I
    play Valorant", "remove Christy from your memory") or None. Wiping it all isn't a command on purpose."""
    if _LT_FORGET.search(phrase) and not _LT_NOT_FORGET.search(phrase):
        return "lt_forget"
    if _LT_REMEMBER.search(phrase) and not _LT_NOT_REMEMBER.search(phrase):
        return "lt_remember"
    return None


def watch_quiet(text: str) -> bool:
    """ "garbis, quiet" / "garbis, shh" / "garbis stop" / "be quiet garbis": while constant watch is on, a pause."""
    words = [w for w in _phrase(text).split() if w not in ("garbis", "hey", "ok", "okay", "please", "now", "for", "a",
                                                           "bit", "while", "little", "dude", "bro", "man")]
    bare = " ".join(words)
    return bare in config.STOP_PHRASES or bare in config.WATCH_QUIET_PHRASES


def chatty_phrase(text: str) -> Optional[bool]:
    """Chatty mode by himself (BIG_UPDATE_PLAN.md §3): True for "garbis, I need help here" / "talk me through this",
    False for "garbis, chill out" / "less talking", else None."""
    bare = f" {_phrase(text).replace(chr(39), '')} "
    if any(f" {p.replace(chr(39), '')} " in bare for p in config.CHATTY_CALM_PHRASES):
        return False
    if any(f" {p.replace(chr(39), '')} " in bare for p in config.CHATTY_HELP_PHRASES):
        return True
    return None


def twitch_chat(bare: str) -> bool:
    """ "chat" said as the Twitch chat, not the verb: "what's the chat about" yes, "let's chat about it" no."""
    words = bare.split()
    for i, w in enumerate(words):
        if w in config.CHAT_NOUN_WORDS and not (w in ("chat", "chats") and i and words[i - 1] in config.CHAT_VERB_LEADS):
            return True
    return False


_OFF = (" off ", " disable", " stop ", " deactivate", " no more ", " dont ", " quit ", " quiet")
_ON = (" on ", " enable", " start ", " activate", " go ")
_MOD_LOG = (" ban log ", " band log ", " mod log ", " flag log ", " who got flagged ", " whos flagged ",
            " anyone flagged ", " anybody flagged ", " who should i ban ", " anyone to ban ", " ban list ",
            " banned list ", " ban queue ")


def _switch(bare: str) -> Optional[bool]:
    if any(w in bare for w in _OFF):
        return False
    if any(w in bare for w in _ON) or " mode " in bare:
        return True
    return None


def switch_command(phrase: str) -> Optional[str]:
    """ "garbis, constant watch on" -> "switch:constant_watch:on", "turn off chatty mode" -> "switch:chatty:off"
    (config.SWITCH_PHRASES). Checked before the chat switch: "chatty" isn't "chat commands"."""
    bare = f" {phrase.replace(chr(39), '')} "
    for name, phrases in config.SWITCH_PHRASES.items():
        hit = next((p for p in phrases if f" {p} " in bare), None)
        if hit is None:
            continue
        on = _switch(bare.replace(f" {hit} ", " mode " if hit.endswith("mode") else " "))   # "chatty mode" = on
        return None if on is None else f"switch:{name}:{'on' if on else 'off'}"
    return None


_CAMERA = r"(?:(?:my|the) )?(?:camera|webcam|cam|face ?cam|face)"
_CAMERA_END = r"(?: (?:please|now|for me|again|anymore|garbis))*$"
_CAMERA_OFF = re.compile(rf"\b(?:(?:stop|quit) (?:watching|looking at)|(?:dont|do not) (?:watch|look at)) (?:me|{_CAMERA})"
                         rf"(?: (?:on|through) {_CAMERA})?{_CAMERA_END}|\b(?:camera|webcam) (?:watch|watching) off{_CAMERA_END}|"
                         rf"\b(?:turn off|stop) (?:the )?(?:camera|webcam) (?:watch|watching){_CAMERA_END}")
_CAMERA_ON = re.compile(rf"\b(?:(?:start )?(?:watch|watching)|keep an eye on) (?:{_CAMERA}|me(?: (?:on|through) {_CAMERA})?)"
                        rf"{_CAMERA_END}|\b(?:camera|webcam) (?:watch|watching) on{_CAMERA_END}|"
                        rf"\bturn on (?:the )?(?:camera|webcam) (?:watch|watching){_CAMERA_END}")


def camera_command(phrase: str) -> Optional[str]:
    """ "garbis, watch my camera" / "watch me" -> on, "stop watching me" -> off (camera.py). "Turn off my camera" isn't
    one: that sounds like the camera itself. "Watch me beat this guy" isn't either."""
    bare = phrase.replace("'", "")
    if _CAMERA_OFF.search(bare):
        return "switch:camera:off"
    if _CAMERA_ON.search(bare) and not re.search(r"\b(?:you|were|are|been|not|dont|did|why|is|was)\b", bare):
        return "switch:camera:on"
    return None


def commentary_command(phrase: str) -> Optional[str]:
    """ "garbis, do commentary on my gameplay" / "commentate my game" -> commentary_on, "stop commentating" ->
    commentary_off. 2026-12-25: it went to the LLM, which said "You're in the zone. Keep pushing." and that was it.
    Talking about commentary ("was that commentary good?") isn't a command."""
    bare = f" {phrase.replace(chr(39), '')} "
    if not re.search(r" (?:commentary|commentate|commentating|commentator) ", bare):
        return None
    if re.search(r" (?:stop|quit|no|no more|dont|end|off|disable) ", bare) and " why dont you " not in bare:
        return "commentary_off"
    if re.search(r" (?:commentate|commentating) | (?:do|start|give|begin|turn on|be|want|need) (?:\w+ ){0,3}"
                 r"(?:commentary|commentator) | commentary on(?: please)? $", bare):
        return "commentary_on"
    return None


def chat_switch(phrase: str) -> Optional[str]:
    """ "garbis, turn off chat commands" -> chat_off, "turn on chat commands" -> chat_on (the app's chat button:
    viewers' @garbis messages, in chat and out loud, plus "what's chat saying")."""
    bare = f" {phrase.replace(chr(39), '')} "
    hit = next((p for p in config.CHAT_SWITCH_PHRASES if f" {p} " in bare), None)
    if hit is None:
        return None
    on = _switch(bare.replace(f" {hit} ", " "))
    return None if on is None else f"chat_{'on' if on else 'off'}"


def moderation_command(phrase: str) -> Optional[str]:
    """ "garbis auto ban on" -> mod_auto_on, "read out loud mode off" -> mod_read_off, "read the ban log" ->
    mod_log, "unban them" -> mod_unban (moderation.py)."""
    bare = f" {phrase.replace(chr(39), '')} "
    if " unban " in bare or " undo that ban " in bare or " undo the ban " in bare:
        return "mod_unban"
    if " auto ban " in bare or " autoban " in bare or " auto band " in bare:      # whisper: "auto band"
        on = _switch(bare.replace(" auto ban ", " ").replace(" autoban ", " ").replace(" auto band ", " "))
        return None if on is None else f"mod_auto_{'on' if on else 'off'}"
    if any(w in bare for w in _MOD_LOG):
        return "mod_log"
    if (" out loud " in bare or " aloud " in bare) and (" mode " in bare or " ban" in bare or " flag" in bare):
        on = _switch(bare.replace(" out loud ", " ").replace(" aloud ", " "))
        return None if on is None else f"mod_read_{'on' if on else 'off'}"
    return None


# ---- stream title and game ----
_WAKE = re.compile(rf"^\W*(?:(?:hey|yo|okay|ok)\W+)?{config.WAKE_WORD}\W*|\W*\b{config.WAKE_WORD}\W*$", re.I)
_CHANGE = r"(?:change|set|make|update|switch|rename|put)"
_MY = r"(?:(?:my|the|our)\s+)?(?:stream(?:'s|s)?\s+|twitch\s+)?"
_POLITE = r"(?:(?:can you|could you|would you|will you|please|go ahead and|now)\s+)*"
_TITLE_SET = re.compile(rf"^{_POLITE}{_CHANGE}\s+{_MY}title(?:\s+of the stream)?"
                        rf"(?:\s+(?:to|as|into|say|saying|to say))?\s*:?\s+(?P<x>.+)$", re.I)
# the game needs "to"/"as" and no "make": "garbis, make the game easier" must not search Twitch for "easier"
_GAME_SET = re.compile(rf"^{_POLITE}(?:change|set|switch|update)\s+{_MY}(?:game|category)\s+(?:to|as)\s*:?\s+(?P<x>.+)$",
                       re.I)
_CHANNEL_GET = re.compile(rf"^{_POLITE}(?:what(?:'s| is)|tell me|read(?: me)?)\s+{_MY}(?:title|stream title)"
                          rf"(?:\s+(?:right now|now|again|set to))?\W*$", re.I)     # not "the title of this song"


def channel_command(text: str) -> Optional[tuple[str, str]]:
    """("title_set", words) / ("title_write", request) / ("game_set", game) / ("channel_get", "") or None.
    Your words keep their capitals and punctuation (whisper's final "." is dropped)."""
    t = _WAKE.sub("", " ".join(text.split())).strip()
    if _CHANNEL_GET.match(t):
        return "channel_get", ""
    for pattern, kind in ((_TITLE_SET, "title_set"), (_GAME_SET, "game_set")):
        m = pattern.match(t)
        if m:
            x = m.group("x").strip().strip('"“”').rstrip(".").strip()
            if not x:
                return None
            if kind == "title_set" and _DESCRIBES.search(x.lower()):
                return "title_write", t          # "something funny" / "a title about the boss": Garbis writes it
            return kind, x
    return None


# "garbis, type test in the chat" -> post exactly "test" (2026-11-23). Only these verbs dictate; "say hi to
# chat" / "tell chat I'll be right back" / "ask chat ..." still get written by Garbis.
_DICTATE_VERBS = r"(?:type|typing|write|post|send|put|drop)"
_CHAT = r"(?:the )?(?:twitch )?chat"
_FILLER = r"(?:(?:hey|yo|okay|ok|please|can you|could you|would you|will you|go ahead and|just|now|right now|for me)\s+)*"
_DICTATE_PATTERNS = (
    re.compile(rf"^{_FILLER}{_DICTATE_VERBS}(?: in| into| on| to)? {_CHAT}(?: saying)? (?P<msg>.+)$"),
    re.compile(rf"^{_FILLER}{_DICTATE_VERBS} (?P<msg>.+?) (?:in|into|on|to) {_CHAT}(?: (?:please|for me|right now|now))*$"),
    # 2026-12-19: "say bye in the chat" posted "Say bye, chat." -- "say X IN the chat" is the words themselves
    re.compile(rf"^{_FILLER}say (?P<msg>.+?) (?:in|into|on) {_CHAT}(?: (?:please|for me|right now|now))*$"),
)
# what follows the verb is a description, not the words: "type something funny", "write a joke", "post a hello"
_DESCRIBES = re.compile(r"^(?:something|anything|whatever|some|a|an|smth|stuff)\b|\b(?:message|joke|poem|"
                        r"funny|greeting|shout ?out)\b")


def dictated_chat_message(text: str) -> Optional[str]:
    """The exact words to post for "garbis, type <words> in the chat", or None if Garbis should write it."""
    words = re.sub(r"[^a-z0-9' ]+", " ", text.lower()).split()
    phrase = " ".join(w for w in words if w.split("'")[0] != config.WAKE_WORD)
    for pattern in _DICTATE_PATTERNS:
        m = pattern.match(phrase)
        if m:
            msg = re.sub(r"^(?:the words?|the message|saying|this)\s+", "", m.group("msg")).strip()
            if msg.startswith("that "):
                return None          # "type in chat that I'm on a break": reported speech, Garbis rewrites it
            if msg and not _DESCRIBES.search(msg):
                return msg
            return None
    return None


class Commands:
    def __init__(self, twitch: Optional[Twitch] = None):
        self.twitch = twitch or Twitch()
        self._tasks: set[asyncio.Task] = set()

    async def run(self, kind: str, text: str, say):
        """`say(lines)` speaks fixed lines and waits until they finish (or get interrupted)."""
        if kind == "clip":
            await say(["Clipping!"])
            clip_id = await asyncio.to_thread(self._make_twitch_clip)
            await say(["Clip made!" if clip_id else "Clip failed, sorry beep boop."])
            if clip_id:
                task = asyncio.ensure_future(self._post_clip_link(clip_id))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

    def _make_twitch_clip(self) -> Optional[str]:
        if not self.twitch.ready("broadcaster"):
            log.warning("clip: no broadcaster token -- run tools/twitch_auth.py broadcaster")
            return None
        try:
            clip_id = self.twitch.create_clip()
            log.info("clip created: https://clips.twitch.tv/%s", clip_id)
            return clip_id
        except Exception as e:
            log.warning("clip error: %s", e)
            return None

    async def _post_clip_link(self, clip_id: str, waits=CLIP_WAIT_S):
        """Links the clip in chat once Twitch has finished making it (a dead link is worse than none)."""
        if not self.twitch.ready("bot"):
            return
        try:
            for wait in waits:
                await asyncio.sleep(wait)
                if await asyncio.to_thread(self.twitch.clip_exists, clip_id):
                    await asyncio.to_thread(self.twitch.send_chat, f"Clipped! https://clips.twitch.tv/{clip_id}")
                    return
            log.warning("clip %s never showed up, not linking it", clip_id)
        except Exception as e:
            log.warning("clip link error: %s", e)
