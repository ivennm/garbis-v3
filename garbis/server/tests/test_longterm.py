"""2026-12-10: permanent memory (longterm.py, BIG_UPDATE_PLAN.md §5): facts kept for good in the system prompt,
"garbis, remember that ..." / "garbis, forget that ..." (with a yes), the app's list, and facts he adds himself."""
import asyncio
import time

import pytest

from garbis_server import config
from garbis_server.brain import Brain
from garbis_server.commands import longterm_command, match
from garbis_server.longterm import LongTerm, spoken_fact
from garbis_server.memory import Memory
from garbis_server.vad import SpeechEvent
from garbis_server.voices import Who

from fakes import FakeBrain, FakeVoices, make_garbis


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


@pytest.fixture
def lt(tmp_path):
    store = LongTerm(tmp_path / "longterm.json", max_facts=5)
    store.load()
    return store


# ---- the store ----

def test_add_dedupes_saves_and_reloads(lt, tmp_path):
    a = lt.add("game", "My favorite game is Fortnite")
    assert lt.add("game", "my favorite game is fortnite.") is a          # same fact, other case / punctuation
    lt.add("person", "Christy is my friend", "voice")
    again = LongTerm(tmp_path / "longterm.json")
    again.load()
    assert [f.text for f in again.facts] == ["My favorite game is Fortnite", "Christy is my friend"]
    assert again.facts[1].source == "voice" and again.add("note", "New one").id == "f3"   # ids never reused


def test_full_refuses_new_facts(lt):
    for i in range(5):
        assert lt.add("note", f"fact {i}")
    assert lt.full and lt.add("note", "one more") is None


def test_remove_only_what_is_named(lt):
    a, b = lt.add("note", "one"), lt.add("note", "two")
    assert [f.text for f in lt.remove([a.id])] == ["one"]
    assert [f.text for f in lt.facts] == ["two"] and lt.remove(["nope"]) == []
    assert b in lt.facts


def test_prompt_block_and_brain_system_prompt(lt, tmp_path):
    brain = Brain(Memory(tmp_path / "m.json", 10), mode="low", client=object(), longterm=lt)
    base = config.MODES["low"]["system"]
    assert brain._history()[0]["content"] == base                       # no facts: the prompt is unchanged
    lt.add("game", "My favorite game is Fortnite")
    system = brain._history()[0]["content"]
    assert system.startswith(base) and system.endswith("\n- My favorite game is Fortnite")
    assert lt.numbered() == "1. My favorite game is Fortnite"


def test_spoken_fact_says_it_back_to_me():
    assert spoken_fact("My favorite game is Fortnite") == "Your favorite game is Fortnite"
    assert spoken_fact("I am allergic to cats.") == "You are allergic to cats."
    assert spoken_fact("Christy is my friend, she was here") == "Christy is your friend, she was here"


# ---- the commands ----

@pytest.mark.parametrize("text, want", [
    ("garbis remember that my favorite game is Fortnite", "lt_remember"),
    ("garbis, remember Christy plays support", "lt_remember"),
    ("garbis don't forget that I hate spiders", "lt_remember"),
    ("garbis add that to your permanent memory", "lt_remember"),
    ("garbis remember this for good", "lt_remember"),
    ("garbis remember that", None),                       # nothing to keep: just talk
    ("garbis do you remember when we played", None),
    ("garbis remember to clip that", "clip"),
    ("garbis remember my voice", "voice_learn"),          # voices come first
    ("garbis forget that I play Valorant", "lt_forget"),
    ("garbis remove Christy from your memory", "lt_forget"),
    ("garbis forget about Christy", "lt_forget"),
    ("garbis forget it", None),
    ("garbis forget about it", None),
    ("garbis forget that", None),
    ("garbis forget everything", "forget"),                # short-term only
    ("garbis clear your memory", "forget"),
    ("garbis forget Sam's voice", "voice_forget"),
])
def test_match(text, want):
    assert match(text) == want


def test_no_command_wipes_it_all():
    for text in ("forget everything you know", "wipe your permanent memory", "erase your long term memory",
                 "delete everything from your memory"):
        assert longterm_command(text) != "lt_remember"
        # "lt_forget" only removes what the brain matched, at most LONGTERM_FORGET_MAX, after a yes
        assert match(f"garbis {text}") in (None, "forget", "lt_forget")


# ---- in conversation ----

async def test_remember_saves_it_and_says_it_back(lt):
    g, app, brain, voice = make_garbis(longterm=lt)
    await hear(g, "garbis remember that my favorite game is fortnite")
    await idle(g)
    assert [f.text for f in lt.facts] == ["My favorite game is Fortnite"]
    assert voice.spoken == [config.LONGTERM_SAVED_LINES["low"].format(fact="Your favorite game is Fortnite")]
    assert app.of("longterm")[-1]["facts"][0]["text"] == "My favorite game is Fortnite"
    await hear(g, "garbis remember that my favorite game is fortnite")
    await idle(g)
    assert voice.spoken[-1] == config.LONGTERM_ALREADY_LINE and len(lt.facts) == 1


async def test_remember_needs_garbis_and_me(lt):
    voices = FakeVoices()
    voices.who["garbis remember that I hate pizza"] = Who("christy", 0.7, 0.1, 2.0)
    g, app, brain, voice = make_garbis(longterm=lt, voices=voices)
    await hear(g, "remember that I hate pizza")                   # no "garbis"
    await hear(g, "garbis remember that I hate pizza")            # a friend
    await hear(g, "garbis remember that I hate pizza", "desktop")
    await idle(g)
    assert lt.facts == [] and brain.longterm_asks == []


async def test_remember_when_full(lt):
    for i in range(5):
        lt.add("note", f"fact {i}")
    g, app, brain, voice = make_garbis(longterm=lt)
    await hear(g, "garbis remember that I hate spiders")
    await idle(g)
    assert voice.spoken == [config.LONGTERM_FULL_LINE] and brain.longterm_asks == []


async def test_forget_asks_first_and_only_a_yes_removes_it(lt):
    lt.add("game", "I play Valorant")
    lt.add("game", "My favorite game is Fortnite")
    g, app, brain, voice = make_garbis(longterm=lt)
    await hear(g, "garbis forget that I play valorant")
    await until(lambda: g._lt_awaiting() and g.turn is None)
    assert voice.spoken[-1] == config.LONGTERM_ASK_ONE.format(fact="You play Valorant")
    assert len(lt.facts) == 2                                     # nothing gone before the yes
    await hear(g, "yes")
    await idle(g)
    assert [f.text for f in lt.facts] == ["My favorite game is Fortnite"]
    assert voice.spoken[-1] == config.LONGTERM_FORGOT_LINE


async def test_forget_no_keeps_it(lt):
    lt.add("game", "I play Valorant")
    g, app, brain, voice = make_garbis(longterm=lt)
    await hear(g, "garbis forget that I play valorant")
    await until(lambda: g._lt_awaiting() and g.turn is None)
    await hear(g, "no")
    await idle(g)
    assert len(lt.facts) == 1 and voice.spoken[-1] == config.LONGTERM_KEPT_LINE


async def test_forget_too_many_or_none(lt):
    for i in range(5):
        lt.add("note", f"fact {i}")
    brain = FakeBrain()
    brain.longterm_numbers = [1, 2, 3, 4]
    g, app, _, voice = make_garbis(brain, longterm=lt)
    await hear(g, "garbis forget that I said stuff")
    await idle(g)
    assert voice.spoken[-1] == config.LONGTERM_TOO_MANY_LINE and len(lt.facts) == 5
    brain.longterm_numbers = [99]                                  # nothing real
    await hear(g, "garbis forget that I said stuff")
    await idle(g)
    assert voice.spoken[-1] == config.LONGTERM_NO_MATCH_LINE and not g._lt_awaiting()


async def test_app_lists_and_deletes_one(lt):
    a = lt.add("note", "one")
    lt.add("note", "two")
    g, app, brain, voice = make_garbis(longterm=lt)
    g.on_message({"type": "longterm_get"})
    assert [f["text"] for f in app.of("longterm")[-1]["facts"]] == ["one", "two"]
    g.on_message({"type": "longterm_delete", "id": a.id})
    assert [f["text"] for f in app.of("longterm")[-1]["facts"]] == ["two"]


async def test_learning_a_friends_voice_adds_them_and_forgetting_removes_it(lt):
    from garbis_server.voices import Who
    voices = FakeVoices()
    voices.who = {t: Who("", 0.0, 0.1, 2.0) for t in ("hello there", "this is me talking")}   # not my voice
    g, app, brain, voice = make_garbis(voices=voices, longterm=lt)
    await hear(g, "garbis learn christy's voice")
    await idle(g)
    await hear(g, "hello there")
    await hear(g, "this is me talking")
    await idle(g)
    assert [f.text for f in lt.facts] == [config.LONGTERM_VOICE_FACT.format(name="Christy")]
    await hear(g, "garbis forget christy's voice")
    await idle(g)
    assert lt.facts == []
