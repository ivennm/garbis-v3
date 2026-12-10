"""Test doubles: a fake app (plays clips in order), fake brain, fake TTS, fake whisper."""
import asyncio
from collections import deque

from garbis_server import protocol
from garbis_server.commands import Commands
from garbis_server.conversation import Garbis
from garbis_server.remote import RemotePlayer, RemoteUI

FAKE_MP3 = b"\x00" * 600            # ~0.1 s at 48 kbit/s


class FakeApp:
    """Collects everything the server posts and plays clips one at a time, like player.ts."""

    def __init__(self, play_time: float = 0.02, respond: bool = True):
        self.posts: list = []
        self.player: RemotePlayer | None = None
        self.play_time = play_time
        self.respond = respond
        self.queue: deque = deque()
        self.garbis = None
        self.screen: bytes | None = None              # what the app answers capture_screen with
        self.dropped: set[int] = set()
        self.worker: asyncio.Task | None = None

    def post(self, item):
        self.posts.append(item)
        if isinstance(item, bytes):
            turn, seq, _ = protocol.unpack_clip(item)
            self.queue.append((turn, seq))
            if self.respond and (self.worker is None or self.worker.done()):
                self.worker = asyncio.get_running_loop().create_task(self._work())
        elif item.get("type") == "stop_audio":
            self.dropped.add(item["turn_id"])
        elif item.get("type") == "capture_screen" and self.garbis is not None:
            rid = item["request_id"]
            if self.screen is None:
                asyncio.get_running_loop().call_soon(
                    self.garbis.on_message, {"type": "screen_unavailable", "request_id": rid, "reason": "off"})
            else:
                asyncio.get_running_loop().call_soon(self.garbis.on_screen, rid, self.screen)

    async def _work(self):
        while self.queue:
            turn, seq = self.queue.popleft()
            if turn in self.dropped:
                continue
            self.player.on_clip_started(turn, seq)
            waited = 0.0
            while waited < self.play_time and turn not in self.dropped:
                await asyncio.sleep(0.005)
                waited += 0.005
            self.player.on_clip_ended(turn, seq, turn in self.dropped)

    def of(self, kind: str) -> list[dict]:
        return [p for p in self.posts if isinstance(p, dict) and p.get("type") == kind]

    def heard(self) -> list[tuple[str, str]]:
        return [(h["text"], h["action"]) for h in self.of("heard")]

    def states(self) -> list[str]:
        return [s["state"] for s in self.of("state")]


class FakeBrain:
    def __init__(self, replies=("Hi there.", "Beep boop.")):
        self.replies = list(replies)
        self.mode = "low"
        self.model = "fake-low"
        self.remembered: list[tuple[str, str, str]] = []
        self.gate: asyncio.Event | None = None       # set -> stream blocks until released
        self.fail = False
        self.switched: list[str] = []
        self.sentence_delay = 0.0
        self.chime = False                            # answer to should_chime_in()
        self.chime_asked: list[str] = []
        self.images: list[bytes | None] = []          # image passed to each stream_sentences call
        self.texts: list[str] = []                    # text passed to each stream_sentences call
        self.contexts: list[str] = []                 # context passed to each stream_sentences call
        self.longs: list[bool] = []                   # long= passed to each stream_sentences call
        self.restored = 0
        self.route_answer = "ANSWER"                  # what route() says
        self.spec = {"route": True}                   # smart routing on (like locked in mode)
        self.route_fail = False
        self.routed: list[str] = []
        self.chat_message = '"Hello chat, beep boop!"'   # what compose_chat() writes
        self.composed: list[str] = []
        self.game_names: dict[str, str] = {}          # what game_name() corrects ("eldon ring" -> "Elden Ring")
        self.mod_yes: dict[str, str] = {}             # moderation YES/NO: message text -> reason it says YES with
        self.moderated: list[str] = []
        self.search_answer = False                    # what should_search() says
        self.search_asked: list[str] = []

    async def stream_sentences(self, text, source, image=None, context="", long=False):
        self.longs.append(long)
        self.images.append(image)
        self.texts.append(text)
        self.contexts.append(context)
        if self.fail:
            raise ConnectionError("ollama down")
        for s in self.replies:
            if self.gate is not None:
                await self.gate.wait()
            await asyncio.sleep(self.sentence_delay)
            yield s

    async def compose_chat(self, text, streamer="the streamer"):
        self.composed.append(text)
        if self.fail:
            raise ConnectionError("ollama down")
        return self.chat_message

    async def moderate(self, prompt, num_predict=40):
        self.moderated.append(prompt)
        await asyncio.sleep(0)
        return next((f"YES — {why}" for bad, why in self.mod_yes.items() if bad in prompt), "NO")

    async def game_name(self, heard):
        return self.game_names.get(heard, heard)

    async def route(self, text, source):
        self.routed.append(text)
        await asyncio.sleep(0)
        if self.route_fail:
            raise ConnectionError("ollama down")
        return self.route_answer

    async def should_search(self, text, source):
        self.search_asked.append(text)
        await asyncio.sleep(0)
        return self.search_answer

    async def should_chime_in(self, text, source):
        self.chime_asked.append(text)
        await asyncio.sleep(0)
        return self.chime

    async def restore(self):
        self.restored += 1

    def remember(self, text, source, said):
        self.remembered.append((text, source, said))
        return False

    async def switch_mode(self, mode):
        await asyncio.sleep(0.01)
        self.mode = mode
        self.model = f"fake-{mode}"
        self.switched.append(mode)


class FakeVoice:
    def __init__(self):
        self.spoken: list[str] = []
        self.modes: list[str] = []          # mode passed with each sentence (picks the voice)

    async def synthesize(self, text, mode="low"):
        self.spoken.append(text)
        self.modes.append(mode)
        return FAKE_MP3


class FakeSTT:
    """The 'audio' of a SpeechEvent in these tests is already the transcript."""
    busy = 0

    async def transcribe(self, audio):
        await asyncio.sleep(0)
        return audio


class FakeSearcher:
    """search.Searcher without SearXNG: returns `results`, or raises if `fail`."""

    def __init__(self, results=None):
        from garbis_server.search import Result
        self.results = results if results is not None else [Result("Super Bowl LX", "Seattle beat New England 29-13.")]
        self.fail = False
        self.queries: list[str] = []

    async def search(self, query):
        from garbis_server.search import SearchError
        self.queries.append(query)
        await asyncio.sleep(0)
        if self.fail:
            raise SearchError("ConnectError: down")
        return self.results


def make_garbis(brain=None, app=None, transcript=None, searcher=None) -> tuple[Garbis, FakeApp, FakeBrain, FakeVoice]:
    app = app or FakeApp()
    brain = brain or FakeBrain()
    voice = FakeVoice()
    player = RemotePlayer(app.post)
    app.player = player
    g = Garbis(RemoteUI(app.post), brain, voice, player, FakeSTT(), Commands(), app.post, transcript=transcript,
               searcher=searcher)
    app.garbis = g
    return g, app, brain, voice
