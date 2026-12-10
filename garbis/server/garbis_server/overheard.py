"""
What Garbis overheard (2026-12-10): everything said near him that wasn't for him, for "garbis, are you hearing
this?", "is she right?", "look up if he's right".

Every phrase whisper writes down and Garbis doesn't answer goes into a short rolling buffer, in RAM only (never
on disk, like the screenshot): from the mic (you, or someone else in the room, told apart by voice when
voices.py knows them) and from desktop audio (a call, a stream, a video). An ask about it gets the last minute
or so as that turn's context, so memory and the prompt cache are untouched.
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
    who: Optional[str]  # "you" (the owner), a known name, "" (someone else, unknown), None (can't tell: no voices)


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


class Overheard:
    def __init__(self, keep_s: float = config.OVERHEARD_KEEP_S, max_lines: int = config.OVERHEARD_MAX_LINES):
        self.keep_s = keep_s
        self.lines: deque[Line] = deque(maxlen=max_lines)

    def add(self, source: str, text: str, who: Optional[str] = None, at: Optional[float] = None):
        text = " ".join(text.split())
        if text:
            self.lines.append(Line(at if at is not None else time.monotonic(), source, text, who))

    def recent(self, now: Optional[float] = None) -> list[Line]:
        now = time.monotonic() if now is None else now
        return [ln for ln in self.lines if now - ln.at <= self.keep_s]

    def has_recent(self, now: Optional[float] = None) -> bool:
        """Something said by someone else (or on the call) lately: what "are you hearing this" can be about."""
        return any(ln.who != "you" or ln.source == "desktop" for ln in self.recent(now))

    def clear(self):
        self.lines.clear()

    def transcript(self, now: Optional[float] = None) -> str:
        """The recent lines, oldest first, one per line: "Christy (in the room): ...", "On the call: ...". """
        return "\n".join(f"{label(ln)}: {ln.text}" for ln in self.recent(now))


def label(ln: Line) -> str:
    if ln.source == "desktop":
        return f"{ln.who} (on the call)" if ln.who and ln.who != "you" else "On the call / desktop audio"
    if ln.who == "you":
        return "You (owner)"
    if ln.who is None:
        return "Near the mic (you or someone with you)"
    return f"{ln.who} (in the room)" if ln.who else "Someone else in the room"


def context(lines: str) -> str:
    """The turn's context for an ask about what was overheard ({question} goes in by brain.messages)."""
    return config.OVERHEARD_PROMPT.replace("{heard}", lines)
