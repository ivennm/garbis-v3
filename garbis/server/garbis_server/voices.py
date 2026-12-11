"""
Who's talking (2026-12-10): voiceprints with TitaNet-small through sherpa-onnx, on the CPU (~22 ms a phrase).

"garbis, learn my voice" -> about VOICE_LEARN_S of talking -> a voiceprint saved in data/voices.json. Friends the
same way ("garbis, learn Christy's voice"). Learning again on another device (phone, laptop) adds a voiceprint
instead of replacing it, since every mic sounds different; a phrase is compared with all of them.

Off (everything works as before) until the model file is there (tools/get_voice_model.sh) and my voice is learned.
"""
import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import numpy as np

from . import config, store

log = logging.getLogger(__name__)

RATE = 16000


@dataclass
class Who:
    name: str            # config.OWNER, a learned name, or "" (someone I don't know)
    score: float         # how well it matched that name (0 for "")
    owner_score: float   # how well it matched me
    seconds: float

    @property
    def owner(self) -> bool:
        return self.name == config.OWNER

    @property
    def sure_not_owner(self) -> bool:
        """Sure enough it isn't me to refuse a command: a long enough phrase that clearly doesn't sound like me."""
        return not self.owner and self.seconds >= config.VOICE_MIN_S and self.owner_score < config.VOICE_NOT_OWNER


@dataclass
class Learning:
    name: str            # key in voices.json (config.OWNER or a lowercase name)
    display: str         # how Garbis says it ("Christy")
    prints: list = field(default_factory=list)
    seconds: float = 0.0
    started: float = field(default_factory=time.monotonic)
    source: str = "mic"  # "desktop": learning a friend from the call (phase 8); "any": the first source they talk on

    @property
    def done(self) -> bool:
        return self.seconds >= config.VOICE_LEARN_S

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.started > config.VOICE_LEARN_TIMEOUT_S


class Voices:
    def __init__(self, path: Path = config.DATA_DIR / config.VOICES_FILE, model: Path = config.VOICE_MODEL):
        self.path = Path(path)
        self.model_path = Path(model)
        self.extractor = None
        self.people: dict[str, dict] = {}       # key -> {"name": display, "prints": [[...], ...]}
        self.learning: Optional[Learning] = None
        self.heard_at: dict[str, float] = {}    # key -> monotonic: friends recognised on the call (squad())

    # ---- setup ----
    def load(self):
        raw = store.read_json(self.path, {})
        self.people = {k: v for k, v in raw.items() if isinstance(v, dict) and v.get("prints")}
        if not self.model_path.is_file():
            log.warning("voices: no model at %s (tools/get_voice_model.sh) -- voice recognition off", self.model_path)
            return
        try:
            import sherpa_onnx
            cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(self.model_path), num_threads=2)
            self.extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
        except Exception as e:                       # not installed, or a bad model file
            log.warning("voices: couldn't load the voice model (%s) -- voice recognition off", e)
            return
        log.info("voices: ready, knows %s", ", ".join(self.names()) or "nobody yet")

    @property
    def ready(self) -> bool:
        return self.extractor is not None

    @property
    def knows_owner(self) -> bool:
        return self.ready and config.OWNER in self.people

    def names(self) -> list[str]:
        return [v["name"] for v in self.people.values()]

    def save(self):
        store.write_json(self.path, self.people)

    # ---- recognising ----
    def embed(self, audio: np.ndarray) -> np.ndarray:
        stream = self.extractor.create_stream()
        stream.accept_waveform(RATE, np.asarray(audio, dtype=np.float32))
        stream.input_finished()
        v = np.asarray(self.extractor.compute(stream), dtype=np.float32)
        return v / (np.linalg.norm(v) or 1.0)

    def identify_embedding(self, emb: np.ndarray, seconds: float) -> Who:
        best, best_score, owner_score = "", -1.0, -1.0
        for key, person in self.people.items():
            score = max(float(np.dot(emb, np.asarray(p, dtype=np.float32))) for p in person["prints"])
            if key == config.OWNER:
                owner_score = score
            if score > best_score:
                best, best_score = key, score
        if best_score >= config.VOICE_MATCH:
            return Who(best, best_score, owner_score, seconds)
        return Who("", 0.0, owner_score, seconds)

    async def identify(self, audio) -> Optional[Who]:
        """None when voice recognition is off (no model, no voices learned, or not real audio)."""
        if not self.ready or not self.people or not isinstance(audio, np.ndarray) or not len(audio):
            return None
        emb = await asyncio.to_thread(self.embed, audio)
        return self.identify_embedding(emb, len(audio) / RATE)

    def display(self, who: Who) -> str:
        """How the transcript and prompt name them: "" for me or someone unknown."""
        if who.owner or not who.name:
            return ""
        return self.people.get(who.name, {}).get("name", who.name)

    # ---- learning ----
    def start_learning(self, display: str = "", source: str = "mic") -> Learning:
        key = config.OWNER if not display else display.lower()
        self.learning = Learning(key, display or config.OWNER, source=source)
        return self.learning

    # ---- who's on the call (phase 8) ----
    def note_heard(self, who: Optional[Who]):
        """A phrase from desktop audio in a friend's voice: they're on the call now."""
        if who is not None and who.name and not who.owner:
            self.heard_at[who.name] = time.monotonic()

    def squad(self, window: float = config.SQUAD_WINDOW_S) -> list[str]:
        """Friends heard on the call lately, most recent first (display names)."""
        now = time.monotonic()
        recent = sorted(((t, k) for k, t in self.heard_at.items() if now - t <= window and k in self.people),
                        reverse=True)
        return [self.people[k]["name"] for _, k in recent]

    def _fits(self, lr: Learning, emb: np.ndarray) -> bool:
        """Learning from the call: skip a phrase that's someone he knows, or (after two) unlike the rest."""
        for key, person in self.people.items():
            if key == lr.name:
                continue
            if max(float(np.dot(emb, np.asarray(p, dtype=np.float32))) for p in person["prints"]) >= config.VOICE_MATCH:
                log.info("voices: skipped a call phrase: sounds like %s", person["name"])
                return False
        if len(lr.prints) >= 2:
            mean = np.mean(lr.prints, axis=0)
            same = float(np.dot(emb, mean / (np.linalg.norm(mean) or 1.0)))
            if same < config.VOICE_LEARN_SAME:
                log.info("voices: skipped a call phrase: a different voice (%.2f)", same)
                return False
        return True

    async def learn_from(self, audio) -> bool:
        """Adds one phrase to the voice being learned. True once there's enough (then it's saved)."""
        lr = self.learning
        if lr is None or not self.ready or not isinstance(audio, np.ndarray) or len(audio) < RATE // 2:
            return False
        emb = await asyncio.to_thread(self.embed, audio)
        if lr.name != config.OWNER and not self._fits(lr, emb):      # someone else: never my voice (or a known one)
            return False
        lr.prints.append(emb)
        lr.seconds += len(audio) / RATE
        if not lr.done:
            return False
        mean = np.mean(lr.prints, axis=0)
        mean = mean / (np.linalg.norm(mean) or 1.0)
        person = self.people.setdefault(lr.name, {"name": lr.display, "prints": []})
        person["prints"].append([round(float(x), 5) for x in mean])
        self.learning = None
        await asyncio.to_thread(self.save)
        log.info("voices: learned %s (%d voiceprint(s))", lr.display, len(person["prints"]))
        return True

    def forget(self, display: str) -> bool:
        key = config.OWNER if not display else display.lower()
        if self.people.pop(key, None) is None:
            return False
        self.save()
        return True
