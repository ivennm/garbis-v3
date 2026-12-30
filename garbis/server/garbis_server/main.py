"""
FastAPI app and startup order (ARCHITECTURE.md §3.2):
  1. whisper on the GPU (before any Ollama model, so it always gets its video memory)
  2. memory + last mode from data/
  3. warm up the mode's model and prime its prompt cache
  4. accept apps on /ws
"""
import asyncio
import hmac
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, WebSocket
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from . import PROTOCOL_VERSION, __version__, config, store
from .brain import Brain
from .camera import Camera
from .announcer import Announcer
from .commands import Commands
from .conversation import Garbis
from .longterm import LongTerm
from .memory import Memory
from .moderation import FLAGS_FILE, Moderator
from .obs import MicGuard, Obs, Scenes
from .pc import Pc
from .ready import Ready
from .remote import RemotePlayer, RemoteUI
from .reminders import Reminders
from .tasks import Tasks
from .search import Searcher
from .session import SessionManager
from .stt import Transcriber
from .transcript import Transcript
from .tts import Voice, fixed_lines
from .turn_end import TurnEnd
from .twitch import ChatReader, Twitch
from .viewers import Viewers
from .voices import Voices
from .watch import Watcher

log = logging.getLogger("garbis")

STATIC = config.SERVER_DIR / "static"
WEB = STATIC / "web"                  # browser build of the app: cd app && npm run build:web
STATE_FILE = "state.json"
MEMORY_FILE = "memory.json"
LONGTERM_FILE = "longterm.json"     # permanent memory (longterm.py)
STARTUP_WARM_S = 45                # longest startup waits for Ollama before opening for apps
UPDATES_DIR = "updates"            # app installers + latest*.yml, filled by tools/pull_release.sh


class Server:
    def __init__(self):
        self.ready = False
        self.stt = Transcriber()
        self.sessions = SessionManager()
        self.memory = Memory(config.DATA_DIR / MEMORY_FILE, config.MEMORY_SIZE, config.MEMORY_MAX_CHARS,
                             config.MEMORY_KEEP_CHARS)
        self.longterm = LongTerm(config.DATA_DIR / LONGTERM_FILE)
        self.brain: Brain | None = None
        self.twitch = Twitch()
        self.chat = ChatReader(self.twitch)
        self.transcript = Transcript(config.LOG_DIR)
        self.voices = Voices()
        self.garbis: Garbis | None = None
        self.moderator: Moderator | None = None
        self.obs: Obs | None = None               # OBS on the streaming PC (OBS_HOST), or None
        self._bg: set[asyncio.Task] = set()
        self._reprime_needed = False

    async def start(self):
        if not config.GARBIS_TOKEN:
            log.warning("GARBIS_TOKEN is not set in server/.env -- any device on the network can connect")
        await asyncio.to_thread(self.stt.load)                      # 1. whisper first

        await asyncio.to_thread(self.voices.load)                   # who's talking (CPU, ~40 MB model)
        self.memory.load()                                          # 2. memory + mode
        self.longterm.load()                                        #    + permanent memory (in the system prompt)
        state = store.read_json(config.DATA_DIR / STATE_FILE, {})
        self.brain = Brain(self.memory, mode=state.get("mode", config.DEFAULT_MODE), longterm=self.longterm)

        try:                                                        # 3. LLM warm + cached
            # Bounded (2026-12-10): with the brain PC off, each Ollama connect waited ~2 min on TCP retries,
            # so the server (and the web page) stayed down ~5 min. Warm-up happens on the first turn anyway.
            await asyncio.wait_for(self._warm_brain(), STARTUP_WARM_S)
        except Exception as e:
            log.warning("Ollama isn't answering (%s); Garbis will say so until it is", e or type(e).__name__)

        self.garbis = Garbis(
            RemoteUI(self.sessions.post), self.brain, Voice(), RemotePlayer(self.sessions.post),
            self.stt, Commands(self.twitch), self.sessions.post,
            on_memory_changed=self._memory_changed, on_mode_changed=self._mode_changed, chat=self.chat,
            transcript=self.transcript, searcher=Searcher() if config.SEARCH_ENABLED else None,
            voices=self.voices, switches=state.get("switches"), on_switches_changed=self._save_state,
            longterm=self.longterm,
        )
        turn_end = TurnEnd()                                       # am I done talking, or just pausing?
        if await asyncio.to_thread(turn_end.load):
            self.garbis.turn_end = turn_end
        self.sessions.handler = self.garbis
        if self.brain.side is not None:
            self._spawn(self.brain.run_side())                     # the second card's models, kept loaded
        self.announcer = Announcer(self.garbis, has_app=lambda: self.sessions.active is not None)
        self.chat.on_event = self.announcer.push
        self._spawn(self.announcer.run())
        self._spawn(self.garbis.watchdog())
        ready = Ready(self.garbis, has_app=lambda: self.sessions.active is not None)   # model loaded, "I'm online"
        self.garbis.on_app = ready.on_app
        self._spawn(ready.run())
        self.garbis.pc = Pc(self.garbis, active=lambda: self.sessions.active)      # apps, videos, sounds on my PC
        if config.OBS_HOST:                                        # scenes by voice, muted-mic warning
            self.obs = Obs()
            self.garbis.obs = Scenes(self.obs, self.garbis)
            self.garbis.on_mic_speech = MicGuard(self.obs, self.garbis).spoke
            self._spawn(self.obs.run())
        self.watcher = Watcher(self.garbis, has_app=lambda: self.sessions.active is not None)   # constant watch
        self._spawn(self.watcher.run())
        self.garbis.in_game = lambda: self.watcher.in_league() or self.watcher.in_fortnite()
        if self.obs is not None:                                   # my face, through OBS
            self.garbis.camera = Camera(self.obs, self.garbis, self.watcher,
                                        has_app=lambda: self.sessions.active is not None)
            self._spawn(self.garbis.camera.run())
        self.garbis.game_notes = self.watcher.game_notes          # League: he knows the game when I ask
        self.garbis.hud_wanted = self.watcher.in_fortnite          # no HUD crops outside a match
        self.garbis.hud_league = self.watcher.wants_score          # League: only the score boxes
        self.garbis.on_score_crops = self.watcher.on_score_crops
        self.garbis.on_hud_read = self.watcher.on_hud              # HUD reads -> danger callouts (phase 5)
        g = self.garbis
        g.reminders = Reminders(config.REMINDERS_FILE)             # "in 5 minutes remind me to ..."
        g.reminders.load()
        g.tasks = Tasks(config.TASKS_FILE)                         # dynamic commands: "every time you hear ..."
        g.tasks.load()
        self._spawn(g.reminders.run(
            g.remind, act=g.do_timed, has_app=lambda: self.sessions.active is not None,
            free=lambda: g.turn is None and not g.mic_speaking and g.mode_status == "ready",
            quiet=lambda: g.turn is None and g.mode_status == "ready"))
        g = self.garbis                                            # callouts / openers in the local voice, ahead
        self._spawn(g.voice.prewarm([t for m in sorted(config.LOCAL_VOICE_MODES) for t in fixed_lines(m)],
                                    idle=lambda: g.turn is None and not g.mic_speaking and g.mode_status == "ready"))
        if config.HUD_READER:
            from . import hud
            self.garbis.hud_reader = hud.read                     # Fortnite health / shield / knocked (phase 3)
        self.moderator = Moderator(
            self.twitch, self.brain, self.garbis, has_app=lambda: self.sessions.active is not None,
            path=config.DATA_DIR / FLAGS_FILE, auto_ban=state.get("auto_ban", config.MOD_DEFAULT_AUTO_BAN),
            read_out=state.get("read_out", config.MOD_DEFAULT_READ_OUT),
            on_settings_changed=self._save_state, transcript=self.transcript,
        )
        self.garbis.moderator = self.moderator
        self.chat.on_any = self.moderator.on_chat
        self._spawn(self.moderator.run())
        self.viewers = Viewers(self.twitch, self.brain, self.garbis, chat=self.chat,
                               has_app=lambda: self.sessions.active is not None, transcript=self.transcript)
        self.chat.on_message = self.viewers.on_message          # "@garbis ..." from viewers
        self._spawn(self.viewers.run())
        if self.twitch.ready("bot") and self.twitch.ready("broadcaster"):
            self._spawn(self.chat.run())
        else:
            log.warning("Twitch tokens missing -- no chat (run tools/twitch_auth.py bot / broadcaster)")
        self.ready = True                                           # 4. open for apps
        self.transcript.started(__version__, self.brain.mode)
        log.info("Garbis server %s ready on %s:%d (%s mode, whisper on %s)",
                 __version__, config.HOST, config.PORT, self.brain.mode,
                 f"{self.stt.url}, backup {self.stt.device}" if self.stt.url else self.stt.device)

    async def _warm_brain(self):
        await self.brain.warmup()
        await self.brain.reprime()

    async def stop(self):
        for t in list(self._bg):
            t.cancel()

    # ---- persistence ----
    def _memory_changed(self, evicted: bool):
        snapshot = self.memory.snapshot()
        self._spawn(asyncio.to_thread(self.memory.save, snapshot))
        if evicted:
            self._reprime_needed = True
            self._spawn(self._reprime_when_idle())

    def _mode_changed(self, mode: str):
        self._save_state()

    def _save_state(self):
        state = {"mode": self.brain.mode}
        if self.moderator:
            state |= {"auto_ban": self.moderator.auto_ban, "read_out": self.moderator.read_out}
        if self.garbis:
            state["switches"] = dict(self.garbis.switches)
        self._spawn(asyncio.to_thread(store.write_json, config.DATA_DIR / STATE_FILE, state))

    async def _reprime_when_idle(self):
        """After old memory is dropped, re-read the prompt while nobody's waiting on Garbis."""
        await asyncio.sleep(0.5)
        while self.garbis.turn is not None or self.garbis.mode_status == "loading":
            await asyncio.sleep(0.5)
        if not self._reprime_needed:
            return
        self._reprime_needed = False
        try:
            await self.brain.reprime()
        except Exception as e:
            log.warning("re-prime failed: %s", e)

    def _spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)
        return task


server = Server()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await server.start()
    yield
    await server.stop()


app = FastAPI(title="Garbis", version=__version__, lifespan=lifespan)


@app.get("/health")
async def health():
    active = server.sessions.active
    return {
        "ready": server.ready,
        "version": __version__,
        "protocol": PROTOCOL_VERSION,
        "mode": server.brain.mode if server.brain else None,
        "model": server.brain.model if server.brain else None,
        "stt_device": server.stt.device,
        "stt_url": server.stt.url,
        "pc": server.garbis.pc.status.allowed if server.garbis and server.garbis.pc else False,
        "obs": server.obs.connected.is_set() if server.obs else None,
        "active_device": active.device_name if active else None,
        "memory_exchanges": server.memory.exchanges,
        "twitch_chat": server.chat.connected,
        "chat_messages_5min": len(server.chat.since(300)),
        "voices": server.voices.names() if server.voices.ready else None,
    }


@app.get("/")
async def web_app():
    """The app in a browser (2026-12-10), for the phone and laptop over Tailscale HTTPS (tailscale serve).
    The page holds no secrets: it asks for GARBIS_TOKEN once and keeps it in the browser."""
    page = WEB / "web.html"
    if not page.is_file():
        return PlainTextResponse("Web app not built: cd garbis/app && npm run build:web", status_code=503)
    return FileResponse(page, headers={"Cache-Control": "no-store"})


app.mount("/web", StaticFiles(directory=WEB, check_dir=False), name="web")


@app.get("/test")
async def test_page():
    return FileResponse(STATIC / "test.html", headers={"Cache-Control": "no-store"})


@app.get("/updates/{name}")
async def update_file(name: str, authorization: str = Header("")):
    """App updates (2026-11-20): the apps' updater fetches latest.yml / latest-mac.yml and the installers here.
    Same token as /ws; only plain file names inside data/updates/ (no folders, no hidden files)."""
    if config.GARBIS_TOKEN and not hmac.compare_digest(authorization, f"Bearer {config.GARBIS_TOKEN}"):
        raise HTTPException(401)
    folder = config.DATA_DIR / UPDATES_DIR
    path = folder / name
    if name.startswith(".") or "/" in name or "\\" in name or path.parent != folder or not path.is_file():
        raise HTTPException(404)
    no_cache = {"Cache-Control": "no-store"} if name.endswith(".yml") else {}
    return FileResponse(path, headers=no_cache)


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    if not server.ready:
        await ws.close(code=1013)        # try again later
        return
    await server.sessions.handle(ws)
