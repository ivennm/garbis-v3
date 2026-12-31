"""
Talks to Ollama and streams the reply back sentence by sentence (v2's design), with v3's
modes and a cache-friendly prompt (ARCHITECTURE.md §7-8):

    [system prompt for the mode] + memory as chat messages + [new user message]

The system prompt never changes within a mode and memory is append-only, so Ollama only
has to read the new message each turn (0.3 s to first word instead of 2.4 s).
"""
import asyncio
import base64
import contextlib
import io
import json
import logging
import re
from typing import AsyncIterator, Optional

import httpx
import ollama

from . import config
from .memory import Memory
from .speech import BracketDropper, SentenceSplitter

log = logging.getLogger(__name__)


def tag(text: str, source: str) -> str:
    """Desktop (guest) messages are marked so one system prompt serves every source. "room" / "room:NAME" (2026-12-10,
    voices.py): someone else talking into my mic."""
    if source == "desktop":
        return config.GUEST_TAG + text
    if source.startswith("desktop:"):                  # a friend on the call he knows by voice (phase 8)
        return f"[guest: {source.partition(':')[2]}] {text}"
    if source.startswith("room"):
        name = source.partition(":")[2]
        return f"[in the room: {name}] {text}" if name else f"[in the room] {text}"
    return text


class Brain:
    def __init__(self, memory: Memory, mode: str = config.DEFAULT_MODE, client=None, longterm=None, side=None):
        self.memory = memory
        self.longterm = longterm          # longterm.LongTerm (permanent facts, in the system prompt), or None
        self.mode = mode if mode in config.MODES else config.DEFAULT_MODE
        self.client = client or ollama.AsyncClient(host=config.OLLAMA_HOST)
        self.side = side or self._side_client(config.SIDE_TIMEOUT_S)      # Ollama on the second card, or None (config.SIDE_OLLAMA_HOST)
        self.side_loader = side or self._side_client(config.SIDE_LOAD_S)  # the same, patient enough for a load
        self.side_ready = False           # its models are loaded (run_side); until then the main card does its jobs
        self._side_warned = False
        self.vision_used = False          # the vision model was loaded for a look; restore() undoes it
        self.vram_gb = dict(config.MODEL_VRAM_GB)    # model -> GB on the GPU, updated from `ollama ps`
        # One image at a time on the vision model (2026-12-10): a constant-watch look still running when a screen
        # question started crashed Ollama's vision runner on the 3060 ("model runner has unexpectedly stopped").
        self.vision_lock = asyncio.Lock()
        # The main card's own copy of the vision model, for my questions (config.SIDE_JOBS without "questions"). Its own
        # lock, so a question doesn't wait for a slow look on the second card. Order: vision_lock first, then this one.
        self.eyes_lock = asyncio.Lock()
        self.eyes_ready = False           # loaded and practised (keep_eyes)
        self.eyes_images = 0              # like images_seen, for that copy
        self._voice_misses = 0
        self.images_seen = 0              # images since the vision model was last (re)loaded (refresh_vision)

    @staticmethod
    def _side_client(timeout: float):
        host = config.SIDE_OLLAMA_HOST
        if not host:
            return None
        if unknown := config.SIDE_JOBS - config.SIDE_JOBS_KNOWN:
            log.warning("second card: unknown jobs in GARBIS_SIDE_JOBS: %s", ", ".join(sorted(unknown)))
        if host.rstrip("/") == config.OLLAMA_HOST.rstrip("/"):       # would unload the talking model for every look
            log.warning("second card: GARBIS_SIDE_OLLAMA_HOST is the main Ollama; ignored")
            return None
        return ollama.AsyncClient(host=host, timeout=httpx.Timeout(timeout, connect=config.SIDE_CONNECT_S))

    def side_does(self, job: str) -> bool:
        """The second card has this job and is working."""
        return self.side is not None and job in config.SIDE_JOBS and self.side_ready

    def _side_failed(self, job: str, e: Exception):
        self.side_ready = False
        log.warning("second card: %s failed (%s: %s); without it until its models load again", job, type(e).__name__, e)

    @property
    def side_chat_model(self) -> str:
        return config.SIDE_CHAT_MODEL or config.VISION_MODEL

    async def _side_chat(self, job: str, prompt: str, num_predict: int, temperature: float) -> Optional[str]:
        """A chat job on the second card; None = not its job, or it failed (the main card does it then)."""
        if not self.side_does(job):
            return None
        try:
            await self.only_loaded(self.side_chat_model, side=True)
            reply = await self.side.chat(
                model=self.side_chat_model, stream=False, think=False, keep_alive=config.OLLAMA_KEEP_ALIVE,
                messages=[{"role": "system", "content": config.SIDE_CHAT_SYSTEM}, {"role": "user", "content": prompt}],
                # the same num_ctx as the looks: another one makes Ollama reload the model they share
                options=dict(config.VISION_OPTIONS, num_predict=num_predict, temperature=temperature))
            return reply["message"]["content"]
        except Exception as e:
            self._side_failed(job, e)
            return None

    async def side_on_card(self, model: str) -> float:
        """How much of a loaded model is in the second card's memory, 0..1 (1 if Ollama doesn't say)."""
        for m in (await self.side.ps()).get("models", []) or []:
            if (m.get("name") or m.get("model")) == _full_name(model) and m.get("size"):
                return (m.get("size_vram") or 0) / m["size"]
        return 1.0

    def _side_models(self) -> list[str]:
        models = [config.VISION_MODEL] if "vision" in config.SIDE_JOBS else []
        if config.SIDE_JOBS & {"viewers", "moderation"}:
            models.append(self.side_chat_model)
        return list(dict.fromkeys(models))

    async def _side_practice(self, model: str):
        """One throwaway request. 2026-12-29: on the GTX 1650 the first image after a load took 54 s to read."""
        message = {"role": "user", "content": "Say ok."}
        if model == config.VISION_MODEL and "vision" in config.SIDE_JOBS:
            message["images"] = [base64.b64encode(_blank_jpeg()).decode()]
        await self.side_loader.chat(model=model, messages=[message], stream=False, think=False,
                                    keep_alive=config.OLLAMA_KEEP_ALIVE,
                                    options=dict(config.VISION_OPTIONS, num_predict=2))

    async def warm_side(self) -> bool:
        """Loads the second card's models; it gets its jobs only after that, so nothing waits on a load."""
        try:
            for model in self._side_models():
                await self.only_loaded(model, side=True)
                await self.side_loader.generate(model=model, prompt="", keep_alive=config.OLLAMA_KEEP_ALIVE,
                                                options={"num_ctx": config.VISION_OPTIONS["num_ctx"],
                                                         "num_gpu": config.OLLAMA_NUM_GPU})
                await self._side_practice(model)
                on_card = await self.side_on_card(model)
                if on_card < 0.99:               # 2026-12-29: a look took 28 s when Ollama had quietly used the CPU
                    log.warning("second card: only %.0f%% of %s is on the card, the rest runs on the CPU and is very "
                                "slow; check that Ollama's log", on_card * 100, model)
                log.info("second card: %s loaded (%s)", model, ", ".join(sorted(config.SIDE_JOBS)))
            self.side_ready = True
        except Exception as e:
            if self.side_ready or not self._side_warned:         # not every 30 s while it's off
                log.warning("second card: couldn't load (%s: %s); trying every %d s", type(e).__name__, e,
                            config.SIDE_RETRY_S)
            self.side_ready = False
        self._side_warned = not self.side_ready
        return self.side_ready

    async def run_side(self):
        """Keeps the second card's models loaded: at startup, after a failure, and when keep_alive ran out."""
        while True:
            if self.side_ready and not self.vision_lock.locked():      # (refresh_vision unloads it for a moment)
                try:
                    ps = await self.side.ps()
                    there = {m.get("name") or m.get("model") for m in ps.get("models", []) or []}
                    if any(_full_name(m) not in there for m in self._side_models()):
                        self.side_ready = False
                except Exception as e:
                    self._side_failed("a check", e)
            if not self.side_ready:
                await self.warm_side()
            await self.keep_eyes()
            await asyncio.sleep(config.SIDE_RETRY_S)

    def _fits_here(self) -> bool:
        talk, vision = self.vram_gb.get(_full_name(self.model)), self.vram_gb.get(_full_name(config.VISION_MODEL))
        return talk is not None and vision is not None and talk + vision <= config.VRAM_BUDGET_GB

    def questions_here(self) -> bool:
        """My screen questions go to the main card's own copy of the vision model, and it's ready."""
        return self.eyes_ready and self._fits_here()

    async def _voice_up(self) -> bool:
        """The local voice, when it's on this machine. It needs 2 GB to start, 1 GB after (2026-12-30: it ran out of
        memory starting next to both models), so the extra vision copy waits for it and makes room if it's gone."""
        url = config.LOCAL_VOICE_URL.rstrip("/")
        if "127.0.0.1" not in url and "localhost" not in url:
            return True
        try:
            async with httpx.AsyncClient(timeout=3) as c:
                return (await c.get(url + "/health")).status_code == 200
        except httpx.HTTPError:
            return False

    async def keep_eyes(self):
        """Keeps the main card's copy of the vision model loaded, when it has one. Best effort."""
        if self.side is None or config.SIDE_JOBS & {"questions"} or "vision" not in config.SIDE_JOBS:
            return
        if not self._fits_here():                        # regular mode's model fills the card
            self.eyes_ready = False
            return
        if self.eyes_lock.locked():
            return
        vision, options = config.VISION_MODEL, config.VISION_OPTIONS
        try:
            ps = await self.client.ps()
            there = {m.get("name") or m.get("model") for m in ps.get("models", []) or []}
            loaded = _full_name(vision) in there
            self._voice_misses = 0 if await self._voice_up() else self._voice_misses + 1
            if self._voice_misses:
                if self._voice_misses >= 2 and loaded:
                    self.eyes_ready = False
                    await self.client.generate(model=vision, prompt="", keep_alive=0)
                    log.warning("brain: the voice is down; unloaded %s to give it room to start", vision)
                return
            if _full_name(self.model) not in there:
                return                                   # the talking model loads first (ready.py)
            due = 0 < config.VISION_REFRESH_EVERY <= self.eyes_images
            if loaded and self.eyes_ready and not due:
                return
            async with self.eyes_lock:
                self.eyes_ready = False                  # questions go to the second card meanwhile
                if loaded and due:
                    await self.client.generate(model=vision, prompt="", keep_alive=0)
                await self.client.generate(model=vision, prompt="", keep_alive=config.OLLAMA_KEEP_ALIVE,
                                           options={"num_ctx": options["num_ctx"], "num_gpu": config.OLLAMA_NUM_GPU})
                await self.client.chat(                  # the first picture after a load is slow
                    model=vision, stream=False, think=False, keep_alive=config.OLLAMA_KEEP_ALIVE,
                    messages=[{"role": "user", "content": "Say ok.",
                               "images": [base64.b64encode(_blank_jpeg()).decode()]}],
                    options=dict(options, num_predict=2))
                self.eyes_images = 0
                self.eyes_ready = self._fits_here()      # (a mode switch meanwhile)
            log.info("brain: %s loaded on the main card too, for screen questions", vision)
        except Exception as e:
            self.eyes_ready = False
            log.warning("brain: no vision model on the main card (%s: %s); the second card answers screen questions",
                        type(e).__name__, e)

    @property
    def spec(self) -> dict:
        return config.MODES[self.mode]

    @property
    def model(self) -> str:
        return self.spec["model"]

    def _options(self, **extra) -> dict:
        s = self.spec
        return {"num_ctx": s["num_ctx"], "temperature": s["temperature"], "num_predict": s["num_predict"],
                "num_gpu": config.OLLAMA_NUM_GPU, **extra}

    def system_prompt(self, base: str) -> str:
        """The mode's system prompt + permanent memory (longterm.py). The facts change rarely, so the prompt cache
        holds; a change costs one re-prime."""
        return base + (self.longterm.prompt_block() if self.longterm is not None else "")

    def _history(self) -> list[dict]:
        return ([{"role": "system", "content": self.system_prompt(self.spec["system"])}]
                + [dict(m) for m in self.memory.messages])

    def messages(self, text: str, source: str, context: str = "", long: bool = False, aside: str = "") -> list[dict]:
        """`context` (e.g. recent chat) wraps this message only; memory keeps just `text`. If it contains
        "{question}", the question goes there (instructions after it), otherwise in front of it.
        `aside` (what he overheard that my message may refer to, config.REFERENCE_ASIDE) goes in front of this
        message only, like `context`, but the usual length reminder stays."""
        reminder = self.spec.get("reminder", "")       # locked in mode's style nudge; never stored in memory
        if not context:                                # searches / chat recaps set their own length
            reminder = (config.LONG_REMINDER if long else config.BRIEF_REMINDER) + reminder
        question = tag(text, source)
        if not context and re.search(r"\b(chat|chats|twitch)\b", text.lower()):
            reminder = config.CHAT_AWARE_REMINDER + reminder
        content = context.replace("{question}", question) if "{question}" in context else context + question
        return self._history() + [{"role": "user", "content": aside + content + reminder}]

    async def only_loaded(self, keep: str, side: bool = False):
        """Makes room for `keep` before it loads. 2026-12-09: on the 8 GB RTX 3060 PC a 5 GB talking model + the
        vision model don't fit, and Windows then quietly spills into system RAM (41 -> 1 token/s) instead of Ollama
        unloading one. OLLAMA_MAX_LOADED_MODELS=1 there kept getting lost, so Garbis does it himself.
        2026-12-10: models that fit together under config.VRAM_BUDGET_GB stay loaded (locked in + vision: looks
        skip the ~11 s load and his next reply skips the reload). Unknown sizes never count as fitting.
        Best effort: a failure here must never cost a reply. `side`: on the second card, with its own budget."""
        client = self.side if side else self.client
        budget = config.SIDE_VRAM_BUDGET_GB if side else config.VRAM_BUDGET_GB
        want = _full_name(keep)
        try:
            ps = await client.ps()
            others = []
            for m in ps.get("models", []) or []:
                name = m.get("name") or m.get("model") or ""
                size = m.get("size_vram") or 0
                if name and size:
                    self.vram_gb[name] = size / 1e9
                if name and name != want:
                    others.append(name)
            total = self.vram_gb.get(want)
            for name in others:                       # most recently used first stay, if they fit
                size = self.vram_gb.get(name)
                if total is not None and size is not None and total + size <= budget:
                    total += size
                    continue
                await client.generate(model=name, prompt="", keep_alive=0)
                log.info("brain: unloaded %s", name)
        except Exception as e:
            log.warning("brain: couldn't unload other models (%s)", e)

    def vision_fits(self) -> bool:
        """The talking model and the vision model stay loaded together (config.VRAM_BUDGET_GB): constant watch only
        looks then, so a scene look never unloads the model I'm talking to. Always, on the second card."""
        if self.side_does("vision"):
            return True
        return self._fits_here()

    async def scene(self, image: bytes, prompt: str = config.SCENE_PROMPT, limit: int = 30) -> str:
        """Constant watch (watch.py): "STATE | what's happening" for a JPEG of the screen (or the answer to another
        short `prompt`, e.g. config.FORTNITE_CHECK_PROMPT). Its own short prompt, no memory; nothing is remembered.
        "" when a screen question has the vision model (skipped, never waits)."""
        if self.vision_lock.locked():
            return ""
        side = self.side_does("vision")
        if self.side is not None and not side and not self.vision_fits():
            return ""                                        # second card down: never push out the talking model
        if not side and self.eyes_lock.locked():
            return ""
        async with self.vision_lock, (contextlib.nullcontext() if side else self.eyes_lock):
            self.images_seen += 1
            await self.only_loaded(config.VISION_MODEL, side=side)      # keeps the talking model (vision_fits)
            look = (self.side if side else self.client).chat(
                model=config.VISION_MODEL, stream=False, think=False, keep_alive=config.OLLAMA_KEEP_ALIVE,
                messages=[{"role": "user", "content": prompt,
                           "images": [base64.b64encode(image).decode()]}],
                options=dict(config.VISION_OPTIONS, num_predict=limit, temperature=0.2),
            )
            try:
                reply = await look
            except Exception as e:
                if not side:
                    raise
                self._side_failed("a look", e)
                return ""
        return reply["message"]["content"]

    def vision_due(self) -> bool:
        return 0 < config.VISION_REFRESH_EVERY <= self.images_seen

    async def refresh_vision(self):
        """Reloads the vision model (2026-12-10): during constant watch Ollama's vision runner on the 3060 died
        about every 15 minutes (~60-90 looks), "model runner has unexpectedly stopped". A planned reload between
        looks (~5 s, nothing waits on it but a screen question) instead of a crash. Holds the vision lock, so no
        look or screen question runs meanwhile. Best effort."""
        side = self.side_does("vision")
        client = self.side if side else self.client
        async with self.vision_lock, (contextlib.nullcontext() if side else self.eyes_lock):
            try:
                if side:
                    self.side_ready = False              # nothing goes there until it's loaded and warmed up again
                    await client.generate(model=config.VISION_MODEL, prompt="", keep_alive=0)
                    await self.warm_side()
                    self.images_seen = 0
                    return
                await client.generate(model=config.VISION_MODEL, prompt="", keep_alive=0)
                await client.generate(model=config.VISION_MODEL, prompt="", keep_alive=config.OLLAMA_KEEP_ALIVE,
                                           options={"num_ctx": config.VISION_OPTIONS["num_ctx"],
                                                    "num_gpu": config.OLLAMA_NUM_GPU})
                log.info("brain: vision model reloaded after %d images", self.images_seen)
            except Exception as e:
                log.warning("brain: vision reload failed (%s)", e)
            self.images_seen = 0

    async def warmup(self):
        """Loads the current model into video memory (an empty generate), alone."""
        await self.only_loaded(self.model)
        await self.client.generate(model=self.model, prompt="", keep_alive=config.OLLAMA_KEEP_ALIVE,
                                   options={"num_ctx": self.spec["num_ctx"], "num_gpu": config.OLLAMA_NUM_GPU})
        log.info("brain: %s loaded (%s mode)", self.model, self.mode)

    async def reprime(self):
        """Has Ollama read the system prompt + memory now, so the next real turn hits the cache."""
        await self.client.chat(
            model=self.model, messages=self._history(), stream=False, think=False,
            keep_alive=config.OLLAMA_KEEP_ALIVE, options=self._options(num_predict=1),
        )
        log.info("brain: prompt cache primed (%d exchanges)", self.memory.exchanges)

    async def loaded(self) -> bool:
        """Is the talking model in video memory? Raises if Ollama doesn't answer."""
        ps = await self.client.ps()
        return _full_name(self.model) in {m.get("name") or m.get("model") for m in ps.get("models", []) or []}

    async def load(self):
        """Loads the talking model and has it read the prompt, so the next reply is quick. Raises on failure."""
        await self.warmup()
        await self.reprime()

    async def wake(self):
        """An app connected: load the model now if it unloaded while nobody was around (keep_alive ran out), so the
        first reply doesn't pay for the load (2026-12-19: 7.7 s). Already loaded: nothing to do. Best effort."""
        try:
            if not await self.loaded():
                await self.load()
        except Exception as e:
            log.warning("brain: wake-up load failed (%s)", e)

    async def restore(self):
        """After a look: load the mode's model again and prime its cache, so the next answer is quick."""
        if not self.vision_used:
            return
        self.vision_used = False
        await self.warmup()
        await self.reprime()

    async def switch_mode(self, mode: str):
        if mode not in config.MODES:
            raise ValueError(f"unknown mode {mode!r}")
        self.mode = mode
        self.eyes_ready = False    # run_side brings it back if it fits next to this mode's model
        await self.warmup()        # unloads the other mode's model first (only_loaded)
        await self.reprime()

    async def should_chime_in(self, text: str, source: str) -> bool:
        """Overheard "garbis" mid-sentence: a few-token YES/NO. Same prefix as a real turn, so the cache holds."""
        messages = self._history() + [{"role": "user", "content": tag(text, source) + self.spec["decide"]}]
        reply = await self.client.chat(
            model=self.model, messages=messages, stream=False, think=False,
            keep_alive=config.OLLAMA_KEEP_ALIVE, options=self._options(num_predict=3, temperature=0.2),
        )
        return reply["message"]["content"].strip().upper().startswith("YES")

    async def for_me(self, text: str, source: str, said: str) -> bool:
        """A follow-up said without "garbis" (2026-12-10): was it said to him, or to a friend? `said` is his last
        reply (config.FOLLOWUP_CHECK). Same prefix as a real turn, so the cache holds (~0.13 s)."""
        prompt = config.FOLLOWUP_CHECK.replace("{said}", " ".join(said.split())[:300])
        messages = self._history() + [{"role": "user", "content": tag(text, source) + prompt}]
        reply = await self.client.chat(
            model=self.model, messages=messages, stream=False, think=False,
            keep_alive=config.OLLAMA_KEEP_ALIVE, options=self._options(num_predict=3, temperature=0.0),
        )
        return reply["message"]["content"].strip().upper().startswith("YES")

    async def compose_chat(self, text: str, streamer: str = "the streamer") -> str:
        """The chat message for "garbis, say hi to chat" (raw; the caller cleans and filters it)."""
        prompt = config.CHAT_POST_PROMPT.replace("{streamer}", streamer)
        messages = self._history() + [{"role": "user", "content": tag(text, "mic") + prompt}]
        reply = await self.client.chat(
            model=self.model, messages=messages, stream=False, think=False,
            keep_alive=config.OLLAMA_KEEP_ALIVE, options=self._options(num_predict=80),
        )
        return reply["message"]["content"]

    async def reply_to_viewer(self, prompt: str) -> str:
        """A chat reply to "@garbis ..." (viewers.py; raw, the caller cleans and filters it). Same prefix as a
        real turn, so the cache holds; not remembered. On the second card: its small model, without my memory."""
        text = await self._side_chat("viewers", prompt, 80, 0.5)
        if text is not None:
            return text
        messages = self._history() + [{"role": "user", "content": prompt}]
        reply = await self.client.chat(
            model=self.model, messages=messages, stream=False, think=False,
            keep_alive=config.OLLAMA_KEEP_ALIVE, options=self._options(num_predict=80),
        )
        return reply["message"]["content"]

    async def compose_title(self, text: str, game: str) -> str:
        """The stream title for "garbis, make the title something funny" (raw; the caller cleans it)."""
        prompt = config.TITLE_PROMPT.replace("{game}", game or "unknown")
        messages = self._history() + [{"role": "user", "content": tag(text, "mic") + prompt}]
        reply = await self.client.chat(
            model=self.model, messages=messages, stream=False, think=False,
            keep_alive=config.OLLAMA_KEEP_ALIVE, options=self._options(num_predict=60),
        )
        return reply["message"]["content"]

    async def game_name(self, heard: str) -> str:
        """Whisper's "eldon ring" / "gta five" -> "Elden Ring" / "Grand Theft Auto V" (searched on Twitch next)."""
        messages = self._history() + [{"role": "user", "content": config.GAME_NAME_PROMPT.replace("{query}", heard)}]
        reply = await self.client.chat(
            model=self.model, messages=messages, stream=False, think=False,
            keep_alive=config.OLLAMA_KEEP_ALIVE, options=self._options(num_predict=20, temperature=0.0),
        )
        lines = [ln.strip() for ln in reply["message"]["content"].splitlines() if ln.strip()]
        return lines[0].strip('"\'“”.').strip() if lines else heard

    async def moderate(self, prompt: str, num_predict: int = 40) -> str:
        """moderation.py's look at recent chat ("3 spam, 7 harassment" / "NONE"). Same prefix as a real turn
        (system prompt + memory), so the prompt cache holds and the next answer is still quick."""
        text = await self._side_chat("moderation", prompt, num_predict, 0.0)
        if text is not None:
            return text
        messages = self._history() + [{"role": "user", "content": prompt}]
        reply = await self.client.chat(
            model=self.model, messages=messages, stream=False, think=False,
            keep_alive=config.OLLAMA_KEEP_ALIVE, options=self._options(num_predict=num_predict, temperature=0.0),
        )
        return reply["message"]["content"]

    async def decide(self, text: str, source: str, heard: bool = False) -> str:
        """ "Let him decide" (config.DECIDE_ROUTE_PROMPT, 2026-12-10): ANSWER, SEARCH, LOOK or HEARD, for a message
        no keyword caught. HEARD only counts when something was overheard lately (`heard`), else it's ANSWER. Same prefix as a real turn, so it only reads
        the new message (~0.15 s on the RTX 3060). Anything unclear is ANSWER."""
        prompt = config.DECIDE_ROUTE_PROMPT                # HEARD always offered (it steers away from LOOK)
        messages = self._history() + [{"role": "user", "content": tag(text, source) + prompt}]
        reply = await self.client.chat(
            model=self.model, messages=messages, stream=False, think=False,
            keep_alive=config.OLLAMA_KEEP_ALIVE, options=self._options(num_predict=3, temperature=0.0),
        )
        words = re.findall(r"[A-Z]+", reply["message"]["content"].upper())
        choice = next((w for w in words if w in ("ANSWER", "SEARCH", "LOOK", "HEARD")), "ANSWER")
        return "ANSWER" if choice == "HEARD" and not heard else choice

    async def parse_task(self, instruction: str) -> Optional[dict]:
        """A dynamic command (tasks.py) as JSON: trigger, phrase/person/seconds, say/do, repeat. Its own short prompt,
        no memory. None if the reply isn't JSON."""
        from .tasks import parse_reply
        prompt = config.TASK_PARSE_PROMPT.replace("{instruction}", instruction)
        reply = await self.client.chat(
            model=self.model, messages=[{"role": "user", "content": prompt}], stream=False, think=False,
            format="json", keep_alive=config.OLLAMA_KEEP_ALIVE,
            options=self._options(num_predict=120, temperature=0.0),
        )
        return parse_reply(reply["message"]["content"])

    async def pc_request(self, request: str, sounds: list[str]) -> Optional[dict]:
        """A loosely worded "do this on my PC" (pc.py) as {"do", "what"}. Its own short prompt, no memory. pc.py checks
        the answer against the real lists before anything happens."""
        from .pc import parse_reply
        prompt = (config.PC_REQUEST_PROMPT.replace("{sounds}", ", ".join(sounds[:40]) or "none")
                  .replace("{request}", request))
        reply = await self.client.chat(
            model=self.model, messages=[{"role": "user", "content": prompt}], stream=False, think=False,
            format="json", keep_alive=config.OLLAMA_KEEP_ALIVE,
            options=self._options(num_predict=60, temperature=0.0),
        )
        return parse_reply(reply["message"]["content"])

    async def heard_query(self, heard: str, question: str) -> str:
        """ "look up if she's right": a short web search query from what was overheard (config.HEARD_QUERY_PROMPT)."""
        prompt = config.HEARD_QUERY_PROMPT.replace("{heard}", heard).replace("{question}", question)
        messages = self._history() + [{"role": "user", "content": prompt}]
        reply = await self.client.chat(
            model=self.model, messages=messages, stream=False, think=False,
            keep_alive=config.OLLAMA_KEEP_ALIVE, options=self._options(num_predict=24, temperature=0.0),
        )
        lines = [ln.strip() for ln in reply["message"]["content"].splitlines() if ln.strip()]
        return lines[0].strip('"\'“”.').strip() if lines else ""

    async def search_rewrite(self, question: str) -> str:
        """ "what's controversial about him" -> "Ethan Klein controversy", from our conversation (same prefix)."""
        prompt = config.SEARCH_REWRITE_PROMPT.replace("{question}", question)
        messages = self._history() + [{"role": "user", "content": prompt}]
        reply = await self.client.chat(
            model=self.model, messages=messages, stream=False, think=False,
            keep_alive=config.OLLAMA_KEEP_ALIVE, options=self._options(num_predict=24, temperature=0.0),
        )
        lines = [ln.strip() for ln in reply["message"]["content"].splitlines() if ln.strip()]
        return lines[0].strip('"\'“”.').strip() if lines else ""

    async def longterm_fact(self, request: str) -> tuple[str, str]:
        """ "garbis, remember that Christy plays support" -> ("person", "Christy plays support"); ("none", "") if
        there's nothing to keep. Same prefix as a real turn (so "remember that" can mean what we just said)."""
        prompt = config.LONGTERM_REMEMBER_PROMPT.replace("{request}", request)
        messages = self._history() + [{"role": "user", "content": prompt}]
        reply = await self.client.chat(
            model=self.model, messages=messages, stream=False, think=False, format="json",
            keep_alive=config.OLLAMA_KEEP_ALIVE, options=self._options(num_predict=80, temperature=0.0),
        )
        try:
            data = json.loads(reply["message"]["content"])
        except ValueError:
            return "none", ""
        if not isinstance(data, dict):
            return "none", ""
        kind = str(data.get("kind", "note")).strip().lower()
        kind = {"friend": "person", "people": "person", "family": "person"}.get(kind, kind)
        fact = " ".join(str(data.get("fact", "")).split()).strip().rstrip(".")
        return ("none", "") if kind == "none" or not fact else (kind, fact)

    async def longterm_match(self, request: str, numbered: str) -> list[int]:
        """ "garbis, forget that I play Valorant" -> the numbers (1-based) of the facts it means, [] for none."""
        prompt = config.LONGTERM_FORGET_PROMPT.replace("{facts}", numbered).replace("{request}", request)
        messages = self._history() + [{"role": "user", "content": prompt}]
        reply = await self.client.chat(
            model=self.model, messages=messages, stream=False, think=False, format="json",
            keep_alive=config.OLLAMA_KEEP_ALIVE, options=self._options(num_predict=24, temperature=0.0),
        )
        return sorted({int(n) for n in re.findall(r"\d+", reply["message"]["content"])})

    async def stream_sentences(self, text: str, source: str, image: bytes | list[bytes] | None = None,
                               context: str = "", long: bool = False, aside: str = "") -> AsyncIterator[str]:
        """With `image` (a JPEG of the screen, or several frames of it oldest first), the vision model answers
        instead; call restore() afterwards."""
        # Cancelling the task that iterates this closes the HTTP stream,
        # which makes Ollama stop generating immediately.
        if image is not None:
            if self.questions_here():
                said = False
                try:
                    async with self.eyes_lock:
                        self.eyes_images += 1
                        async for sentence in self._stream(text, source, image, context, long):
                            said = True
                            yield sentence
                    return
                except Exception as e:
                    self.eyes_ready = False
                    log.warning("brain: a screen question failed on the main card (%s: %s)", type(e).__name__, e)
                    if said:
                        return
            async with self.vision_lock:                  # waits for a scene look in flight (~1.2 s at most)
                self.images_seen += 1
                if self.side_does("vision"):
                    said = False
                    try:
                        async for sentence in self._stream(text, source, image, context, long, side=True):
                            said = True
                            yield sentence
                        return
                    except Exception as e:
                        self._side_failed("a screen question", e)
                        if said:                          # half an answer is out: don't start over
                            return
                async with self.eyes_lock:
                    async for sentence in self._stream(text, source, image, context, long):
                        yield sentence
            return
        async for sentence in self._stream(text, source, image, context, long, aside):
            yield sentence

    async def _stream(self, text: str, source: str, image: bytes | list[bytes] | None, context: str, long: bool,
                      aside: str = "", side: bool = False):
        if image is None:
            model, messages = self.model, self.messages(text, source, context, long, aside)
            options = self._options()
        else:
            self.vision_used = self.vision_used or not side     # the second card: nothing to restore
            frames = image if isinstance(image, list) else [image]
            # its own short prompt, no memory (see config.VISION_SYSTEM); the reply still goes into memory
            system = config.VISION_SYSTEMS.get(self.mode, config.VISION_SYSTEM)
            if len(frames) > 1:                # 2026-12-14: one frame missed what was going on (look.frames)
                system += config.VISION_FRAMES_NOTE
            messages = [{"role": "system", "content": self.system_prompt(system)},
                        {"role": "user", "content": tag(text, source),
                         "images": [base64.b64encode(f).decode() for f in frames]}]
            model, options = config.VISION_MODEL, dict(config.VISION_OPTIONS)
            await self.only_loaded(model, side=side)    # the talking model makes room; restore() brings it back
        stream = await (self.side if side else self.client).chat(
            model=model,
            messages=messages,
            stream=True,
            think=False,                     # never speak reasoning (PLAN.md §5)
            keep_alive=config.OLLAMA_KEEP_ALIVE,
            options=options,
        )
        splitter, brackets = SentenceSplitter(), BracketDropper()
        try:
            async for part in stream:
                for sentence in splitter.push(brackets.push(part["message"]["content"] or "")):
                    if looping(sentence):
                        log.warning("brain: %s got stuck repeating itself, cut off: %r", model, sentence[:80])
                        return
                    yield sentence
            for sentence in splitter.flush():
                if looping(sentence):
                    log.warning("brain: %s got stuck repeating itself, cut off: %r", model, sentence[:80])
                    return
                yield sentence
        finally:
            # closed early (conversation.capped hit the sentence limit): close the HTTP stream now so Ollama
            # stops generating, instead of whenever the garbage collector gets to it
            aclose = getattr(stream, "aclose", None)
            if aclose:
                await aclose()

    def forget(self):
        """ "garbis, forget everything": an empty memory (the caller saves it and re-primes the cache)."""
        self.memory.messages = []

    def remember(self, text: str, source: str, said: str) -> bool:
        """Returns True if old memory was dropped (caller re-primes when idle)."""
        return self.memory.add(tag(text, source), said)


def looping(sentence: str) -> bool:
    """ "sir, sir, sir, sir," (the vision model, 2026-12-10): one word making up most of a piece of 4+ words.
    Real sentences never do ("no, no, no, that's not it" is 3 of 6)."""
    words = re.findall(r"[a-z']+", sentence.lower())
    if len(words) < 4:
        return False
    return max(words.count(w) for w in set(words)) / len(words) > 0.6


def _blank_jpeg() -> bytes:
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (config.SCENE_WIDTH, config.SCENE_WIDTH * 9 // 16), (90, 90, 90)).save(out, "JPEG")
    return out.getvalue()


def _full_name(model: str) -> str:
    return model if ":" in model else model + ":latest"
