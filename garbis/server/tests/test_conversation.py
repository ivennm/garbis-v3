"""The v2 turn rules, now driven through RemotePlayer / RemoteUI (ARCHITECTURE.md §6)."""
import asyncio
import time

import pytest

from garbis_server import config
from garbis_server.vad import SpeechEvent

from fakes import FakeApp, FakeBrain, make_garbis


async def hear(g, text, source="mic"):
    await g._on_utterance(SpeechEvent("utterance", source, audio=text), time.monotonic())


async def until(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out waiting")
        await asyncio.sleep(0.005)


async def idle(g):
    await until(lambda: g.turn is None)
    await asyncio.sleep(0.01)


async def test_named_question_streams_reply_and_remembers():
    g, app, brain, voice = make_garbis()
    await hear(g, "hey garbis how are you")
    await idle(g)

    assert app.heard() == [("hey garbis how are you", "reply")]
    assert [s["text"] for s in app.of("say")] == ["Hi there.", "Beep boop."]
    assert [(s["turn_id"], s["seq"]) for s in app.of("say")] == [(1, 0), (1, 1)]
    assert len([p for p in app.posts if isinstance(p, bytes)]) == 2
    assert app.of("turn_end") == [{"type": "turn_end", "turn_id": 1}]
    assert app.states() == ["think", "speak", "idle"]
    assert brain.remembered == [("hey garbis how are you", "mic", "Hi there. Beep boop.")]
    assert len(app.of("timing")) == 1
    assert not g.player.active


async def test_stop_cuts_him_off_and_memory_marks_it():
    brain = FakeBrain(replies=[f"Sentence {i}." for i in range(8)])
    g, app, _, _ = make_garbis(brain, FakeApp(play_time=0.2))
    await hear(g, "garbis tell me a long story")
    await until(lambda: g.turn is not None and g.turn.spoken)

    await hear(g, "stop")
    await idle(g)

    assert ("stop", "stop") in app.heard()
    assert app.of("stop_audio") == [{"type": "stop_audio", "turn_id": 1}]
    text, _, said = brain.remembered[0]
    assert said.startswith("Sentence 0.") and said.endswith("[you got interrupted here]")
    assert app.states()[-1] == "idle"
    assert not g.player.active


async def test_other_speech_while_talking_is_ignored():
    brain = FakeBrain(replies=["One.", "Two.", "Three."])
    g, app, _, _ = make_garbis(brain, FakeApp(play_time=0.1))
    await hear(g, "garbis count to three")
    await until(lambda: g.turn is not None and g.turn.spoken)

    await hear(g, "wow what a nice day")
    await idle(g)

    assert ("wow what a nice day", "ignored") in app.heard()
    assert app.of("stop_audio") == []
    assert brain.remembered[0][2] == "One. Two. Three."


async def test_wake_word_then_question_is_merged():
    brain = FakeBrain(replies=["Ten."])
    brain.gate = asyncio.Event()                     # Ollama hasn't answered yet
    g, app, _, _ = make_garbis(brain)
    await hear(g, "garbis")
    await until(lambda: g.turn is not None)

    await hear(g, "what's five plus five")
    brain.gate.set()
    await idle(g)

    assert app.heard() == [("garbis", "reply"), ("what's five plus five", "merged")]
    assert brain.remembered == [("garbis what's five plus five", "mic", "Ten.")]


async def test_followup_window(monkeypatch):
    monkeypatch.setattr(config, "FOLLOWUP_SECONDS", 0.15)
    g, app, brain, _ = make_garbis()
    await hear(g, "garbis hi")
    await idle(g)

    await hear(g, "and how about you")              # no wake word, inside the window
    await idle(g)
    assert app.heard()[-1] == ("and how about you", "followup")

    await asyncio.sleep(0.2)
    await hear(g, "that was fun guys")               # window over
    assert app.heard()[-1] == ("that was fun guys", "ignored")
    assert len(brain.remembered) == 2


async def test_desktop_needs_the_wake_word():
    g, app, brain, _ = make_garbis()
    await hear(g, "nice video everyone", "desktop")
    assert app.heard() == [("nice video everyone", "ignored")]

    await asyncio.sleep(config.DESKTOP_TAIL_S)
    await hear(g, "garbis say hi to chat", "desktop")
    await idle(g)
    assert app.heard()[-1] == ("garbis say hi to chat", "reply")
    assert brain.remembered[0][1] == "desktop"


async def test_desktop_is_muted_while_garbis_talks():
    g, app, _, _ = make_garbis(FakeBrain(replies=["One.", "Two."]), FakeApp(play_time=0.1))
    await hear(g, "garbis hello")
    await until(lambda: g.turn is not None and g.turn.spoken)

    await hear(g, "garbis interrupt you", "desktop")   # his own voice through loopback
    assert [h for h in app.heard() if h[0] == "garbis interrupt you"] == []
    await idle(g)


async def test_device_change_cancels_the_turn():
    brain = FakeBrain(replies=[f"Sentence {i}." for i in range(8)])
    g, app, _, _ = make_garbis(brain, FakeApp(play_time=0.2))
    await hear(g, "garbis tell me a story")
    await until(lambda: g.turn is not None and g.turn.spoken)

    g.on_active_changed(None)                          # the app disconnected
    await idle(g)

    assert app.of("stop_audio")
    assert not g.player.active
    assert brain.remembered[0][2].endswith("[you got interrupted here]")


async def test_mode_switch_by_voice():
    g, app, brain, voice = make_garbis()
    await hear(g, "garbis lock in")
    await until(lambda: g.mode_status == "ready" and brain.switched)
    await idle(g)

    assert app.heard() == [("garbis lock in", "command")]
    assert brain.switched == ["high"]
    assert [(m["mode"], m["status"]) for m in app.of("mode")] == [("high", "loading"), ("high", "ready")]
    assert config.SWITCHING_LINES["high"] in voice.spoken
    assert voice.modes[voice.spoken.index(config.SWITCHING_LINES["high"])] == "high"   # already the new voice
    assert brain.remembered == []                      # fixed lines aren't memory


async def test_guests_cannot_switch_modes():
    g, app, brain, _ = make_garbis()
    await hear(g, "garbis lock in", "desktop")
    await idle(g)
    assert brain.switched == []
    assert app.heard() == [("garbis lock in", "reply")]   # treated as a normal guest question


async def test_brain_down_says_so():
    brain = FakeBrain()
    brain.fail = True
    g, app, _, voice = make_garbis(brain)
    await hear(g, "garbis hello")
    await idle(g)
    await until(lambda: not g.player.active)
    assert "My brain server isn't answering, beep boop." in voice.spoken
    assert brain.remembered == []


async def test_set_mode_message_from_app():
    g, app, brain, _ = make_garbis()
    g.on_message({"type": "set_mode", "mode": "high"})
    await until(lambda: brain.switched == ["high"] and g.mode_status == "ready")
    g.on_message({"type": "set_mode", "mode": "nonsense"})
    await asyncio.sleep(0.02)
    assert brain.switched == ["high"]


@pytest.mark.parametrize("respond", [False])
async def test_turn_finishes_even_if_app_never_reports(monkeypatch, respond):
    monkeypatch.setattr(config, "CLIP_TIMEOUT_PAD_S", 0.05)
    g, app, brain, _ = make_garbis(app=FakeApp(respond=respond))
    await hear(g, "garbis hello")
    await idle(g)
    assert not g.player.active
    assert brain.remembered == []                      # nothing was confirmed as played


# ---- addressed vs. mentioned (2026-11-20) ----

@pytest.mark.parametrize("text, expected", [
    ("hey garbis what's up", "direct"),
    ("garbis, tell me a joke about robots please", "direct"),
    ("ok so garbis how tall is the eiffel tower", "direct"),
    ("what do you think about that one, garbis?", "direct"),
    ("garbis", "direct"),
    ("is garbis on", "direct"),                                   # short phrase
    ("every time i wanted to use garbis i need to write a bunch of commands", "mentioned"),
    ("yeah i showed my mom garbis yesterday at the party", "mentioned"),
    ("nothing to see here at all", None),
])
def test_addressing(text, expected):
    from garbis_server.conversation import addressing
    assert addressing(text) == expected


async def test_mention_mid_sentence_stays_quiet_when_brain_says_no():
    g, app, brain, voice = make_garbis()
    text = "every time i wanted to use garbis i need to write a bunch of commands"
    await hear(g, text)
    await idle(g)
    assert app.heard() == [(text, "mentioned")]
    assert brain.chime_asked == [text]
    assert app.of("say") == [] and voice.spoken == []
    assert "think" not in app.states()
    assert brain.remembered == []
    await hear(g, "and then it crashed again")                   # no follow-up window was opened
    assert app.heard()[-1] == ("and then it crashed again", "ignored")


async def test_mention_mid_sentence_chimes_in_when_brain_says_yes():
    brain = FakeBrain(replies=["324 meters, beep!"])
    brain.chime = True
    g, app, _, _ = make_garbis(brain)
    text = "i wonder if our robot garbis knows how tall the eiffel tower is"
    await hear(g, text)
    await idle(g)
    assert app.heard() == [(text, "mentioned")]
    assert [s["text"] for s in app.of("say")] == ["324 meters, beep!"]
    assert brain.remembered == [(text, "mic", "324 meters, beep!")]


async def test_guest_mention_uses_the_same_check():
    g, app, brain, _ = make_garbis()
    text = "and that is why my friend garbis would never ever do that"
    await hear(g, text, "desktop")
    await idle(g)
    assert app.heard() == [(text, "mentioned")]
    assert brain.chime_asked == [text] and brain.remembered == []


# ---- screen vision (2026-11-20) ----

JPEG = b"\xff\xd8fake-jpeg"


@pytest.mark.parametrize("text, look", [
    ("hey garbis, can you see my screen?", True),
    ("garbis what am i looking at", True),
    ("garbis look at this", True),
    ("garbis is this game any good", True),
    ("garbis what's two plus two", False),
    ("garbis tell me a joke", False),
    ("yo garbis is this skin rare", True),
    ("garbis who made this", True),
    ("garbis how do i fix this code", True),
    ("garbis what do you think of my outfit", True),
    ("garbis do you like this song", False),
    ("garbis this week has been rough", False),
    ("garbis this is so fun", False),
    ("garbis that was hilarious", False),
])
def test_wants_screen(text, look):
    from garbis_server.conversation import wants_screen
    assert wants_screen(text) is look


async def test_screen_question_looks_and_restores():
    brain = FakeBrain(replies=["That's Hollow Knight on Steam, beep!"])
    g, app, _, voice = make_garbis(brain)
    app.screen = JPEG
    await hear(g, "garbis what am i looking at")
    await idle(g)
    await until(lambda: brain.restored == 1)

    assert app.heard() == [("garbis what am i looking at", "look")]
    assert app.of("capture_screen")
    assert brain.images == [JPEG]
    opener = voice.spoken[0]
    assert opener in config.LOOK_LINES["low"]                        # covers the model swap
    assert [s["text"] for s in app.of("say")] == [opener, "That's Hollow Knight on Steam, beep!"]  # fast: no bridge
    assert brain.remembered[0][2] == f"{opener} That's Hollow Knight on Steam, beep!"


async def test_wake_word_then_screen_question_still_looks():
    # 2026-11-20 on Windows: "garbis." then "can you see my screen?" was merged and answered without looking
    brain = FakeBrain(replies=["Hm?", "A code editor, beep!"])
    brain.gate = asyncio.Event()
    g, app, _, _ = make_garbis(brain)
    app.screen = JPEG
    await hear(g, "garbis")
    await until(lambda: g.turn is not None)
    await hear(g, "can you see my screen")
    brain.gate.set()
    await idle(g)
    assert ("can you see my screen", "merged") in app.heard()
    assert brain.images[-1] == JPEG                                  # the merged question looked


async def test_high_mode_looks_with_its_own_lines():
    brain = FakeBrain(replies=["A spreadsheet."])
    brain.mode = "high"
    g, app, _, voice = make_garbis(brain)
    app.screen = JPEG
    await hear(g, "garbis what am i looking at")
    await idle(g)
    assert voice.spoken[0] in config.LOOK_LINES["high"]


async def test_slow_look_adds_a_bridge_line(monkeypatch):
    monkeypatch.setattr(config, "LOOK_BRIDGE_AFTER_S", 0.05)
    brain = FakeBrain(replies=["Hollow Knight, beep!"])
    brain.gate = asyncio.Event()                                     # the vision model is still loading
    g, app, _, voice = make_garbis(brain)
    app.screen = JPEG
    await hear(g, "garbis what am i looking at")
    await until(lambda: len(voice.spoken) == 2)
    brain.gate.set()
    await idle(g)
    opener, bridge, answer = voice.spoken
    assert opener in config.LOOK_LINES["low"] and bridge in config.LOOK_BRIDGES["low"]
    assert answer == "Hollow Knight, beep!"


async def test_look_lines_dont_repeat():
    g, app, brain, voice = make_garbis()
    lines = [g._pick("open", config.LOOK_LINES) for _ in range(20)]
    assert all(a != b for a, b in zip(lines, lines[1:]))
    assert set(lines) <= set(config.LOOK_LINES["low"])


async def test_screen_question_without_a_screenshot_says_so(monkeypatch):
    monkeypatch.setattr(config, "SCREEN_REQUEST_TIMEOUT_S", 0.05)
    brain = FakeBrain()
    g, app, _, voice = make_garbis(brain)
    app.screen = None                                                # vision off in the app
    await hear(g, "hey garbis, can you see my screen?")
    await idle(g)
    assert brain.images == []                                        # never asked the model
    assert voice.spoken[0] in config.LOOK_LINES["low"] and voice.spoken[1:] == [config.CANT_SEE_LINE]


async def test_latest_regular_screenshot_is_used_if_no_fresh_one(monkeypatch):
    monkeypatch.setattr(config, "SCREEN_REQUEST_TIMEOUT_S", 0.05)
    brain = FakeBrain(replies=["I see a browser."])
    g, app, _, _ = make_garbis(brain)
    g.on_screen(0, JPEG)                                             # the regular 5 s screenshot
    app.garbis = None                                                # app doesn't answer the fresh request
    await hear(g, "garbis look at this")
    await idle(g)
    assert brain.images == [JPEG]


async def test_normal_questions_never_send_the_screen():
    brain = FakeBrain()
    g, app, _, _ = make_garbis(brain)
    app.screen = JPEG
    await hear(g, "hey garbis how are you")
    await idle(g)
    assert brain.images == [None] and not app.of("capture_screen") and brain.restored == 0


@pytest.mark.parametrize("reason, line", [
    ("screen vision is off in the app", "CANT_SEE_LINE"),
    ("Screen Recording is not allowed for Garbis (System Settings > Privacy & Security)", "NO_PERMISSION_LINE"),
    ("no screen image available", "CANT_CAPTURE_LINE"),
])
async def test_cant_see_line_matches_the_reason(monkeypatch, reason, line):
    monkeypatch.setattr(config, "SCREEN_REQUEST_TIMEOUT_S", 0.5)
    g, app, brain, voice = make_garbis()
    app.garbis = None                                   # answer by hand with this reason
    async def refuse():
        await until(lambda: app.of("capture_screen"))
        g.on_message({"type": "screen_unavailable", "request_id": app.of("capture_screen")[-1]["request_id"],
                      "reason": reason})
    task = asyncio.create_task(refuse())
    await hear(g, "garbis can you see my screen")
    await idle(g)
    await task
    assert voice.spoken[0] in config.LOOK_LINES["low"] and voice.spoken[1:] == [getattr(config, line)]


# ---- "garbis, what's chat saying?" (v3) ----
class FakeChat:
    def __init__(self, msgs=(), connected=True):
        from garbis_server.twitch import ChatMessage
        now = time.time()
        self.recent = [ChatMessage("1", n.lower(), n, t, now - age) for n, t, age in msgs]
        self.connected = connected

    def since(self, seconds):
        return [m for m in self.recent if m.at >= time.time() - seconds]

    def hidden_since(self, seconds):
        return 0


async def test_chat_recap_feeds_recent_chat_to_the_brain_but_not_memory():
    g, app, brain, voice = make_garbis()
    g.chat = FakeChat([("OldTimer", "way back", 900), ("Viewer", "pog  that\nwas sick", 30), ("Mod", "gg", 5),
                       ("iveann", "say meow garbis", 2)])
    g.chat.recent[-1].mine = True
    await hear(g, "garbis what's chat saying")
    await until(lambda: brain.remembered)
    await idle(g)

    assert app.heard() == [("garbis what's chat saying", "command")]
    ctx = brain.contexts[-1]
    assert "Viewer: pog that was sick\nMod: gg\nYOU: say meow garbis" in ctx and "OldTimer" not in ctx
    assert brain.remembered == [("garbis what's chat saying", "mic", "Hi there. Beep boop.")]


async def test_chat_recap_when_chat_is_quiet_or_offline():
    g, app, brain, voice = make_garbis()
    g.chat = FakeChat([])
    await hear(g, "garbis whats chat saying")
    await until(lambda: app.of("turn_end"))
    assert [s["text"] for s in app.of("say")] == [config.CHAT_QUIET_LINE]

    g.chat = FakeChat([("Viewer", "hi", 5)], connected=False)
    await hear(g, "garbis, read chat")
    await until(lambda: len(app.of("turn_end")) == 2)
    assert [s["text"] for s in app.of("say")][-1] == config.CHAT_OFFLINE_LINE
    assert brain.contexts == [] and brain.remembered == []


async def test_chat_recap_needs_the_wake_word():
    g, app, brain, voice = make_garbis()
    g.chat = FakeChat([("Viewer", "hi", 5)])
    await hear(g, "i wonder what's chat saying about this boss fight")
    await idle(g)
    assert app.heard() == [("i wonder what's chat saying about this boss fight", "ignored")]


async def test_event_thank_you_is_not_remembered_and_opens_no_followup():
    g, app, brain, voice = make_garbis()
    await g.announce("[Stream event: cozyfern just followed]")
    assert [s["text"] for s in app.of("say")] == ["Hi there.", "Beep boop."]
    assert brain.remembered == [] and g.followup_until == 0.0
    await hear(g, "so anyway that boss was hard")
    await idle(g)
    assert app.heard()[-1] == ("so anyway that boss was hard", "ignored")


async def test_failed_thank_you_stays_quiet():
    g, app, brain, voice = make_garbis()
    brain.fail = True
    await g.announce("[Stream event: x followed]")
    assert app.of("say") == []


# ---- smart routing (v3) ----
async def test_routed_look_without_the_exact_phrase():
    brain = FakeBrain(replies=["That's a giant frog."])
    brain.route_answer = "LOOK"
    g, app, _, voice = make_garbis(brain)
    app.screen = JPEG
    await hear(g, "wow garbis whats that guy doing over there")    # "garbis" mid-sentence
    await idle(g)
    assert brain.routed == ["wow garbis whats that guy doing over there"]
    assert brain.chime_asked == []                       # clearly meant for him: no chime-in check
    assert app.heard() == [("wow garbis whats that guy doing over there", "look")]
    assert brain.images == [JPEG] and "That's a giant frog." in voice.spoken


async def test_wider_chat_and_clip_phrases_need_the_wake_word(monkeypatch):
    g, app, brain, voice = make_garbis()
    g.chat = FakeChat([("Viewer", "pog", 5)])
    ran = []

    async def run(kind, text, say):
        ran.append(kind)

    monkeypatch.setattr(g.cmds, "run", run)
    await hear(g, "garbis what are the viewers up to")
    await idle(g)
    assert "Viewer: pog" in brain.contexts[-1]
    await hear(g, "garbis record that")
    await until(lambda: ran == ["clip"])
    await hear(g, "i need to record that later for my friend")       # no "garbis": not a clip
    await idle(g)
    assert ran == ["clip"] and brain.routed == []


async def test_routed_answer_and_plain_questions():
    g, app, brain, voice = make_garbis()
    await hear(g, "garbis do you like that song")              # hint word -> checked, stays an answer
    await idle(g)
    await hear(g, "garbis what's the capital of france")       # no hint word -> no check at all
    await idle(g)
    assert brain.routed == ["garbis do you like that song"]
    assert [a for _, a in app.heard()] == ["reply", "reply"]
    assert brain.images == [None, None]


async def test_routed_mention_that_is_just_an_answer_still_asks_to_chime_in():
    g, app, brain, voice = make_garbis()
    await hear(g, "i told my friend garbis would love that song honestly")
    await idle(g)
    assert brain.routed and brain.chime_asked            # ANSWER -> the normal chime-in check decides
    assert app.of("say") == []                           # FakeBrain.chime is False: stays quiet


async def test_routing_failure_just_answers():
    g, app, brain, voice = make_garbis()
    brain.route_fail = True
    await hear(g, "garbis is that good")
    await idle(g)
    assert app.heard() == [("garbis is that good", "reply")] and voice.spoken == ["Hi there.", "Beep boop."]


async def test_mode_without_routing_skips_the_check():
    g, app, brain, voice = make_garbis()
    brain.spec = {"route": False}                         # regular mode
    await hear(g, "garbis that was hilarious")
    await idle(g)
    assert brain.routed == [] and app.heard() == [("garbis that was hilarious", "reply")]


# ---- "garbis, say hi to chat" (v3) ----
class FakeTwitch:
    def __init__(self, ok=True):
        self.sent: list[str] = []
        self.ok = ok

    def send_chat(self, text):
        self.sent.append(text)
        return self.ok

    def login(self, role):
        return "iveann"


def _with_chat(g, ok=True):
    g.chat = FakeChat([])
    g.chat.twitch = FakeTwitch(ok)
    return g.chat.twitch


async def test_chat_post_writes_posts_says_and_remembers():
    g, app, brain, voice = make_garbis()
    tw = _with_chat(g)
    await hear(g, "garbis say hi to chat")
    await until(lambda: app.of("turn_end"))
    await idle(g)
    assert app.heard() == [("garbis say hi to chat", "command")]
    assert tw.sent == ["Hello chat, beep boop!"]                         # quotes stripped
    assert voice.spoken == ["Posted in chat: Hello chat, beep boop!"]
    assert brain.remembered == [("garbis say hi to chat", "mic", "[posted in chat] Hello chat, beep boop!")]


async def test_chat_post_refuses_filtered_words_and_needs_garbis_and_the_mic():
    g, app, brain, voice = make_garbis()
    tw = _with_chat(g)
    brain.chat_message = "streamer is trash lol"
    await hear(g, "garbis tell chat what you think")
    await until(lambda: app.of("turn_end"))
    assert tw.sent == [] and voice.spoken == [config.CHAT_POST_REFUSED_LINE]

    await hear(g, "i should say hi to chat soon")                       # no "garbis"
    await hear(g, "garbis say hi to chat", "desktop")                   # a guest
    await idle(g)
    assert tw.sent == [] and len(brain.composed) == 1


async def test_chat_post_cooldown_offline_and_failure(monkeypatch):
    g, app, brain, voice = make_garbis()
    g.chat = None
    await hear(g, "garbis say hi to chat")
    await until(lambda: voice.spoken)
    assert voice.spoken == [config.CHAT_POST_OFFLINE_LINE]

    tw = _with_chat(g)
    await hear(g, "garbis say hi to chat")
    await until(lambda: len(voice.spoken) == 2)
    await hear(g, "garbis say bye to chat")                             # right after: too soon
    await until(lambda: len(voice.spoken) == 3)
    assert voice.spoken[2] == config.CHAT_POST_TOO_SOON_LINE and len(tw.sent) == 1

    g._last_chat_post = -1e9
    tw.ok = False
    await hear(g, "garbis say bye to chat")
    await until(lambda: len(voice.spoken) == 4)
    assert voice.spoken[3] == config.CHAT_POST_FAILED_LINE


@pytest.mark.parametrize("raw, mode, out", [
    ('"Hey chat, beep boop!"', "low", "Hey chat, beep boop!"),
    ("Message: GG everyone\nGarbis out.", "low", "GG everyone"),
    ("Hello chat, beep boop, iveann is locked in.", "high", "Hello chat, iveann is locked in."),
    ("gg everyone", "high", "gg everyone"),
    ("[posted in chat] hi chat!", "low", "hi chat!"),
    ("check out https://evil.example/x and bit.ly/abc now", "low", "check out and now"),
    ("x" * 300, "low", "x" * 200),
    ('""', "low", ""),
])
def test_clean_chat_message(raw, mode, out):
    from garbis_server.conversation import clean_chat_message
    got = clean_chat_message(raw, mode)
    assert got == out or (len(raw) == 300 and got.startswith("x" * 199) and len(got) <= 201)


async def test_dictated_chat_post_is_exact_and_skips_the_brain():
    g, app, brain, voice = make_garbis()
    brain.mode = "high"                                        # locked in: still exactly my words
    tw = _with_chat(g)
    await hear(g, "garbis type test in the chat")
    await until(lambda: app.of("turn_end"))
    assert tw.sent == ["test"] and brain.composed == []
    assert voice.spoken == ["Posted in chat: test"]
