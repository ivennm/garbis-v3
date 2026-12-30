"""Unnatural patterns from the 2026-12-10 logs (locked in mode): parroting, "sir" cut wrong, tacked-on closers,
constant watch repeating itself."""
import pytest

from garbis_server.speech import drop_sir, is_echo, is_filler_closer, overlaps


@pytest.mark.parametrize("text, out", [
    ("Got it, sir.", "Got it."),
    ("Sir, she's mad.", "She's mad."),
    ("I am Garbis. You are sir.", "I am Garbis. You are sir."),   # "sir" is the answer here
    ("Correct. You're sir.", "Correct. You're sir."),               # was "Correct. You're."
    ("You're welcome, sir.", "You're welcome."),
])
def test_drop_sir(text, out):
    assert drop_sir(text) == out


@pytest.mark.parametrize("reply, heard", [
    ("Fine.", "fine."),
    ("Bro said no.", "bro said no."),
    ("Oh, you brought.", "oh you brought."),
    ("Rando?", "this is the rando."),
    ("Got it.", "i think i got it."),
    ("Long-term memory?", "yeah, before you could only remember things in short term, but now you have long term memory."),
    ("Correct.", "correct."),
])
def test_echo(reply, heard):
    assert is_echo(reply, heard)


@pytest.mark.parametrize("reply, heard", [
    ("Blue.", "is it red or blue?"),               # an answer can reuse my words
    ("Hey.", "hey garbis."),                       # greetings
    ("Bye chat.", "say bye chat."),                # asked to say it
    ("Meow.", "you're a cat."),
    ("Leak confirmed.", "yeah we did."),
    ("That's a solid upgrade.", "now you have long term memory."),
    ("Yes, tomorrow is fine.", "is tomorrow fine? is it tomorrow?"),
])
def test_not_echo(reply, heard):
    assert not is_echo(reply, heard)


@pytest.mark.parametrize("text", ["Ask again when you're ready.", "Ready when you are, sir.", "Let me know."])
def test_filler_closer(text):
    assert is_filler_closer(text)


def test_real_sentence_isnt_a_closer():
    assert not is_filler_closer("I don't track screenshots.")


def test_watch_repeat():
    said = ["You're looting like a pro—just don't get caught.", "Storm's shrinking fast."]
    assert overlaps("You're looting like a pro—storm's fading.", said)
    assert overlaps("Sprinting like a pro, huh?", said)
    assert not overlaps("Nice shot, that one's down.", said)


# ---- screen-look routing (2026-12-10 logs: small talk, stories and "what are you talking about?" became looks) ----

import asyncio
import time
from types import SimpleNamespace

from garbis_server import commands, config
from garbis_server.conversation import (asks_about_look, asks_what_he_meant, ends_conversation, look_fits,
                                        wants_screen)
from garbis_server.vad import SpeechEvent

from fakes import FakeBrain, make_garbis

JPEG = b"\xff\xd8fake-jpeg"


async def hear(g, text, source="mic"):
    await g._on_utterance(SpeechEvent("utterance", source, audio=text), time.monotonic())


async def idle(g, timeout=2.0):
    end = time.monotonic() + timeout
    while g.turn is not None:
        assert time.monotonic() < end, "timed out waiting"
        await asyncio.sleep(0.005)
    await asyncio.sleep(0.01)


@pytest.mark.parametrize("text", [
    "garbis do you wake up?", "well, rage-reading garbis is impossible.", "now you go, garbis.",
    "bro, it takes garbis 0.1.", "the storm is not shrinking, garbis.", "garbis, watch out.", "seriously?",
    "thanks, garbis. and i clicked on my jump pad thing, and i landed in the water.",
    "i'm adding another garbis is upgraded. so whenever i talk, he knows it's me.",
    "are you watching?", "what are you talking about?",
])
def test_not_a_look(text):
    assert not look_fits(text)


@pytest.mark.parametrize("text", [
    "do you like this skin?", "do you think it's rare?", "are you sure?",
    "garbis, any help here?", "garbis i need help here.", "who died?", "wow garbis whats that guy doing over there",
    "can you see the panda?", "do you think i should go left?", "should i push them?",
])
def test_a_look(text):
    assert look_fits(text)


@pytest.mark.parametrize("text, look", [
    ("this can't suck. there's a real team coming though.", False),
    ("but this version of garbis is like not even a year home.", False),
    ("this garbis dude is funny.", False),
    ("wait, this isn't fair.", False),
    ("what kind of graphics card is this?", True),
    ("over this one, isn't it?", True),
])
def test_this_only_points_at_the_screen_in_a_question(text, look):
    assert wants_screen(text) is look


@pytest.mark.parametrize("text", ["what are you talking about?", "what are you talking about garbis?",
                                  "a lot. a lot. what? what are you yapping about?", "what do you mean?",
                                  "what are you on about"])
def test_asks_what_he_meant(text):
    assert asks_what_he_meant(text)


@pytest.mark.parametrize("text", ["what was that explosion?", "what are you doing?", "what is that?",
                                  "garbis, what was that?"])
def test_doesnt_ask_what_he_meant(text):
    assert not asks_what_he_meant(text)


@pytest.mark.parametrize("text", ["seriously?", "what are you talking about?", "garbis do you wake up?"])
def test_not_a_follow_up_look(text):
    assert not asks_about_look(text)


@pytest.mark.parametrize("text", ["are you sure?", "where is it?", "do you think it's the left one?"])
def test_still_a_follow_up_look(text):
    assert asks_about_look(text)


@pytest.mark.parametrize("text", ["wow, thank you garbis.", "yeah, thanks garbis", "oh thanks garbis."])
def test_thanks_ends_it(text):
    assert ends_conversation(text)


@pytest.mark.parametrize("text", ["garbis, save your screen shot.", "garbis save his screenshot.",
                                  "lookie, garbis save with screenshot."])
def test_misheard_screenshot_asks(text):
    assert commands.match(text) == "screenshot_save"


async def test_routed_look_that_isnt_about_the_screen_answers():
    brain = FakeBrain(replies=["Every morning, more or less."])
    brain.route_answer = "LOOK"
    g, app, _, voice = make_garbis(brain)
    app.screen = JPEG
    await hear(g, "hey garbis do you wake up?")
    await idle(g)
    assert brain.routed == ["hey garbis do you wake up?"]
    assert brain.images == [None] and voice.spoken == ["Every morning, more or less."]


async def test_what_are_you_talking_about_after_a_callout():
    brain = FakeBrain(replies=["You were flying over the water, that's all."])
    brain.mode = "high"
    brain.route_answer = "LOOK"
    g, app, _, voice = make_garbis(brain)
    app.screen = JPEG
    g.last_talk_at = -1e9
    await g.watch_comment(config.WATCH_COMMENT_PROMPT.replace("{scene}", "gliding over water"), "gliding over water")
    await hear(g, "what are you talking about garbis?")
    await idle(g)
    assert brain.routed == [] and brain.images == [None, None]
    said = brain.replies[0]
    assert f'"{said}"' in brain.contexts[-1] and "gliding over water" in brain.contexts[-1]


async def test_this_drama_we_talked_about_isnt_a_look():
    brain = FakeBrain(replies=["Messy, and it's not done yet."])
    brain.memory = SimpleNamespace(messages=[
        {"role": "user", "content": "any recent updates on the drama?"},
        {"role": "assistant", "content": "She posted a video about it."}])
    g, app, _, _ = make_garbis(brain)
    app.screen = JPEG
    await hear(g, "hey garbis what's your opinion on this drama?")
    await idle(g)
    assert brain.images == [None] and brain.routed == []


async def test_this_skin_after_a_look_still_looks():
    brain = FakeBrain(replies=["It's rare."])
    brain.memory = SimpleNamespace(messages=[
        {"role": "user", "content": "what am i looking at?"},
        {"role": "assistant", "content": "A skin in the item shop."}])
    g, app, _, _ = make_garbis(brain)
    app.screen = JPEG
    await hear(g, "hey garbis is this skin rare?")
    await idle(g)
    assert brain.images == [JPEG]


def test_locked_in_doesnt_call_himself_a_robot_assistant():
    assert "robot assistant" not in config.MODES["high"]["system"]
    assert "robot assistant" not in config.VISION_SYSTEM_LOCKED


async def test_i_see_opener_dropped_but_said_alone():
    from garbis_server.conversation import capped

    async def gen(*xs):
        for x in xs:
            yield x
    assert [s async for s in capped(gen("I see.", "I was mistaken."), 2)] == ["I was mistaken."]
    assert [s async for s in capped(gen("I see."), 2)] == ["I see."]


async def test_a_comment_without_its_opening_sentence_drops_the_leftover():
    # 2026-12-29: "You're not looting -- you're hunting. And you're already on it." -> only "And you're already on it."
    g, *_ = make_garbis(brain=FakeBrain(["You're not just looting—you're hunting.", "And you're already on it."]))
    await g.watch_comment("looting")
    assert g.voice.spoken == []
    g.brain.replies = ["Nice shot.", "And you kept the high ground."]
    await g.watch_comment("a kill")
    assert g.voice.spoken == ["Nice shot.", "And you kept the high ground."]
