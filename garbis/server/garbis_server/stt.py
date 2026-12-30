"""
Speech to text with faster-whisper: on the RTX 3060 PC when GARBIS_STT_URL is set (voice/stt_server.py), else (or when
it fails) here: GPU int8 first, CPU int8 if that fails.
Transcription settings, junk filter and wake-word fixes are v2's (garbis-v2/stt.py).
"""
import asyncio
import difflib
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import numpy as np

from . import config, cuda

log = logging.getLogger(__name__)

# Whisper "hears" these in noise/silence (from LocalAIVtuber2's filter list + extras)
JUNK = {
    "", "you", "thank you", "thanks", "thanks for watching", "thank you for watching",
    "bye", "okay", "ok", "so", "i", "im sorry", "uh", "um", "hmm", "mm", "oh",
    "im going to put it in the fridge",
}


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9' ]+", "", text.lower()).replace("'", "").strip()


def fix_garbis(text: str) -> str:
    """Map common mishearings of 'garbis' back to 'garbis' (exact list, any 5-8 letter "garb..." word, fuzzy match)."""
    out = []
    for word in text.split():
        clean = word.lower().strip(".,!?;:\"")
        clean = clean[:-1] if clean.endswith("'") else clean
        if clean in config.MISHEARD_GARBIS or (5 <= len(clean) <= 8 and clean.startswith("garb")) or (
            len(clean) >= 5 and difflib.SequenceMatcher(None, clean, config.WAKE_WORD).ratio() >= 0.8
        ):
            # keep trailing punctuation so sentence shape survives ("garbis," / "garbis?")
            tail = word[len(word.rstrip(".,!?;:\"")):]
            out.append(config.WAKE_WORD + tail)
        else:
            out.append(word)
    return " ".join(out)


def clean_transcript(text: str) -> str:
    """Junk filter + wake-word fix + lowercase, exactly what v2 handed to the conversation."""
    if _norm(text) in JUNK:
        return ""
    return fix_garbis(text).lower()


class Transcriber:
    def __init__(self):
        self.model = None
        self.device = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stt")
        self.busy = 0
        self.url = config.STT_URL.rstrip("/")
        self.client: httpx.AsyncClient | None = None
        self._skip_until = 0.0

    def load(self):
        """Blocking. Call from a thread at startup, before any Ollama model is loaded."""
        if config.STT_GPU:                            # before CUDA starts; nothing else in this process uses it
            os.environ["CUDA_VISIBLE_DEVICES"] = config.STT_GPU
        from faster_whisper import WhisperModel

        attempts = [(config.STT_DEVICE, config.STT_COMPUTE_TYPE)]
        if config.STT_DEVICE != "cpu":
            attempts.append(("cpu", "int8"))
        for device, compute in attempts:
            if device == "cuda":
                cuda.preload()
            t = time.perf_counter()
            try:
                model = self._open(WhisperModel, device, compute)
                self.model, self.device = model, device
                self._run(np.zeros(16000, dtype=np.float32))   # warm-up; also proves the GPU works
            except Exception as e:                              # e.g. out of video memory, missing libs
                self.model = self.device = None
                log.warning("whisper on %s failed: %s", device, e)
                continue
            log.info("whisper %s on %s (%s) ready in %.1fs", config.STT_MODEL, device, compute,
                     time.perf_counter() - t)
            return
        raise RuntimeError("whisper could not be loaded on any device")

    @staticmethod
    def _open(WhisperModel, device: str, compute: str):
        """From the local cache first, so a boot without internet still works; download only if missing."""
        kwargs = dict(device=device, compute_type=compute, cpu_threads=config.STT_CPU_THREADS)
        try:
            return WhisperModel(config.STT_MODEL, local_files_only=True, **kwargs)
        except Exception as e:
            log.info("whisper %s not in the local cache (%s); downloading", config.STT_MODEL, type(e).__name__)
            return WhisperModel(config.STT_MODEL, **kwargs)

    async def transcribe(self, audio: np.ndarray) -> str:
        self.busy += 1
        try:
            return clean_transcript(await self._first_answer(audio))
        finally:
            self.busy -= 1

    async def _first_answer(self, audio: np.ndarray) -> str:
        """The 3060's, or from whisper here when it fails or stalls (STT_HEDGE_S): then whichever is done first."""
        loop = asyncio.get_running_loop()
        remote = asyncio.ensure_future(self._remote(audio))
        try:
            await asyncio.wait({remote}, timeout=config.STT_HEDGE_S)
            if remote.done() and remote.result() is not None:
                return remote.result()
            here = loop.run_in_executor(self.executor, self._run, audio)
            if not remote.done():
                await asyncio.wait({remote, here}, return_when=asyncio.FIRST_COMPLETED)
                if remote.done() and remote.result() is not None:
                    here.add_done_callback(lambda f: f.cancelled() or f.exception())     # not needed any more
                    return remote.result()
                if not remote.done():
                    self._skip_until = time.monotonic() + config.STT_URL_RETRY_S
                    log.info("hearing on %s is stalling; whisper here for %d s", self.url, config.STT_URL_RETRY_S)
            return await here
        finally:
            remote.cancel()

    async def _remote(self, audio: np.ndarray) -> str | None:
        """The 3060 PC's answer, or None: not set up, or it failed (then whisper here, for STT_URL_RETRY_S)."""
        if not self.url or time.monotonic() < self._skip_until:
            return None
        if self.client is None:
            self.client = httpx.AsyncClient(timeout=httpx.Timeout(config.STT_URL_TIMEOUT_S, connect=0.7))
        try:
            r = await self.client.post(f"{self.url}/stt", params={"prompt": config.STT_INITIAL_PROMPT or ""},
                                       content=np.asarray(audio, dtype="<f4").tobytes())
            r.raise_for_status()
            return str(r.json()["text"])
        except Exception as e:
            self._skip_until = time.monotonic() + config.STT_URL_RETRY_S
            log.warning("hearing on %s failed (%s: %s); whisper here for %d s", self.url, type(e).__name__, e,
                        config.STT_URL_RETRY_S)
            return None

    def _run(self, audio: np.ndarray) -> str:
        segments, _ = self.model.transcribe(
            audio,
            language="en",
            beam_size=1,
            condition_on_previous_text=False,
            without_timestamps=True,
            vad_filter=False,          # our own VAD already trimmed it
            initial_prompt=config.STT_INITIAL_PROMPT or None,   # helps it hear "garbis" on a weak mic
        )
        parts = [
            s.text for s in segments
            if not (s.no_speech_prob > 0.6 and s.avg_logprob < -1.0)
        ]
        return " ".join(p.strip() for p in parts).strip()
