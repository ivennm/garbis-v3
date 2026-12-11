"""
What Garbis overheard (2026-12-10): everything said near him that wasn't for him, for "garbis, are you hearing
this?", "is she right?", "look up if he's right".

Every phrase whisper writes down and Garbis doesn't answer goes into a short rolling buffer, in RAM only (never
on disk, like the screenshot): from the mic (you, or someone else in the room, told apart by voice when
voices.py knows them) and from desktop audio (a call, a stream, a video). An ask about it gets the last minute
or so as that turn's context, so memory and the prompt cache are untouched.

2026-12-11: kept for OVERHEARD_REMEMBER_S (10 min), with his own callouts and comments (they aren't in memory
either), so a normal question that refers back to something ("is that true?", "what was I saying earlier?", or
one that shares a word with it) gets those lines too (relevant(), config.REFERENCE_ASIDE).
"""
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Optional

from . import config


@dataclass
class Line:
    at: float           # monotonic, when the phrase ended
    source: str         # "mic" | "desktop"
    text: str
    who: Optional[str]  # "you" (the owner), a known name, "" (someone else, unknown), None (can't tell: no voices),
                        # GARBIS (his own callout or comment, said out loud)


GARBIS = "\0garbis"     # Line.who for his own lines; can't clash with a name


def _phrase(text: str) -> str:
    return " " + " ".join(re.findall(r"[a-z']+", text.lower().replace("’", "'"))) + " "


def wants_heard(text: str) -> bool:
    """ "are you hearing this", "did you hear that", "is she right", "back me up" (config.HEARD_PHRASES), but not
    "can you hear me" (that's about my mic)."""
    t = _phrase(text)
    if any(f" {p} " in t for p in config.HEARD_NOT_PHRASES):
        return False
    return any(f" {p} " in t for p in config.HEARD_PHRASES)


def wants_heard_search(text: str) -> bool:
    """ "look up if she's right", "fact check that": an overheard ask that needs the internet too."""
    t = _phrase(text)
    return any(f" {p} " in t for p in config.HEARD_SEARCH_WORDS)


_STOP = frozenset("""
about above after again against also always around away back been before being below between both cause come
could didn doesn does doing done down each even ever every from going gonna gotta have having here hers herself
himself into just know like little made make many maybe more most much must need never next only other ours over
really right said same should some still such sure take than that thats their theirs them then there these they
thing things think this those though thought through today told very want wanna was were what whats when where
which while will with would yeah your yours youre okay alright actually literally garbis hey guys dude last
first time good great nice cool keep stuff look looks looking gets getting says saying talk talking tell
dont cant wont isnt wasnt arent werent didnt doesnt aint couldnt wouldnt shouldnt havent hasnt theyre theres
""".split())
# Asking about something said a while ago. Not a bare "before" / "back to" ("go back to the zone before it closes").
_RECALL = re.compile(r"\b(?:earlier|a (?:minute|sec|second|while|bit) ago|remember (?:what|when|how|who|that thing)|"
                     r"we were (?:talking|saying)|i (?:was|were) (?:just )?(?:saying|talking)|like i said|as i said|"
                     r"what did i (?:just )?say|did i (?:just )?say|i told you|i mentioned|"
                     r"what (?:you|he|she|they) (?:just )?said|(?:you|he|she|they) just said|said (?:earlier|before)|"
                     r"what (?:was|were) (?:i|we) (?:saying|talking))\b")
_POINTS_BACK = re.compile(r"\b(?:that|it|this|those|these|he|she|they|him|her|them|his|hers|their|true|right|wrong|"
                          r"agree|lying|serious)\b")


def _keywords(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9']+", text.lower().replace("’", "'"))
    return {w.rstrip("s").replace("'", "") for w in words if len(w) >= 4 and w.replace("'", "") not in _STOP}


class Overheard:
    def __init__(self, keep_s: float = config.OVERHEARD_KEEP_S, max_lines: int = config.OVERHEARD_MAX_LINES,
                 remember_s: float = config.OVERHEARD_REMEMBER_S):
        self.keep_s = keep_s            # an ask about it ("did you hear that?") gets this much
        self.remember_s = max(remember_s, keep_s)   # a reference back can reach this far
        self.lines: deque[Line] = deque(maxlen=max_lines)

    def add(self, source: str, text: str, who: Optional[str] = None, at: Optional[float] = None):
        text = " ".join(text.split())
        if text:
            self.lines.append(Line(at if at is not None else time.monotonic(), source, text, who))

    def said(self, text: str, at: Optional[float] = None):
        """His own callout or comment, said out loud (not in memory): "what did you say about the storm?" """
        self.add("garbis", text, GARBIS, at)

    def recent(self, now: Optional[float] = None) -> list[Line]:
        """What others (and I) said in the last keep_s: not his own lines."""
        now = time.monotonic() if now is None else now
        return [ln for ln in self.lines if now - ln.at <= self.keep_s and ln.who != GARBIS]

    def has_recent(self, now: Optional[float] = None) -> bool:
        """Something said by someone else (or on the call) lately: what "are you hearing this" can be about."""
        return any(ln.who != "you" or ln.source == "desktop" for ln in self.recent(now))

    def relevant(self, text: str, now: Optional[float] = None) -> str:
        """The lines my message may refer to, labelled, oldest first ("" for none: the turn costs nothing extra):
        - "what was I saying earlier?" / "remember what he said": the last REFERENCE_MAX_LINES of the 10 minutes
        - one that points back ("is that true?", "he's wrong"): the last REFERENCE_JUST_LINES from REFERENCE_JUST_S
          (not his own callouts)
        - and any line in the 10 minutes sharing a word with it ("garbis, which sushi place was it?" -> "sushi")."""
        now = time.monotonic() if now is None else now
        lines = [ln for ln in self.lines if now - ln.at <= self.remember_s]
        if not lines:
            return ""
        t = " ".join(re.findall(r"[a-z']+", text.lower().replace("’", "'")))
        if _RECALL.search(t):
            picked = lines[-config.REFERENCE_MAX_LINES:]
        else:
            words = _keywords(text)
            picked = [ln for ln in lines if words & _keywords(ln.text)]
            if _POINTS_BACK.search(t):
                # what others (and I) just said; his own lines only by a shared word ("where'd it go?" isn't about
                # his last callout)
                just = [ln for ln in lines if now - ln.at <= config.REFERENCE_JUST_S and ln.who != GARBIS]
                picked += just[-config.REFERENCE_JUST_LINES:]
            unique = {id(ln): ln for ln in picked}.values()          # a line can be picked both ways
            picked = sorted(unique, key=lambda ln: ln.at)[-config.REFERENCE_MAX_LINES:]
        out = []
        for ln in picked:
            words = ln.text if len(ln.text) <= config.REFERENCE_LINE_CHARS else \
                ln.text[:config.REFERENCE_LINE_CHARS].rsplit(" ", 1)[0] + "..."
            mins = int((now - ln.at) // 60)
            out.append(f"{label(ln)}{f' ({mins} min ago)' if mins >= 1 else ''}: {words}")
        return "\n".join(out)

    def clear(self):
        self.lines.clear()

    def transcript(self, now: Optional[float] = None) -> str:
        """The recent lines, oldest first, one per line: "Christy (in the room): ...", "On the call: ...". """
        return "\n".join(f"{label(ln)}: {ln.text}" for ln in self.recent(now))


def label(ln: Line) -> str:
    if ln.who == GARBIS:
        return "You (Garbis), out loud"
    if ln.source == "desktop":
        return f"{ln.who} (on the call)" if ln.who and ln.who != "you" else "On the call / desktop audio"
    if ln.who == "you":
        return "Me"
    if ln.who is None:
        return "Near my mic (me or someone with me)"
    return f"{ln.who} (in the room)" if ln.who else "Someone else in the room"


def context(lines: str) -> str:
    """The turn's context for an ask about what was overheard ({question} goes in by brain.messages)."""
    return config.OVERHEARD_PROMPT.replace("{heard}", lines)
