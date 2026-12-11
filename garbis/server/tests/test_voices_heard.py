"""2026-12-10: who's talking (voices.py), commands only in my voice, people in the room, and "garbis, are you
hearing this?" (overheard.py), plus the "let him decide" HEARD route."""
import asyncio
import time

import numpy as np
import pytest

from garbis_server import config
from garbis_server.brain import tag
from garbis_server.commands import voice_command
from garbis_server.overheard import Overheard, wants_heard, wants_heard_search
from garbis_server.vad import SpeechEvent
from garbis_server.voices import Voices, Who

from fakes import FakeBrain, FakeSearcher, FakeVoices, make_garbis


async def hear(g, text, source="mic"):
    await g._on_utterance(SpeechEvent("utterance", source, audio=text), time.monotonic())


async def until(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out waiting")
        await asyncio.sleep(0.005)


async def idle(g):
    await until(lambda: g.turn is None and all(t is g._learn_timer for t in g._tasks))
    await asyncio.sleep(0.01)


def friend(name="christy", score=0.7):
    return Who(name, score, 0.1, 2.0)


STRANGER = Who("", 0.0, 0.05, 2.0)                # long phrase, clearly not me
UNSURE = Who("", 0.0, 0.1, 0.6)                   # too short to be sure


# ---- phrases ----
@pytest.mark.parametrize("text, want", [
    ("garbis are you hearing this", True),
    ("garbis did you hear that?", True),
    ("hey garbis, is she right?", True),
    ("garbis look up if he's right", True),
    ("garbis back me up here", True),
    ("garbis can you hear me", False),               # about my mic, not something overheard
    ("garbis do you hear me", False),
    ("garbis what's the capital of france", False),
])
def test_wants_heard(text, want):
    assert wants_heard(text) is want


def test_wants_heard_search():
    assert wants_heard_search("garbis look up if she is right")
    assert wants_heard_search("garbis fact check that")
    assert not wants_heard_search("garbis is she right")


@pytest.mark.parametrize("text, want", [
    ("garbis learn my voice", ("voice_learn", "")),
    ("hey garbis, learn Christy's voice.", ("voice_learn", "Christy")),
    ("garbis this is sam, remember his voice", ("voice_learn", "Sam")),
    ("garbis forget sam's voice", ("voice_forget", "Sam")),
    ("garbis whose voice is this?", ("voice_who", "")),
    ("garbis learn her voice", None),                 # no name: not a command
    ("garbis remember that song", None),
])
def test_voice_command(text, want):
    assert voice_command(text) == want


def test_room_tag():
    assert tag("hi", "room") == "[in the room] hi"
    assert tag("hi", "room:Christy") == "[in the room: Christy] hi"
    assert tag("hi", "mic") == "hi"


# ---- overheard buffer ----
def test_overheard_keeps_the_last_minute_and_labels_who():
    o = Overheard(keep_s=60)
    now = time.monotonic()
    o.add("mic", "too old", "", at=now - 120)
    o.add("mic", "i think so", "you", at=now - 10)
    o.add("mic", "the moon is cheese", "Christy", at=now - 5)
    o.add("desktop", "no it isn't", "", at=now - 2)
    assert o.transcript(now).splitlines() == [
        "You (owner): i think so",
        "Christy (in the room): the moon is cheese",
        "On the call / desktop audio: no it isn't",
    ]
    assert o.has_recent(now)


def test_only_my_own_lines_dont_count_as_something_overheard():
    o = Overheard()
    o.add("mic", "just me talking", "you")
    assert not o.has_recent()
    o.add("mic", "can't tell who", None)              # no voices: could be anyone near the mic
    assert o.has_recent()


async def test_are_you_hearing_this_answers_from_what_was_overheard():
    brain = FakeBrain(replies=["She's wrong, it's rock."])
    g, app, _, voice = make_garbis(brain)
    await hear(g, "the moon is made of cheese", "desktop")
    await hear(g, "garbis are you hearing this")
    await idle(g)
    assert app.heard()[-1] == ("garbis are you hearing this", "heard")
    assert "the moon is made of cheese" in brain.contexts[-1]
    assert voice.spoken == ["She's wrong, it's rock."]


async def test_nothing_overheard_says_so_without_the_brain():
    g, app, brain, voice = make_garbis()
    await hear(g, "garbis did you hear that")
    await idle(g)
    assert brain.texts == [] and voice.spoken == [config.HEARD_NOTHING_LINES["low"]]


async def test_look_up_if_she_is_right_searches_what_was_heard():
    brain = FakeBrain(replies=["No, it's rock."])
    searcher = FakeSearcher()
    g, app, _, voice = make_garbis(brain, searcher=searcher)
    await hear(g, "the moon is made of cheese", "desktop")
    await hear(g, "garbis look up if she is right")
    await idle(g)
    assert app.heard()[-1] == ("garbis look up if she is right", "heard + search")
    assert brain.heard_queries and "the moon is made of cheese" in brain.heard_queries[0][0]
    assert searcher.queries == [brain.heard_query_answer]
    ctx = brain.contexts[-1]
    assert "the moon is made of cheese" in ctx and "Seattle beat New England" in ctx
    assert "{query}" not in ctx and "{heard}" not in ctx
    assert voice.spoken[-1] == "No, it's rock."


async def test_decide_can_pick_heard_only_when_something_was_overheard(monkeypatch):
    monkeypatch.setattr(config, "DESKTOP_TAIL_S", 0.0)    # desktop audio right after he spoke still counts
    brain = FakeBrain(replies=["Bold claim."])
    brain.route_answer = "HEARD"
    g, app, _, _ = make_garbis(brain)
    await hear(g, "garbis what do you make of that claim?")
    await idle(g)
    assert brain.heard_flags == [False] and app.heard()[-1][1] == "reply"
    g.followup_until = 0.0
    await hear(g, "pineapple belongs on pizza", "desktop")
    await hear(g, "garbis what do you make of that claim?")
    await idle(g)
    assert brain.heard_flags[-1] is True
    assert app.heard()[-1] == ("garbis what do you make of that claim?", "heard (decided)")
    assert "pineapple belongs on pizza" in brain.contexts[-1]


async def test_a_new_device_forgets_what_was_overheard():
    g, app, brain, voice = make_garbis()
    await hear(g, "the moon is made of cheese", "desktop")
    await g._device_changed(None)
    assert not g.overheard.lines


# ---- commands only in my voice ----
async def test_someone_else_cant_switch_modes():
    voices = FakeVoices()
    voices.who["garbis lock in"] = STRANGER
    g, app, brain, voice = make_garbis(voices=voices)
    await hear(g, "garbis lock in")
    await idle(g)
    assert brain.switched == []
    assert app.heard() == [("garbis lock in", "refused")]
    assert voice.spoken == [config.NOT_OWNER_LINES["low"]]


async def test_a_known_friend_cant_either_but_i_can():
    voices = FakeVoices()
    voices.people["christy"] = {"name": "Christy", "prints": [[1.0]]}
    voices.who["garbis lock in"] = friend()
    g, app, brain, voice = make_garbis(voices=voices)
    await hear(g, "garbis lock in")
    await idle(g)
    assert brain.switched == []
    voices.who.clear()                                   # now it's me
    await hear(g, "garbis lock in")
    await until(lambda: brain.switched == ["high"])


async def test_unsure_counts_as_me():
    voices = FakeVoices()
    voices.who["garbis lock in"] = UNSURE
    g, app, brain, voice = make_garbis(voices=voices)
    await hear(g, "garbis lock in")
    await until(lambda: brain.switched == ["high"])


async def test_before_my_voice_is_learned_anyone_can():
    voices = FakeVoices(owner_known=False)
    voices.who["garbis lock in"] = STRANGER
    g, app, brain, voice = make_garbis(voices=voices)
    await hear(g, "garbis lock in")
    await until(lambda: brain.switched == ["high"])


async def test_guests_on_desktop_cant_run_commands_once_my_voice_is_learned(monkeypatch):
    ran = []
    g, app, brain, voice = make_garbis(voices=FakeVoices())

    async def run(kind, text, say):
        ran.append(kind)

    monkeypatch.setattr(g.cmds, "run", run)
    await hear(g, "garbis clip that", "desktop")
    await idle(g)
    assert ran == [] and app.heard()[-1][1] == "refused"


async def test_a_friend_cant_answer_my_yes_no():
    voices = FakeVoices()
    voices.who["yes"] = STRANGER
    brain = FakeBrain(replies=["Answer."])
    searcher = FakeSearcher()
    g, app, _, voice = make_garbis(brain, searcher=searcher, voices=voices)
    await hear(g, "hey garbis who won the super bowl", "desktop")
    await until(lambda: g._guest_search_awaiting() and g.turn is None)
    await hear(g, "yes")
    await idle(g)
    assert searcher.queries == []                        # still waiting for my answer
    assert g._guest_search_awaiting()


# ---- people in the room ----
async def test_a_friend_on_my_mic_is_tagged_for_the_brain_and_the_log(tmp_path):
    from garbis_server.transcript import Transcript
    voices = FakeVoices()
    voices.people["christy"] = {"name": "Christy", "prints": [[1.0]]}
    voices.who["hey garbis how are you"] = friend()
    brain = FakeBrain(replies=["Hi Christy."])
    t = Transcript(tmp_path)
    g, app, _, _ = make_garbis(brain, transcript=t, voices=voices)
    await hear(g, "hey garbis how are you")
    await idle(g)
    assert brain.sources == ["room:Christy"]
    assert brain.remembered == [("hey garbis how are you", "room:Christy", "Hi Christy.")]
    assert app.of("heard")[-1]["speaker"] == "Christy"
    log = next(tmp_path.glob("*.log")).read_text()
    assert "Christy: hey garbis how are you" in log


async def test_an_unknown_voice_is_someone_in_the_room():
    voices = FakeVoices()
    voices.who["hey garbis how are you"] = STRANGER
    brain = FakeBrain(replies=["Hello."])
    g, app, _, _ = make_garbis(brain, voices=voices)
    await hear(g, "hey garbis how are you")
    await idle(g)
    assert brain.sources == ["room"]


async def test_what_friends_say_is_labelled_in_the_overheard_lines():
    voices = FakeVoices()
    voices.people["christy"] = {"name": "Christy", "prints": [[1.0]]}
    voices.who["the moon is made of cheese"] = friend()
    brain = FakeBrain(replies=["Nope."])
    g, app, _, _ = make_garbis(brain, voices=voices)
    await hear(g, "the moon is made of cheese")
    await hear(g, "garbis is she right")
    await idle(g)
    assert "Christy (in the room): the moon is made of cheese" in brain.contexts[-1]


# ---- learning voices ----
async def test_learn_my_voice_then_he_knows_it():
    voices = FakeVoices(owner_known=False)
    g, app, brain, voice = make_garbis(voices=voices)
    await hear(g, "garbis learn my voice")
    await idle(g)
    assert voice.spoken == [config.VOICE_LEARN_LINES["low"]]
    await hear(g, "the quick brown fox jumps over the lazy dog")
    await hear(g, "garbis what's two plus two")              # while learning, even this is just voice
    await idle(g)
    assert voices.learned == ["the quick brown fox jumps over the lazy dog", "garbis what's two plus two"]
    assert voices.knows_owner and brain.texts == []
    assert voice.spoken[-1] == config.VOICE_LEARNED_LINE.format(who="your voice")


async def test_stop_cancels_learning():
    voices = FakeVoices(owner_known=False)
    g, app, brain, voice = make_garbis(voices=voices)
    await hear(g, "garbis learn my voice")
    await idle(g)
    await hear(g, "stop")
    await idle(g)
    assert voices.learning is None and voices.learned == []


async def test_learning_gives_up_after_a_while(monkeypatch):
    monkeypatch.setattr(config, "VOICE_LEARN_TIMEOUT_S", 0.05)
    voices = FakeVoices(owner_known=False)
    g, app, brain, voice = make_garbis(voices=voices)
    await hear(g, "garbis learn my voice")
    await until(lambda: voice.spoken[-1:] == [config.VOICE_LEARN_FAILED_LINE])
    assert voices.learning is None


async def test_only_i_can_teach_him_a_friend():
    voices = FakeVoices()
    voices.who["garbis learn christy's voice"] = STRANGER
    g, app, brain, voice = make_garbis(voices=voices)
    await hear(g, "garbis learn christy's voice")
    await idle(g)
    assert voices.learning is None and voice.spoken == [config.NOT_OWNER_LINES["low"]]


async def test_whose_voice_is_this():
    voices = FakeVoices()
    voices.who["garbis whose voice is this"] = Who(config.OWNER, 0.83, 0.83, 1.5)
    g, app, brain, voice = make_garbis(voices=voices)
    await hear(g, "garbis whose voice is this")
    await idle(g)
    assert voice.spoken == ["That's you, Iven. Match 83 out of 100."]


async def test_voice_commands_without_the_model_say_so():
    voices = FakeVoices()
    voices.ready = False
    g, app, brain, voice = make_garbis(voices=voices)
    await hear(g, "garbis learn my voice")
    await idle(g)
    assert voice.spoken == [config.VOICE_OFF_LINE]


# ---- the real Voices, without a model file ----
def test_voices_without_a_model_are_off(tmp_path):
    v = Voices(path=tmp_path / "voices.json", model=tmp_path / "missing.onnx")
    v.load()
    assert not v.ready and not v.knows_owner
    assert asyncio.run(v.identify(np.zeros(16000, np.float32))) is None


def test_voices_identify_and_learn(tmp_path, monkeypatch):
    """Learning and matching with a stand-in embedder (the real one needs the 40 MB model)."""
    v = Voices(path=tmp_path / "voices.json", model=tmp_path / "missing.onnx")
    v.extractor = object()                                  # "loaded"
    monkeypatch.setattr(config, "VOICE_LEARN_S", 2.0)
    vec = {"me": np.array([1.0, 0, 0], np.float32), "friend": np.array([0, 1.0, 0], np.float32)}
    monkeypatch.setattr(v, "embed", lambda audio: vec["me" if audio[0] > 0 else "friend"])
    me, them = np.full(16000, 0.1, np.float32), np.full(16000, -0.1, np.float32)

    async def run():
        v.start_learning()
        assert not await v.learn_from(me)
        assert await v.learn_from(me)
        v.start_learning("Christy")
        await v.learn_from(them)
        await v.learn_from(them)
        return await v.identify(me), await v.identify(them)

    mine, theirs = asyncio.run(run())
    assert mine.owner and not mine.sure_not_owner
    assert theirs.name == "christy" and theirs.sure_not_owner and v.display(theirs) == "Christy"
    saved = Voices(path=tmp_path / "voices.json")
    saved.load()
    assert sorted(saved.people) == ["christy", config.OWNER]
    assert v.forget("Christy") and not v.forget("Nobody")


# ---- teammates on the call (2026-12-10, BIG_UPDATE_PLAN.md §4, phase 8) ----
@pytest.mark.parametrize("text, want", [
    ("garbis learn christy's voice from the call", True),
    ("garbis learn sam's voice on discord", True),
    ("garbis learn christy's voice", False),
])
def test_voice_from_call(text, want):
    from garbis_server.commands import voice_from_call
    assert voice_from_call(text) is want
    assert voice_command(text)[0] == "voice_learn"


async def test_learn_a_friend_from_the_call(monkeypatch):
    monkeypatch.setattr(config, "DESKTOP_TAIL_S", 0.0)       # his own echo window, right after a reply
    voices = FakeVoices()
    g, app, brain, voice = make_garbis(voices=voices)
    await hear(g, "garbis learn christy's voice from the call")
    await idle(g)
    assert voices.learning.source == "desktop"
    assert voice.spoken == [config.VOICE_LEARN_CALL_LINES["low"].format(name="Christy")]
    await hear(g, "hey garbis hi")                           # my mic still works normally meanwhile
    await idle(g)
    assert brain.texts == ["hey garbis hi"]
    await hear(g, "so i was thinking we land at the docks", source="desktop")
    await hear(g, "and then rotate north before the storm", source="desktop")
    await idle(g)
    assert voices.learned == ["so i was thinking we land at the docks", "and then rotate north before the storm"]
    assert voice.spoken[-1] == config.VOICE_LEARNED_LINE.format(who="Christy's voice")


async def test_stop_on_my_mic_cancels_learning_from_the_call():
    voices = FakeVoices()
    g, app, brain, voice = make_garbis(voices=voices)
    await hear(g, "garbis learn christy's voice from the call")
    await idle(g)
    await hear(g, "garbis stop")
    await idle(g)
    assert voices.learning is None


async def test_a_friend_on_the_call_is_named_for_the_brain():
    voices = FakeVoices()
    voices.people["christy"] = {"name": "Christy", "prints": [[1.0]]}
    voices.who["hey garbis what's up"] = friend()
    g, app, brain, voice = make_garbis(voices=voices)
    await hear(g, "hey garbis what's up", source="desktop")
    await idle(g)
    assert brain.sources[-1] == "desktop:Christy"
    assert voices.heard == ["christy"]
    assert tag("hi", "desktop:Christy") == "[guest: Christy] hi"


def test_learning_from_the_call_skips_other_voices(tmp_path, monkeypatch):
    v = Voices(path=tmp_path / "voices.json", model=tmp_path / "missing.onnx")
    v.extractor = object()
    monkeypatch.setattr(config, "VOICE_LEARN_S", 3.0)
    vec = {1: np.array([1.0, 0, 0], np.float32), 2: np.array([0, 1.0, 0], np.float32),
           3: np.array([0, 0, 1.0], np.float32)}
    monkeypatch.setattr(v, "embed", lambda audio: vec[int(audio[0])])
    v.people[config.OWNER] = {"name": config.OWNER, "prints": [vec[1].tolist()]}
    me, christy, sam = (np.full(16000, n, np.float32) for n in (1, 2, 3))

    async def run():
        v.start_learning("Christy", "desktop")
        assert not await v.learn_from(me)                   # sounds like me: skipped
        assert not await v.learn_from(christy)
        assert not await v.learn_from(christy)
        assert not await v.learn_from(sam)                  # unlike the first two: skipped
        assert v.learning.seconds == 2.0
        return await v.learn_from(christy)

    assert asyncio.run(run())
    who = asyncio.run(v.identify(christy))
    assert who.name == "christy"
    v.note_heard(who)
    v.note_heard(Who(config.OWNER, 0.9, 0.9, 2.0))          # me: not a teammate
    assert v.squad() == ["Christy"]
    v.heard_at["christy"] -= config.SQUAD_WINDOW_S + 1
    assert v.squad() == []


async def test_learning_a_friend_without_saying_where_picks_the_call(monkeypatch):
    # 2026-12-10 logs: "garbis, learn christi's voice." listened to my mic while Christi read for a minute on the
    # call, then took my own "i think he did it" as hers. Now: wherever someone who isn't me talks first
    monkeypatch.setattr(config, "DESKTOP_TAIL_S", 0.0)
    voices = FakeVoices()
    g, app, brain, voice = make_garbis(voices=voices)
    await hear(g, "garbis learn christi's voice")
    await idle(g)
    assert voices.learning.source == "any"
    await hear(g, "i think he did it")                       # me (my voice): not hers, handled as usual
    await idle(g)
    assert voices.learned == []
    christi = Who("", 0.0, 0.1, 3.0)
    voices.who = {t: christi for t in ("consider the ordinary map", "for most of human history")}
    await hear(g, "consider the ordinary map", source="desktop")
    await hear(g, "for most of human history", source="desktop")
    await idle(g)
    assert voices.learned == ["consider the ordinary map", "for most of human history"]
    assert voice.spoken[-1] == config.VOICE_LEARNED_LINE.format(who="Christi's voice")


async def test_learning_a_friend_in_the_room_uses_the_mic():
    voices = FakeVoices()
    g, *_ = make_garbis(voices=voices)
    await hear(g, "garbis learn sam's voice, he's right here")
    await idle(g)
    assert voices.learning.source == "mic"


async def test_stop_cancels_learning_from_anywhere():
    voices = FakeVoices()
    g, app, brain, voice = make_garbis(voices=voices)
    await hear(g, "garbis learn christi's voice")
    await idle(g)
    await hear(g, "garbis stop")
    await idle(g)
    assert voices.learning is None
