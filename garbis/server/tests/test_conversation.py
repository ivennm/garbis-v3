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
    first = app.of("say")[0]["turn_id"]
    assert [(s["turn_id"], s["seq"]) for s in app.of("say")] == [(first, 0), (first, 1)]
    assert len([p for p in app.posts if isinstance(p, bytes)]) == 2
    assert app.of("turn_end") == [{"type": "turn_end", "turn_id": first}]
    assert app.states() == ["think", "speak", "idle"]
    assert brain.remembered == [("hey garbis how are you", "mic", "Hi there. Beep boop.")]
    assert len(app.of("timing")) == 1
    assert not g.player.active


async def test_stop_cuts_him_off_and_memory_marks_it():
    brain = FakeBrain(replies=[f"Sentence {i}." for i in range(8)])
    g, app, _, _ = make_garbis(brain, FakeApp(play_time=0.2))
    await hear(g, "hey garbis tell me a long story")
    await until(lambda: g.turn is not None and g.turn.spoken)

    await hear(g, "stop")
    await idle(g)

    assert ("stop", "stop") in app.heard()
    assert app.of("stop_audio") == [{"type": "stop_audio", "turn_id": app.of("say")[0]["turn_id"]}]
    text, _, said = brain.remembered[0]
    assert said.startswith("Sentence 0.") and said.endswith("[you got interrupted here]")
    assert app.states()[-1] == "idle"
    assert not g.player.active


async def test_other_speech_while_talking_is_ignored():
    brain = FakeBrain(replies=["One.", "Two.", "Three."])
    g, app, _, _ = make_garbis(brain, FakeApp(play_time=0.1))
    await hear(g, "hey garbis count to three")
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
    await hear(g, "hey garbis hi")
    await idle(g)

    await hear(g, "and how about you")              # no wake word, inside the window
    await idle(g)
    assert app.heard()[-1] == ("and how about you", "followup")

    await asyncio.sleep(0.2)
    await hear(g, "that was fun guys")               # window over
    assert app.heard()[-1] == ("that was fun guys", "ignored")
    assert len(brain.remembered) == 2


async def test_followups_without_his_name_run_out():
    # 2026-12-09 logs: "he's really fast." / "oh no." / "i just joined the server..." each got a reply, and every
    # reply opened the window again
    g, app, brain, _ = make_garbis(FakeBrain(replies=["Okay."]))
    await hear(g, "hey garbis hi")
    await idle(g)
    for text in ("he's really fast", "i joined with two accounts", "and the third", "and a fourth"):  # MAX_CHAIN 4
        await hear(g, text)
        await idle(g)
        assert app.heard()[-1] == (text, "followup")
    await hear(g, "oh he's talking about someone")
    assert app.heard()[-1] == ("oh he's talking about someone", "ignored")
    await hear(g, "hey garbis what do you think")                         # his name starts it again
    await idle(g)
    assert app.heard()[-1] == ("hey garbis what do you think", "reply")
    await hear(g, "and why is that")
    await idle(g)
    assert app.heard()[-1] == ("and why is that", "followup")


async def test_followup_not_said_to_him_gets_no_reply():
    # 2026-12-10 logs: "this is the rando." -> "Rando? I didn't catch that."
    g, app, brain, _ = make_garbis(FakeBrain(replies=["Got it, sir."]))
    await hear(g, "hey garbis hi")
    await idle(g)
    brain.for_me_answer = False
    await hear(g, "this is the rando")
    await idle(g)
    assert brain.for_me_asked == [("this is the rando", "Got it, sir.")]
    assert len(brain.remembered) == 1                       # no reply, nothing remembered
    assert [s["text"] for s in app.of("say")] == ["Got it, sir."]
    assert "this is the rando" in g.overheard.transcript()  # "garbis, did you hear that?" still works


async def test_followup_said_to_him_is_answered_after_the_check():
    g, app, brain, _ = make_garbis(FakeBrain(replies=["Ten."]))
    await hear(g, "hey garbis what's five plus five")
    await idle(g)
    await hear(g, "and times two")
    await idle(g)
    assert brain.for_me_asked == [("and times two", "Ten.")]
    assert len(brain.remembered) == 2


async def test_followup_check_failure_still_answers():
    g, app, brain, _ = make_garbis(FakeBrain(replies=["Ten."]))
    await hear(g, "hey garbis hi")
    await idle(g)

    async def broken(*a):
        raise RuntimeError("ollama down")
    brain.for_me = broken
    await hear(g, "and times two")
    await idle(g)
    assert len(brain.remembered) == 2


async def test_followup_to_a_friend_by_name_is_ignored_without_asking():
    g, app, brain, _ = make_garbis()
    await hear(g, "hey garbis hi")
    await idle(g)
    await hear(g, "kristi, what are you doing?")
    await idle(g)
    assert app.heard()[-1] == ("kristi, what are you doing?", "ignored")
    assert brain.for_me_asked == []


async def test_praise_in_followup_gets_no_reply():
    # 2026-12-10 logs: "good job." -> "Got it." / "dig it." -> "Let's move on."
    g, app, brain, _ = make_garbis(FakeBrain(replies=["Done."]))
    await hear(g, "hey garbis hi")
    await idle(g)
    for text in ("good job.", "dig it."):
        await hear(g, text)
        await idle(g)
        assert app.heard()[-1] == (text, "ignored")
    assert len(brain.remembered) == 1


async def test_stop_while_talking_ends_the_conversation():
    # logs: "garbis stop" then "okay, watch how fast he replies now." -> he answered it
    brain = FakeBrain(replies=[f"Sentence {i}." for i in range(8)])
    brain.sentence_delay = 0.05
    g, app, _, _ = make_garbis(brain)
    await hear(g, "hey garbis tell me about gpus")
    await until(lambda: app.of("say"))
    await hear(g, "garbis stop")
    await idle(g)
    assert ("garbis stop", "stop") in app.heard()
    await hear(g, "okay watch how fast he replies now")
    assert app.heard()[-1] == ("okay watch how fast he replies now", "ignored")


async def test_stop_after_he_finished_is_quiet():
    # logs: "garbis stop." when he was already done -> "Stopped." / "I'm stopped."
    g, app, brain, voice = make_garbis(FakeBrain(replies=["Paul Libra, welcome."]))
    await hear(g, "hey garbis hi")
    await idle(g)
    spoken = len(voice.spoken)
    await hear(g, "garbis stop")
    await idle(g)
    assert app.heard()[-1] == ("garbis stop", "stop")
    assert len(voice.spoken) == spoken
    await hear(g, "oh he's talking about someone")
    assert app.heard()[-1] == ("oh he's talking about someone", "ignored")


async def test_filler_question_is_dropped():
    g, app, _, _ = make_garbis(FakeBrain(replies=["Fast like a flash.", "What's next?"]))
    await hear(g, "hey garbis he's really fast")
    await idle(g)
    assert [s["text"] for s in app.of("say")] == ["Fast like a flash."]


@pytest.mark.parametrize("text, filler", [
    ("What's next?", True), ("What now?", True), ("What’s the next move?", True), ("What's on your mind?", True),
    ("What's next, sir?", True), ("Anything else?", True),
    ("What's the code?", False), ("Oh no—what just happened?", False), ("What do you think?", False),
    ("Want me to look it up?", False),
])
def test_is_filler_question(text, filler):
    from garbis_server.speech import is_filler_question
    assert is_filler_question(text) is filler


async def test_desktop_needs_the_wake_word():
    g, app, brain, _ = make_garbis()
    await hear(g, "nice video everyone", "desktop")
    assert app.heard() == [("nice video everyone", "ignored")]

    await asyncio.sleep(config.DESKTOP_TAIL_S)
    await hear(g, "hey garbis say hi to chat", "desktop")
    await idle(g)
    assert app.heard()[-1] == ("hey garbis say hi to chat", "reply")
    assert brain.remembered[0][1] == "desktop"


async def test_desktop_is_muted_while_garbis_talks():
    g, app, _, _ = make_garbis(FakeBrain(replies=["One.", "Two."]), FakeApp(play_time=0.1))
    await hear(g, "hey garbis hello")
    await until(lambda: g.turn is not None and g.turn.spoken)

    await hear(g, "hey garbis interrupt you", "desktop")   # his own voice through loopback
    assert [h for h in app.heard() if h[0] == "hey garbis interrupt you"] == []
    await idle(g)


async def test_device_change_cancels_the_turn():
    brain = FakeBrain(replies=[f"Sentence {i}." for i in range(8)])
    g, app, _, _ = make_garbis(brain, FakeApp(play_time=0.2))
    await hear(g, "hey garbis tell me a story")
    await until(lambda: g.turn is not None and g.turn.spoken)

    g.on_active_changed(None)                          # the app disconnected
    await idle(g)

    assert app.of("stop_audio")
    assert not g.player.active
    assert brain.remembered[0][2].endswith("[you got interrupted here]")


async def test_an_app_connecting_wakes_the_brain():
    g, app, brain, _ = make_garbis()
    g.on_active_changed(object())                      # an app became active
    await until(lambda: brain.woken == 1)
    g.on_active_changed(None)                          # leaving doesn't
    await idle(g)
    assert brain.woken == 1


async def test_mode_switch_by_voice():
    g, app, brain, voice = make_garbis()
    await hear(g, "hey garbis lock in")
    await until(lambda: g.mode_status == "ready" and brain.switched)
    await idle(g)

    assert app.heard() == [("hey garbis lock in", "command")]
    assert brain.switched == ["high"]
    assert [(m["mode"], m["status"]) for m in app.of("mode")] == [("high", "loading"), ("high", "ready")]
    assert config.SWITCHING_LINES["high"] in voice.spoken
    assert voice.modes[voice.spoken.index(config.SWITCHING_LINES["high"])] == "high"   # already the new voice
    assert brain.remembered == []                      # fixed lines aren't memory


async def test_guests_cannot_switch_modes():
    g, app, brain, _ = make_garbis()
    await hear(g, "hey garbis lock in", "desktop")
    await idle(g)
    assert brain.switched == []
    assert app.heard() == [("hey garbis lock in", "reply")]   # treated as a normal guest question


async def test_brain_down_says_so():
    brain = FakeBrain()
    brain.fail = True
    g, app, _, voice = make_garbis(brain)
    await hear(g, "hey garbis hello")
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
    await hear(g, "hey garbis hello")
    await idle(g)
    assert not g.player.active
    assert brain.remembered == []                      # nothing was confirmed as played


# ---- addressed vs. mentioned (2026-11-20) ----

@pytest.mark.parametrize("text, expected", [
    ("hey garbis what's up", "direct"),
    ("Hey, Garbis! What's up?", "direct"),
    ("okay garbis how tall is the eiffel tower", "direct"),
    ("so then I was like yo garbis what's good", "direct"),       # a wake phrase anywhere
    ("garbis", "direct"),
    ("Garbis?", "direct"),
    # no wake phrase: he decides whether to butt in (2026-11-27); still enough for commands
    ("garbis, tell me a joke about robots please", "named"),
    ("ok so garbis how tall is the eiffel tower", "named"),
    ("what do you think about that one, garbis?", "named"),
    ("garbis is so slow today", "named"),
    ("is garbis on", "named"),                                    # short phrase
    ("every time i wanted to use garbis i need to write a bunch of commands", "mentioned"),
    ("yeah i showed my mom garbis yesterday at the party", "mentioned"),
    ("nothing to see here at all", None),
])
def test_addressing(text, expected):
    from garbis_server.conversation import addressing
    assert addressing(text) == expected


async def test_name_without_wake_phrase_asks_whether_to_butt_in():
    g, app, brain, voice = make_garbis()
    await hear(g, "garbis is so slow today")
    await idle(g)
    assert brain.chime_asked == ["garbis is so slow today"]
    assert voice.spoken == [] and brain.remembered == []        # FakeBrain.chime is False: stays quiet

    brain.chime = True
    await hear(g, "garbis what's the capital of france")
    await idle(g)
    assert voice.spoken == ["Hi there.", "Beep boop."]


async def test_wake_phrase_always_answers_without_the_check():
    g, app, brain, voice = make_garbis()
    await hear(g, "hey garbis is so slow today")
    await idle(g)
    assert brain.chime_asked == [] and voice.spoken == ["Hi there.", "Beep boop."]


def test_commands_need_only_the_name():
    from garbis_server import commands
    assert commands.match("hey garbis lock in") == "mode_high"
    assert commands.match("garbis lock out") == "mode_low"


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
    await hear(g, "hey garbis what am i looking at")
    await idle(g)
    await until(lambda: brain.restored == 1)

    assert app.heard() == [("hey garbis what am i looking at", "look")]
    assert app.of("capture_screen")
    assert brain.images == [JPEG]
    opener = voice.spoken[0]
    assert opener in config.LOOK_LINES["low"]                        # covers the model swap
    assert [s["text"] for s in app.of("say")] == [opener, "That's Hollow Knight on Steam, beep!"]  # fast: no bridge
    assert brain.remembered[0][2] == f"{opener} That's Hollow Knight on Steam, beep!"


async def test_question_right_after_a_look_looks_again():
    # 2026-12-09 logs: "find the panda" (look), then "okay, give me the row and column where is it?" went to the
    # talking model, which can't see, and it made up "row 4, column 7"
    brain = FakeBrain(replies=["A find the panda puzzle."])
    g, app, _, _ = make_garbis(brain)
    app.screen = JPEG
    await hear(g, "hey garbis what am i looking at? find the panda.")
    await idle(g)
    await hear(g, "okay, give me the row and column where is it?")
    await idle(g)
    assert app.heard()[-1] == ("okay, give me the row and column where is it?", "look")
    assert brain.images == [JPEG, JPEG]
    # the vision model has no memory, so it gets the earlier question too
    assert brain.texts[-1] == "hey garbis what am i looking at? find the panda. ... okay, give me the row and column where is it?"
    assert brain.remembered[-1][0] == "okay, give me the row and column where is it?"   # memory keeps my words


@pytest.mark.parametrize("text", ["let me go check.", "he failed it again.", "haha nice"])
async def test_remark_after_a_look_doesnt_look_again(text):
    brain = FakeBrain(replies=["A find the panda puzzle."])
    g, app, _, _ = make_garbis(brain)
    app.screen = JPEG
    await hear(g, "hey garbis what am i looking at?")
    await idle(g)
    await hear(g, text)
    await idle(g)
    assert brain.images[1:] in ([], [None])                          # no second look


async def test_question_after_a_normal_reply_doesnt_look():
    brain = FakeBrain(replies=["Beep boop."])
    g, app, _, _ = make_garbis(brain)
    app.screen = JPEG
    await hear(g, "hey garbis tell me a joke")
    await idle(g)
    await hear(g, "where did you hear that?")
    await idle(g)
    assert JPEG not in brain.images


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
    await hear(g, "hey garbis what am i looking at")
    await idle(g)
    assert voice.spoken[0] in config.LOOK_LINES["high"]


async def test_slow_look_adds_a_bridge_line(monkeypatch):
    monkeypatch.setattr(config, "LOOK_BRIDGE_AFTER_S", 0.05)
    brain = FakeBrain(replies=["Hollow Knight, beep!"])
    brain.gate = asyncio.Event()                                     # the vision model is still loading
    g, app, _, voice = make_garbis(brain)
    app.screen = JPEG
    await hear(g, "hey garbis what am i looking at")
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
    await hear(g, "hey garbis look at this")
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
    await hear(g, "hey garbis can you see my screen")
    await idle(g)
    await task
    assert voice.spoken[0] in config.LOOK_LINES["low"] and voice.spoken[1:] == [getattr(config, line)]


# ---- "hey garbis what's chat saying?" (v3) ----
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
    await hear(g, "hey garbis what's chat saying")
    await until(lambda: brain.remembered)
    await idle(g)

    assert app.heard() == [("hey garbis what's chat saying", "command")]
    ctx = brain.contexts[-1]
    assert "Viewer: pog that was sick\nMod: gg\nYOU: say meow garbis" in ctx and "OldTimer" not in ctx
    assert brain.remembered == [("hey garbis what's chat saying", "mic", "Hi there. Beep boop.")]


async def test_chat_recap_when_chat_is_quiet_or_offline():
    g, app, brain, voice = make_garbis()
    g.chat = FakeChat([])
    await hear(g, "hey garbis whats chat saying")
    await until(lambda: app.of("turn_end"))
    assert [s["text"] for s in app.of("say")] == [config.CHAT_QUIET_LINE]

    g.chat = FakeChat([("Viewer", "hi", 5)], connected=False)
    await hear(g, "hey garbis read chat")
    await until(lambda: len(app.of("turn_end")) == 2)
    assert [s["text"] for s in app.of("say")][-1] == config.CHAT_OFFLINE_LINE
    assert brain.contexts == [] and brain.remembered == []


async def test_chat_recap_with_the_chat_button_off():
    g, app, brain, voice = make_garbis()
    g.chat = FakeChat([("Viewer", "hi", 5)])
    g.on_message({"type": "chat_off", "off": True})
    await hear(g, "hey garbis what's chat saying")
    await until(lambda: app.of("turn_end"))
    assert [s["text"] for s in app.of("say")] == [config.CHAT_DISABLED_LINE]
    assert brain.contexts == [] and brain.remembered == []


async def test_voice_switches_chat_commands_off_and_on_and_tells_the_app():
    g, app, brain, voice = make_garbis()
    g.chat = FakeChat([("Viewer", "hi", 5)])
    await hear(g, "garbis turn off chat commands")
    await until(lambda: app.of("turn_end"))
    assert g.chat_off and app.of("chat_off")[-1]["off"] is True
    assert [s["text"] for s in app.of("say")] == [config.CHAT_SWITCH_LINES[False]]

    await hear(g, "turn on chat commands")              # no "garbis": not for him
    await asyncio.sleep(0.2)
    assert g.chat_off

    await hear(g, "garbis turn on chat commands")
    await until(lambda: len(app.of("turn_end")) == 2)
    assert not g.chat_off and app.of("chat_off")[-1]["off"] is False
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
    brain.chime = True
    g, app, _, voice = make_garbis(brain)
    app.screen = JPEG
    await hear(g, "wow garbis whats that guy doing over there")    # "garbis" mid-sentence
    await idle(g)
    assert brain.routed == ["wow garbis whats that guy doing over there"]
    assert brain.chime_asked == ["wow garbis whats that guy doing over there"]   # butt in? first (2026-12-10)
    assert app.heard() == [("wow garbis whats that guy doing over there", "look")]
    assert brain.images == [JPEG] and "That's a giant frog." in voice.spoken


async def test_chat_recap_with_garbis_mid_sentence():
    g, app, brain, voice = make_garbis()
    g.chat = FakeChat([("Viewer", "pog", 5)])
    await hear(g, "oh my god. garbis what is the chat saying?")    # 11-27 log: was [mentioned], never read chat
    await idle(g)
    assert app.heard() == [("oh my god. garbis what is the chat saying?", "command")]
    assert "Viewer: pog" in brain.contexts[-1]


async def test_wider_chat_and_clip_phrases_need_the_wake_word(monkeypatch):
    g, app, brain, voice = make_garbis()
    g.chat = FakeChat([("Viewer", "pog", 5)])
    ran = []

    async def run(kind, text, say):
        ran.append(kind)

    monkeypatch.setattr(g.cmds, "run", run)
    await hear(g, "hey garbis what are the viewers up to")
    await idle(g)
    assert "Viewer: pog" in brain.contexts[-1]
    await hear(g, "hey garbis record that")
    await until(lambda: ran == ["clip"])
    await hear(g, "i need to record that later for my friend")       # no "garbis": not a clip
    await idle(g)
    assert ran == ["clip"] and brain.routed == []


async def test_every_question_gets_the_decide_check_but_greetings_dont():
    g, app, brain, voice = make_garbis()
    await hear(g, "hey garbis what's the capital of france")       # 2026-12-10: no hint word needed any more
    await idle(g)
    g.followup_until = 0.0                                         # a new conversation
    await hear(g, "hey garbis")                                    # nothing to decide
    await idle(g)
    assert brain.routed == ["hey garbis what's the capital of france"]
    assert [a for _, a in app.heard()] == ["reply", "reply"]
    assert brain.images == [None, None]


async def test_mention_said_to_someone_else_is_never_routed():
    # 2026-12-10 logs: "if i have three garbis running at the same time" (to a friend) -> a screen look
    g, app, brain, voice = make_garbis()
    brain.route_answer = "LOOK"
    await hear(g, "i told my friend garbis would love that song honestly")
    await idle(g)
    assert brain.chime_asked and not brain.routed         # FakeBrain.chime is False: stays quiet, no look
    assert app.of("say") == [] and brain.images == []


async def test_routing_failure_just_answers():
    g, app, brain, voice = make_garbis()
    brain.route_fail = True
    await hear(g, "hey garbis is that good")
    await idle(g)
    assert app.heard() == [("hey garbis is that good", "reply")] and voice.spoken == ["Hi there.", "Beep boop."]


async def test_mode_without_routing_skips_the_check():
    g, app, brain, voice = make_garbis()
    brain.spec = {"route": False}                         # regular mode
    await hear(g, "hey garbis that was hilarious")
    await idle(g)
    assert brain.routed == [] and app.heard() == [("hey garbis that was hilarious", "reply")]


# ---- "hey garbis say hi to chat" (v3) ----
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
    await hear(g, "hey garbis say hi to chat")
    await until(lambda: app.of("turn_end"))
    await idle(g)
    assert app.heard() == [("hey garbis say hi to chat", "command")]
    assert tw.sent == ["Hello chat, beep boop!"]                         # quotes stripped
    assert voice.spoken[0] in config.CHAT_POSTED_LINES                   # a quick "Done.", not the message again
    assert brain.remembered == [("hey garbis say hi to chat", "mic", "[posted in chat] Hello chat, beep boop!")]


async def test_chat_post_refuses_filtered_words_and_needs_garbis_and_the_mic():
    g, app, brain, voice = make_garbis()
    tw = _with_chat(g)
    brain.chat_message = "streamer is trash lol"
    await hear(g, "hey garbis tell chat what you think")
    await until(lambda: app.of("turn_end"))
    assert tw.sent == [] and voice.spoken == [config.CHAT_POST_REFUSED_LINE]

    await hear(g, "i should say hi to chat soon")                       # no "garbis"
    await hear(g, "hey garbis say hi to chat", "desktop")                   # a guest
    await idle(g)
    assert tw.sent == [] and len(brain.composed) == 1


async def test_chat_post_cooldown_offline_and_failure(monkeypatch):
    g, app, brain, voice = make_garbis()
    g.chat = None
    await hear(g, "hey garbis say hi to chat")
    await until(lambda: voice.spoken)
    assert voice.spoken == [config.CHAT_POST_OFFLINE_LINE]

    tw = _with_chat(g)
    await hear(g, "hey garbis say hi to chat")
    await until(lambda: len(voice.spoken) == 2)
    await hear(g, "hey garbis say bye to chat")                             # right after: too soon
    await until(lambda: len(voice.spoken) == 3)
    assert voice.spoken[2] == config.CHAT_POST_TOO_SOON_LINE and len(tw.sent) == 1

    g._last_chat_post = -1e9
    tw.ok = False
    await hear(g, "hey garbis say bye to chat")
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
    await hear(g, "hey garbis type test in the chat")
    await until(lambda: app.of("turn_end"))
    assert tw.sent == ["test"] and brain.composed == []
    assert voice.spoken[0] in config.CHAT_POSTED_LINES


# ---- conversation mode (2026-12-08) ----

async def test_followup_counts_from_when_you_started_talking(monkeypatch):
    monkeypatch.setattr(config, "FOLLOWUP_SECONDS", 0.15)
    g, app, brain, _ = make_garbis()
    await hear(g, "hey garbis hi")
    await idle(g)
    started = time.monotonic()                       # started replying inside the window...
    await asyncio.sleep(0.2)                         # ...but finished after it
    await g._on_utterance(SpeechEvent("utterance", "mic", audio="i was telling you about my day", t_start=started),
                          time.monotonic())
    await idle(g)
    assert app.heard()[-1] == ("i was telling you about my day", "followup")


async def test_thanks_ends_the_conversation_quietly():
    g, app, brain, voice = make_garbis()
    await hear(g, "hey garbis hi")
    await idle(g)
    spoken = len(voice.spoken)
    await hear(g, "okay thanks")
    await idle(g)
    assert app.heard()[-1] == ("okay thanks", "ended")
    assert len(voice.spoken) == spoken and g.followup_until == 0.0
    await hear(g, "so anyway guys")                  # the window is closed now
    assert app.heard()[-1] == ("so anyway guys", "ignored")


async def test_thanks_garbis_is_not_a_question():
    g, app, brain, voice = make_garbis()
    await hear(g, "thanks garbis")
    await idle(g)
    assert app.heard() == [("thanks garbis", "ended")] and voice.spoken == []


async def test_reactions_in_the_window_get_no_reply_but_keep_it_open():
    g, app, brain, voice = make_garbis(FakeBrain(replies=["Clip saved."]))
    await hear(g, "hey garbis hi")
    await idle(g)
    spoken = len(voice.spoken)
    await hear(g, "haha")
    await hear(g, "oh my god what the fuck")
    assert len(voice.spoken) == spoken
    await hear(g, "how long was that clip")          # a real reply still gets an answer
    await idle(g)
    assert app.heard()[-1] == ("how long was that clip", "followup")


async def test_yes_answers_his_question():
    g, app, brain, voice = make_garbis(FakeBrain(replies=["Want a joke?"]))
    await hear(g, "hey garbis i'm bored")
    await idle(g)
    assert g.last_reply_question
    assert g.followup_until - time.monotonic() > config.FOLLOWUP_SECONDS   # longer window after a question
    await hear(g, "yes")
    await idle(g)
    assert app.heard()[-1] == ("yes", "followup")


async def test_reply_is_cut_to_two_sentences():
    brain = FakeBrain(replies=["Sir, I see.", "Like a sandwich gone cold.", "A little humor goes a long way.",
                               "That's how you win."])
    g, app, _, voice = make_garbis(brain)
    await hear(g, "hey garbis i only clipped it because it wasn't funny")
    await idle(g)
    assert voice.spoken == ["Sir, I see.", "Like a sandwich gone cold."]


async def test_long_asks_get_more_room():
    brain = FakeBrain(replies=["Once upon a time.", "A robot.", "The end."])
    g, app, _, voice = make_garbis(brain)
    await hear(g, "hey garbis tell me a story")
    await idle(g)
    assert len(voice.spoken) == 3


async def test_a_mention_with_screen_words_is_checked_before_looking():
    brain = FakeBrain()
    brain.chime = False
    g, app, _, voice = make_garbis(brain)
    await hear(g, "oh my god look at that garbis coming in clutch")
    await idle(g)
    assert voice.spoken == [] and brain.images == []


def test_dont_clip_is_not_a_clip():
    from garbis_server import commands
    assert commands.match("goddamnit, don't clip that bro") is None
    assert commands.match("hey garbis, clip that") == "clip"


# ---- second pass (2026-12-08 evening logs) ----

async def test_garbis_question_is_answered_without_the_butt_in_check():
    brain = FakeBrain()
    brain.chime = False
    g, app, _, voice = make_garbis(brain)
    await hear(g, "garbis what are you doing?")
    await idle(g)
    assert app.heard() == [("garbis what are you doing?", "reply")] and brain.chime_asked == []


async def test_story_follow_ups_stay_long():
    brain = FakeBrain(replies=["One."])
    g, app, _, voice = make_garbis(brain)
    await hear(g, "hey garbis tell me a story")
    await idle(g)
    await hear(g, "start it")                        # no "story" in it, but we're mid-story
    await idle(g)
    assert brain.longs == [True, True]


async def test_follow_ups_skip_the_routing_check():
    brain = FakeBrain(replies=["Hi."])
    g, app, _, voice = make_garbis(brain)
    await hear(g, "hey garbis hi")
    await idle(g)
    await hear(g, "why is that a problem")
    await idle(g)
    assert brain.routed == [] and brain.images == [None, None]


async def test_sir_only_now_and_then_in_locked_in():
    brain = FakeBrain(replies=["Got it, sir."])
    brain.mode = "high"
    g, app, _, voice = make_garbis(brain)
    for _ in range(3):
        await hear(g, "hey garbis hi")
        await idle(g)
    assert voice.spoken == ["Got it, sir.", "Got it.", "Got it."]


async def test_forget_everything_wipes_memory():
    g, app, brain, voice = make_garbis()
    brain.memory = type("M", (), {"messages": [{"role": "user", "content": "x"}]})()
    brain.forget = lambda: setattr(brain.memory, "messages", [])
    await hear(g, "hey garbis forget everything")
    await idle(g)
    assert brain.memory.messages == [] and voice.spoken == [config.FORGET_LINE]


async def test_a_stuck_loop_is_cut_at_the_first_repeat():
    brain = FakeBrain(replies=["I'd rest.", "I'd rest.", "I'd rest."])
    g, app, _, voice = make_garbis(brain)
    await hear(g, "hey garbis tell me a long story")
    await idle(g)
    assert voice.spoken == ["I'd rest."]


async def test_tacked_on_filler_is_dropped():
    brain = FakeBrain(replies=["Thanks.", "Got it."])
    g, app, _, voice = make_garbis(brain)
    await hear(g, "hey garbis you're the best")
    await idle(g)
    assert voice.spoken == ["Thanks."]


async def test_leading_filler_is_dropped_but_a_lone_one_is_said():
    brain = FakeBrain(replies=["Got it.", "Let's do math."])
    g, app, _, voice = make_garbis(brain)
    await hear(g, "hey garbis doing math homework")
    await idle(g)
    assert voice.spoken == ["Let's do math."]
    brain.replies = ["Got it."]
    await hear(g, "hey garbis remember that")
    await idle(g)
    assert voice.spoken[-1] == "Got it."


def test_how_long_is_not_a_long_ask():
    from garbis_server.conversation import wants_long
    assert not wants_long("how long is a fortnite match?")
    assert wants_long("now make a really long one")


async def test_question_by_name_while_he_talks_is_answered_after():
    # 2026-12-10 logs: "how did we do garbis?" said while he finished "Got 'em." was dropped
    brain = FakeBrain(replies=["One.", "Two."])
    g, app, _, voice = make_garbis(brain, FakeApp(play_time=0.05))
    await hear(g, "hey garbis count to two")
    await until(lambda: g.turn is not None and g.turn.spoken)
    await hear(g, "how did we do garbis?")
    assert app.heard()[-1] == ("how did we do garbis?", "queued")
    await until(lambda: len(brain.remembered) == 2, timeout=3)
    assert brain.remembered[1][0] == "how did we do garbis?"


async def test_remark_while_he_talks_is_still_ignored_and_stop_drops_the_queue():
    brain = FakeBrain(replies=[f"Sentence {i}." for i in range(6)])
    g, app, _, voice = make_garbis(brain, FakeApp(play_time=0.05))
    await hear(g, "hey garbis tell me a story")
    await until(lambda: g.turn is not None and g.turn.spoken)
    await hear(g, "they are dead")
    assert app.heard()[-1] == ("they are dead", "ignored")
    await hear(g, "hey garbis what's two plus two")
    await hear(g, "stop")
    await idle(g)
    await asyncio.sleep(0.1)
    assert len(brain.remembered) == 1


@pytest.mark.parametrize("text, want", [
    ("garbis save a screenshot", "screenshot_save"),
    ("hey garbis, take a screenshot.", "screenshot_save"),
    ("garbis screenshot this", "screenshot_save"),
    ("did you see that screenshot", None),
])
def test_screenshot_phrases(text, want):
    from garbis_server import commands
    assert commands.match(text) == want


async def test_save_a_screenshot(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    g, app, brain, voice = make_garbis()
    app.screen = b"\xff\xd8fake-jpeg"
    await hear(g, "garbis save a screenshot")
    await idle(g)
    saved = list((tmp_path / "screens").glob("*.jpg"))
    assert len(saved) == 1 and saved[0].read_bytes() == b"\xff\xd8fake-jpeg"
    assert voice.spoken == [config.SCREENSHOT_SAVED_LINES["low"]]


def test_turn_numbers_dont_restart_at_one():
    # 2026-12-10 logs: after a restart the app still skipped audio for turns it had cut off before ("who am i?"
    # went unanswered as turn 7): each run counts from somewhere new
    g, *_ = make_garbis()
    first = next(g._turn_ids)
    assert first > 1000 and first < 2**32


# ---- a look sees several frames (2026-12-14) ----

def frame(colour) -> bytes:
    import io
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (1920, 804), colour).save(out, "JPEG")
    return out.getvalue()


async def test_a_look_sees_frames_from_while_i_asked_and_after(monkeypatch):
    """ "what am I looking at?" got one still of a moving scene: now frames from while I asked, now, and a second
    later, oldest first, the newest at full size."""
    monkeypatch.setattr(config, "LOOK_AFTER_S", 0.05)
    monkeypatch.setattr(config, "LOOK_MIN_GAP_S", 0.0)
    brain = FakeBrain(replies=["Sonic racing through a city."])
    g, app, _, _ = make_garbis(brain)
    now = time.monotonic()
    g.frames.extend([(now - 9, frame((9, 9, 9))), (now - 3, frame((1, 1, 1))), (now - 2, frame((2, 2, 2)))])
    app.screen = latest = frame((5, 5, 5))
    await hear(g, "hey garbis what am i looking at")
    await idle(g)
    seen = brain.images[0]
    assert isinstance(seen, list) and len(seen) == 4                  # 2 while I asked, now, a bit later; 9 s: too old
    assert seen[-1] == latest                                        # the newest, full size
    from PIL import Image
    import io
    assert Image.open(io.BytesIO(seen[0])).width == config.LOOK_SMALL_WIDTH


async def test_frames_close_together_count_once_and_at_most_max(monkeypatch):
    monkeypatch.setattr(config, "LOOK_MAX_FRAMES", 3)
    brain = FakeBrain(replies=["A menu."])
    g, app, _, _ = make_garbis(brain)
    now = time.monotonic()
    g.frames.extend([(now - 7 + i * 0.2, frame((i, i, i))) for i in range(30)])   # 0.2 s apart for 6 s
    app.screen = frame((5, 5, 5))
    await hear(g, "hey garbis what am i looking at")
    await idle(g)
    assert len(brain.images[0]) == 3


async def test_a_frame_that_cant_be_read_still_leaves_a_look():
    brain = FakeBrain(replies=["A menu."])
    g, app, _, _ = make_garbis(brain)
    g.frames.append((time.monotonic() - 2, b"not a jpeg"))
    app.screen = latest = frame((5, 5, 5))
    await hear(g, "hey garbis what am i looking at")
    await idle(g)
    assert brain.images == [latest]


async def test_talking_grabs_frames_only_with_screen_vision_on(monkeypatch):
    monkeypatch.setattr(config, "LOOK_PREFETCH_EVERY_S", 0.02)
    g, app, _, _ = make_garbis(FakeBrain())
    g._on_event(SpeechEvent("start", "mic"))                         # no screenshots coming: vision is off
    await asyncio.sleep(0.05)
    assert not app.of("capture_screen")
    g.mic_speaking = False
    app.screen = JPEG
    g.on_screen(0, JPEG)                                             # the app's every-few-seconds one: it's on
    g._on_event(SpeechEvent("start", "mic"))
    await asyncio.sleep(0.07)
    assert len(app.of("capture_screen")) >= 2 and len(g.frames) >= 3
    g.mic_speaking = False                                           # I stopped talking: so does the grabbing
    await asyncio.sleep(0.05)
    n = len(app.of("capture_screen"))
    await asyncio.sleep(0.05)
    assert len(app.of("capture_screen")) == n
