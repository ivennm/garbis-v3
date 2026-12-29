"""Test doubles: a fake app (plays clips in order), fake brain, fake TTS, fake whisper."""
import asyncio
from collections import deque

from garbis_server import config, league, protocol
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
        self.for_me_answer = True                     # answer to for_me() (follow-up said without "garbis")
        self.for_me_asked: list[tuple[str, str]] = []  # (text, his last reply)
        self.images: list[bytes | None] = []          # image passed to each stream_sentences call
        self.texts: list[str] = []                    # text passed to each stream_sentences call
        self.contexts: list[str] = []                 # context passed to each stream_sentences call
        self.asides: list[str] = []                   # aside (overheard lines it may refer to) per call
        self.longs: list[bool] = []                   # long= passed to each stream_sentences call
        self.restored = 0
        self.woken = 0                                # wake() calls (an app connected)
        self.up = True                                # Ollama answers (ready.py)
        self.is_loaded = True                         # the talking model is in video memory
        self.load_fail = False
        self.loads = 0
        self.pc_answer: dict | None = None            # what pc_request() makes of a loose request
        self.pc_asked: list[str] = []
        self.vision_used = False
        self.vision_lock = asyncio.Lock()
        self.task_parse: dict | None = None            # what parse_task() returns (dynamic commands)
        self.task_instructions: list[str] = []
        self.route_answer = "ANSWER"                  # what decide() says (ANSWER / LOOK / SEARCH / HEARD)
        self.spec = {"route": True}                   # smart routing on (like locked in mode)
        self.route_fail = False
        self.routed: list[str] = []
        self.chat_message = '"Hello chat, beep boop!"'   # what compose_chat() writes
        self.composed: list[str] = []
        self.game_names: dict[str, str] = {}          # what game_name() corrects ("eldon ring" -> "Elden Ring")
        self.mod_yes: dict[str, str] = {}             # moderation YES/NO: message text -> reason it says YES with
        self.moderated: list[str] = []
        self.search_answer = False                    # True: decide() says SEARCH
        self.heard_flags: list[bool] = []             # heard= passed to each decide() call
        self.heard_queries: list[tuple[str, str]] = []
        self.heard_query_answer = "is the moon made of cheese"
        self.rewrites: list[str] = []                 # questions given to search_rewrite
        self.rewrite_answer = ""
        self.sources: list[str] = []                  # source passed to each stream_sentences call
        self.longterm_answer = ("game", "My favorite game is Fortnite")   # what longterm_fact() writes
        self.longterm_numbers: list[int] = [1]        # what longterm_match() picks
        self.longterm_asks: list[str] = []
        self.refresh_due = False                      # vision_due(): time for a planned vision reload
        self.refreshed = 0
        self.fits = True                              # vision_fits(): talking + vision model loaded together
        self.scenes: list[str] = []                   # what scene() answers, in order
        self.scene_images: list[bytes] = []
        self.game_checks: list[bytes] = []
        self.which_game = "NEITHER"
        self.league_reads: list[str] = []             # answers to League's text looks, in order (else "NONE")
        self.in_fortnite = "YES"                      # what the Fortnite check answers

    async def stream_sentences(self, text, source, image=None, context="", long=False, aside=""):
        self.asides.append(aside)
        self.sources.append(source)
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

    async def decide(self, text, source, heard=False):
        self.routed.append(text)
        self.heard_flags.append(heard)
        await asyncio.sleep(0)
        if self.route_fail:
            raise ConnectionError("ollama down")
        if self.search_answer:
            return "SEARCH"
        return self.route_answer if (self.route_answer != "HEARD" or heard) else "ANSWER"

    async def longterm_fact(self, request):
        self.longterm_asks.append(request)
        await asyncio.sleep(0)
        return self.longterm_answer

    async def longterm_match(self, request, numbered):
        self.longterm_asks.append(request)
        await asyncio.sleep(0)
        return list(self.longterm_numbers)

    async def search_rewrite(self, question):
        self.rewrites.append(question)
        await asyncio.sleep(0)
        return self.rewrite_answer

    async def heard_query(self, heard, question):
        self.heard_queries.append((heard, question))
        await asyncio.sleep(0)
        return self.heard_query_answer

    async def should_chime_in(self, text, source):
        self.chime_asked.append(text)
        await asyncio.sleep(0)
        return self.chime

    async def for_me(self, text, source, said):
        self.for_me_asked.append((text, said))
        await asyncio.sleep(0)
        return self.for_me_answer

    async def restore(self):
        self.restored += 1

    async def loaded(self):
        if not self.up:
            raise ConnectionError("ollama down")
        return self.is_loaded

    async def load(self):
        self.loads += 1
        if self.load_fail:
            raise ConnectionError("ollama down")
        self.is_loaded = True

    async def wake(self):
        self.woken += 1

    async def pc_request(self, request, sounds):
        self.pc_asked.append(request)
        return self.pc_answer

    async def parse_task(self, instruction):
        self.task_instructions.append(instruction)
        return self.task_parse


    def remember(self, text, source, said):
        self.remembered.append((text, source, said))
        return False

    def vision_due(self):
        return self.refresh_due

    async def refresh_vision(self):
        self.refreshed += 1
        self.refresh_due = False

    def vision_fits(self):
        return self.fits

    async def scene(self, image, prompt=None, limit=30):
        await asyncio.sleep(0)
        if prompt == league.WHICH_PROMPT:
            return self.which_game
        if prompt == league.TEXT_PROMPT:   # watch.py reading League's on-screen text
            return self.league_reads.pop(0) if self.league_reads else "NONE"
        if prompt == config.FORTNITE_CHECK_PROMPT:            # watch.py's "am I in a Fortnite match?"
            self.game_checks.append(image)
            return self.in_fortnite
        self.scene_images.append(image)
        return self.scenes.pop(0) if self.scenes else "PLAYING | looting a house"

    async def switch_mode(self, mode):
        await asyncio.sleep(0.01)
        self.mode = mode
        self.model = f"fake-{mode}"
        self.switched.append(mode)


class FakeVoice:
    def __init__(self):
        self.spoken: list[str] = []
        self.modes: list[str] = []          # mode passed with each sentence (picks the voice)

    async def synthesize(self, text, mode="low", fast=False):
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


class FakeVoices:
    """voices.Voices without the model: the 'audio' is the transcript, `who` maps a phrase to a voices.Who."""

    def __init__(self, owner_known=True):
        from garbis_server import config
        self.people = {config.OWNER: {"name": config.OWNER, "prints": [[1.0]]}} if owner_known else {}
        self.who: dict[str, object] = {}              # phrase -> Who (missing: me)
        self.learning = None
        self.learned: list[str] = []                  # phrases given to learn_from
        self.learn_after = 2                          # phrases needed to learn a voice
        self.forgotten: list[str] = []
        self.heard: list[str] = []                    # names note_heard() got (friends on the call)
        self.ready = True

    @property
    def knows_owner(self):
        from garbis_server import config
        return config.OWNER in self.people

    def names(self):
        return [v["name"] for v in self.people.values()]

    def display(self, who):
        from garbis_server import config
        if who.name == config.OWNER or not who.name:
            return ""
        return self.people.get(who.name, {}).get("name", who.name)

    async def identify(self, audio):
        from garbis_server import config
        from garbis_server.voices import Who
        await asyncio.sleep(0)
        return self.who.get(audio, Who(config.OWNER, 0.8, 0.8, 2.0))

    def start_learning(self, display="", source="mic"):
        from garbis_server import config
        from garbis_server.voices import Learning
        self.learning = Learning(config.OWNER if not display else display.lower(), display or config.OWNER,
                                 source=source)
        return self.learning

    def note_heard(self, who):
        if who is not None and who.name and not who.owner:
            self.heard.append(who.name)

    async def learn_from(self, audio):
        self.learned.append(audio)
        await asyncio.sleep(0)
        if len(self.learned) < self.learn_after:
            return False
        lr, self.learning = self.learning, None
        self.people[lr.name] = {"name": lr.display, "prints": [[1.0]]}
        return True

    def forget(self, display):
        from garbis_server import config
        self.forgotten.append(display)
        return self.people.pop(config.OWNER if not display else display.lower(), None) is not None


def make_garbis(brain=None, app=None, transcript=None, searcher=None, voices=None, switches=None,
                on_switches_changed=None, longterm=None) -> tuple[Garbis, FakeApp, FakeBrain, FakeVoice]:
    app = app or FakeApp()
    brain = brain or FakeBrain()
    voice = FakeVoice()
    player = RemotePlayer(app.post)
    app.player = player
    g = Garbis(RemoteUI(app.post), brain, voice, player, FakeSTT(), Commands(), app.post, transcript=transcript,
               searcher=searcher, voices=voices, switches=switches,
               on_switches_changed=lambda: on_switches_changed() if on_switches_changed else None,
               longterm=longterm)
    app.garbis = g
    return g, app, brain, voice
