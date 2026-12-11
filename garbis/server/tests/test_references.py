"""2026-12-11: referring back to something said near him (or by him in a callout), or to what we talked about a few
minutes ago: the overheard buffer keeps 10 minutes and the lines a message refers to go in front of it."""
import asyncio
import time

from garbis_server import config
from garbis_server.brain import Brain
from garbis_server.memory import Memory
from garbis_server.overheard import Overheard
from garbis_server.vad import SpeechEvent

from fakes import FakeBrain, make_garbis


async def hear(g, text, source="mic"):
    await g._on_utterance(SpeechEvent("utterance", source, audio=text), time.monotonic())


async def idle(g, timeout=2.0):
    end = time.monotonic() + timeout
    while g.turn is not None:
        assert time.monotonic() < end, "timed out waiting"
        await asyncio.sleep(0.005)
    await asyncio.sleep(0.01)


# ---- picking the lines ----
def buffer():
    o = Overheard()
    now = time.monotonic()
    o.add("mic", "i haven't had sushi in a while", "you", at=now - 400)
    o.add("desktop", "the new skin costs two thousand vbucks", "", at=now - 300)
    o.add("mic", "my brother is coming over tonight", "you", at=now - 30)
    o.add("desktop", "bro the storm is huge", "", at=now - 10)
    return o, now


def test_a_shared_word_reaches_back_ten_minutes():
    o, now = buffer()
    lines = o.relevant("garbis, where should i get sushi?", now)
    assert lines == "Me (6 min ago): i haven't had sushi in a while"


def test_pointing_back_gets_whats_just_been_said():
    o, now = buffer()
    lines = o.relevant("garbis is that true?", now).splitlines()
    assert lines == ["Me: my brother is coming over tonight", "On the call / desktop audio: bro the storm is huge"]


def test_asking_what_was_said_earlier_gets_the_last_lines():
    o, now = buffer()
    lines = o.relevant("garbis, what was i saying earlier?", now).splitlines()
    assert len(lines) == 4 and lines[0].startswith("Me (6 min ago)")


def test_nothing_to_refer_to_adds_nothing():
    o, now = buffer()
    assert o.relevant("garbis tell me a joke", now) == ""
    assert Overheard().relevant("garbis is that true?") == ""


def test_older_than_ten_minutes_is_gone():
    o = Overheard()
    now = time.monotonic()
    o.add("mic", "sushi tonight", "you", at=now - config.OVERHEARD_REMEMBER_S - 5)
    assert o.relevant("garbis what about the sushi?", now) == ""


def test_his_own_callouts_are_kept_but_arent_someone_talking():
    o = Overheard()
    o.said("Storm's shrinking fast, get moving.")
    assert not o.has_recent() and o.transcript() == ""          # "did you hear that?" isn't about his own lines
    assert o.relevant("the storm is not shrinking garbis") == "You (Garbis), out loud: Storm's shrinking fast, get moving."


def test_a_long_line_is_cut():
    o = Overheard()
    o.add("desktop", "sushi " * 100, "")
    line = o.relevant("garbis sushi?")
    assert len(line) < config.REFERENCE_LINE_CHARS + 40 and line.endswith("...")


# ---- in a conversation ----
async def test_a_line_he_ignored_comes_along_when_i_refer_to_it():
    brain = FakeBrain(replies=["Go for salmon."])
    g, app, _, _ = make_garbis(brain)
    await hear(g, "i haven't had sushi in a while")                # not for him: ignored
    await idle(g)
    await hear(g, "hey garbis, what kind of sushi should i get?")
    await idle(g)
    assert "i haven't had sushi in a while" in brain.asides[-1]
    assert brain.remembered[-1][0] == "hey garbis, what kind of sushi should i get?"   # memory keeps just my words


async def test_a_mention_he_stayed_quiet_on_is_kept():
    brain = FakeBrain(replies=["Six is a lot."])
    g, app, _, _ = make_garbis(brain)                               # FakeBrain.chime is False: stays quiet
    await hear(g, "basically six garbis are running at the same time")
    await idle(g)
    assert brain.chime_asked
    await hear(g, "hey garbis, how many of you were running?")
    await idle(g)
    assert "six garbis are running" in brain.asides[-1]


async def test_his_callout_comes_along_when_i_argue_with_it():
    brain = FakeBrain(replies=["My mistake."])
    g, app, _, _ = make_garbis(brain)
    await g.callout("Storm's closing in. Move.")
    await hear(g, "hey garbis the storm is not closing in")
    await idle(g)
    assert "You (Garbis), out loud: Storm's closing in. Move." in brain.asides[-1]


async def test_no_aside_when_nothing_matches():
    g, app, brain, _ = make_garbis()
    await hear(g, "i haven't had sushi in a while")
    await idle(g)
    await hear(g, "hey garbis tell me a joke")
    await idle(g)
    assert brain.asides[-1] == ""


async def test_forget_everything_forgets_what_he_overheard():
    g, app, brain, _ = make_garbis()
    brain.forget = lambda: None
    await hear(g, "i haven't had sushi in a while")
    await idle(g)
    await hear(g, "hey garbis forget everything")
    await idle(g)
    await hear(g, "hey garbis, what kind of sushi should i get?")
    await idle(g)
    assert brain.asides[-1] == ""


# ---- the prompt ----
class _NoClient:
    pass


def test_the_aside_goes_in_front_and_the_length_reminder_stays():
    b = Brain(Memory(None, 10), "high", client=_NoClient())
    msgs = b.messages("is that true?", "mic", aside="[ASIDE]\n")
    content = msgs[-1]["content"]
    assert content.startswith("[ASIDE]\nis that true?") and content.endswith(config.BRIEF_REMINDER)


# ---- memory ----
def test_memory_keeps_twenty_exchanges():
    assert config.MEMORY_SIZE == 20


def test_memory_drops_old_long_exchanges_past_the_size_limit():
    m = Memory(None, 20, max_chars=1000, keep_chars=500)
    for i in range(3):
        assert m.add(f"q{i}", "x" * 300) is False
    assert m.add("story", "y" * 300) is True                        # 1200+ chars: down to 500
    assert m.chars <= 500 and m.messages[-1]["content"] == "y" * 300


def test_memory_never_drops_the_newest_exchange():
    m = Memory(None, 20, max_chars=100)
    m.add("tell me a long story", "z" * 500)
    assert m.exchanges == 1
