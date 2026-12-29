"""Text -> speech, in memory. Playback happens in the app.

Regular mode uses edge-tts (v2's voice settings). Locked in (2026-12-14) uses our own F5-TTS clone of Ryan
(garbis/voice/voice_server.py) when GARBIS_LOCAL_VOICE_URL is set, since Microsoft removed Ryan from edge-tts.
If that service is slow or down he still talks, with edge-tts, and the service is left alone for a while.

Short lines in the local voice are kept on disk (config.VOICE_CACHE_DIR): a callout or "One moment." plays at once
instead of after ~2 s of F5. The fixed lines (callouts, openers...) are made ahead of time while he's idle (prewarm).
"""
import asyncio
import hashlib
import logging
import time
from pathlib import Path
from typing import Callable

import edge_tts
import httpx

from . import config

log = logging.getLogger(__name__)


class Voice:
    def __init__(self, url: str = config.LOCAL_VOICE_URL, client: httpx.AsyncClient | None = None,
                 cache_dir: Path | str = config.VOICE_CACHE_DIR):
        self.url = url.rstrip("/")
        self.client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(config.LOCAL_VOICE_TIMEOUT_S, connect=config.LOCAL_VOICE_CONNECT_S))
        self._skip_until = 0.0                       # local voice failed: edge-tts only until then
        self.cache_dir = Path(cache_dir)

    def _cache_path(self, text: str, steps: int = 0) -> Path:
        tag = config.LOCAL_VOICE_CACHE_TAG + (f"-fast{steps}" if steps else "")
        key = hashlib.sha1(f"{tag}|{text}".encode()).hexdigest()
        return self.cache_dir / f"{key}.mp3"

    def _cacheable(self, text: str) -> bool:
        return len(text.split()) <= config.VOICE_CACHE_MAX_WORDS

    def cached(self, text: str, steps: int = 0) -> bytes | None:
        path = self._cache_path(text, steps)
        try:
            return path.read_bytes() if self._cacheable(text) and path.exists() else None
        except OSError:
            return None

    def _store(self, text: str, audio: bytes, steps: int = 0):
        if not self._cacheable(text):
            return
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            path = self._cache_path(text, steps)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(audio)
            tmp.replace(path)
        except OSError as e:
            log.warning("voice cache: couldn't save (%s)", e)

    def uses_local(self, mode: str) -> bool:
        return bool(self.url) and mode in config.LOCAL_VOICE_MODES

    async def synthesize(self, text: str, mode: str = config.DEFAULT_MODE, fast: bool = False) -> bytes:
        """`mode` picks the voice (config.VOICES): regular and locked in sound different.
        `fast`: someone is waiting for this clip (LOCAL_VOICE_FAST_STEPS). Kept apart in the cache, so a full-quality
        clip is always used when there is one."""
        if self.uses_local(mode):
            steps = config.LOCAL_VOICE_FAST_STEPS if fast else 0
            audio = self.cached(text) or (self.cached(text, steps) if steps else None)
            if audio:
                return audio
            if time.monotonic() >= self._skip_until:
                audio = await self._local(text, steps)
                if audio:
                    self._store(text, audio, steps)
                    return audio
        return await self._edge(text, mode)

    async def prewarm(self, lines: list[str], idle: Callable[[], bool]):
        """Makes the fixed lines in the local voice ahead of time, one at a time, only while he's idle (the voice
        service does one sentence at a time, so this must never be in front of a real reply)."""
        todo = [t for t in dict.fromkeys(lines) if self._cacheable(t) and not self._cache_path(t).exists()]
        if not todo or not self.url:
            return
        log.info("voice cache: making %d fixed lines while idle", len(todo))
        quiet_since = None
        for text in todo:
            while True:
                now = time.monotonic()
                quiet_since = (quiet_since or now) if idle() and now >= self._skip_until else None
                if quiet_since is not None and now - quiet_since >= config.VOICE_PREWARM_IDLE_S:
                    break
                await asyncio.sleep(0.5)
            audio = await self._local(text)
            if audio:
                self._store(text, audio)
        log.info("voice cache: fixed lines ready")

    async def warm(self, text: str):
        """Makes one line now, so it plays at once later (the next possible scores, watch.py)."""
        if self.uses_local(config.WATCH_MODE) and time.monotonic() >= self._skip_until and not self.cached(text):
            audio = await self._local(text)
            if audio:
                self._store(text, audio)

    async def _local(self, text: str, steps: int = 0) -> bytes | None:
        try:
            body = {"text": text, "steps": steps} if steps else {"text": text}
            r = await self.client.post(self.url + "/tts", json=body)
            r.raise_for_status()
            if r.content:
                return r.content
            raise ValueError("empty audio")
        except (httpx.HTTPError, ValueError) as e:
            self._skip_until = time.monotonic() + config.LOCAL_VOICE_RETRY_S
            log.warning("local voice failed (%s: %s); edge-tts for %d s",
                        type(e).__name__, e, config.LOCAL_VOICE_RETRY_S)
            return None

    async def _edge(self, text: str, mode: str) -> bytes:
        v = config.VOICES.get(mode) or config.VOICES[config.DEFAULT_MODE]
        communicate = edge_tts.Communicate(text=text, voice=v["voice"], rate=v["rate"], pitch=v["pitch"])
        audio = bytearray()
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                audio += chunk["data"]
        return bytes(audio)


def fixed_lines(mode: str) -> list[str]:
    """Every pre-written line he can say in `mode`: config's {"low": ..., "high": ...} line tables and the callouts.
    Lines with a {name} in them are left out (they're cached the first time they're said)."""
    tables = [getattr(config, k) for k in dir(config) if k.endswith("_LINES") or k == "LOOK_BRIDGES"]
    tables += list(config.CALLOUT_LINES.values()) + list(config.LEAGUE_CALLS.values())
    out: list[str] = []
    for table in tables:
        if not isinstance(table, dict) or mode not in table:
            continue
        value = table[mode]
        for line in [value] if isinstance(value, str) else value:
            if isinstance(line, str) and "{" not in line:
                out.append(line)
    return out


def mp3_duration(mp3: bytes) -> float:
    """Clip length in seconds, from the constant bitrate (edge-tts and the local voice both use 48 kbit/s).
    Only used for safety timeouts."""
    return len(mp3) * 8 / config.TTS_BITRATE
