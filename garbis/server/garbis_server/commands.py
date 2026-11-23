"""
Voice commands that skip the LLM: Twitch clips (v2) and mode switching (v3).
"""
import asyncio
import logging
import re
from typing import Optional

from . import config
from .twitch import Twitch

log = logging.getLogger(__name__)

CLIP_WAIT_S = (3, 3, 4, 5, 5)     # clips take a few seconds to exist; check this often before linking


def _phrase(text: str) -> str:
    return " ".join(re.sub(r"[^a-z' ]+", " ", text.lower()).split())


def match(text: str) -> Optional[str]:
    """Returns "clip", "chat_post", "chat", "mode_high" (locked in), "mode_low" (regular) or None."""
    phrase = _phrase(text)
    if any(p in phrase for p in config.CLIP_PHRASES):   # whisper writes "Clip that." / "Clip, that!"
        return "clip"
    bare = f" {phrase.replace(chr(39), '')} "
    has = lambda words: any(f" {w.replace(chr(39), '')} " in bare for w in words)   # noqa: E731
    if has(config.CHAT_POST_VERBS) and has(config.CHAT_POST_TARGETS):
        return "chat_post"             # before "chat": "say hi to chat" isn't a recap
    if has(config.CHAT_WORDS) and has(config.CHAT_ASKS):
        return "chat"                  # the conversation checks the wake word
    for mode, phrases in config.MODE_PHRASES.items():
        if phrase in phrases:
            return f"mode_{mode}"
    return None


# "garbis, type test in the chat" -> post exactly "test" (2026-11-23). Only these verbs dictate; "say hi to
# chat" / "tell chat I'll be right back" / "ask chat ..." still get written by Garbis.
_DICTATE_VERBS = r"(?:type|typing|write|post|send|put|drop)"
_CHAT = r"(?:the )?(?:twitch )?chat"
_FILLER = r"(?:(?:hey|yo|okay|ok|please|can you|could you|would you|will you|go ahead and|just|now|right now|for me)\s+)*"
_DICTATE_PATTERNS = (
    re.compile(rf"^{_FILLER}{_DICTATE_VERBS}(?: in| into| on| to)? {_CHAT}(?: saying)? (?P<msg>.+)$"),
    re.compile(rf"^{_FILLER}{_DICTATE_VERBS} (?P<msg>.+?) (?:in|into|on|to) {_CHAT}(?: (?:please|for me|right now|now))*$"),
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
