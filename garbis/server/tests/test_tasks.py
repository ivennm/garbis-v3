"""Dynamic commands (tasks.py, 2026-12-19), with the sentences from the 12-19 stream logs."""
import asyncio
import time

import pytest

from garbis_server import commands, config, tasks
from garbis_server.reminders import Reminders
from garbis_server.tasks import Task, Tasks, back_name, from_parsed, name_matches, phrase_in
from garbis_server.vad import SpeechEvent
from garbis_server.voices import Who
from fakes import make_garbis

DOG = {"trigger": "phrase", "phrase": "what the dog doing", "person": "", "seconds": 0, "say": "woof woof", "do": "",
       "repeat": True}
KRISTI = {"trigger": "person", "phrase": "", "person": "Kristi", "seconds": 0, "say": "",
          "do": "tell Kristi that I'm going to pee", "repeat": False}


@pytest.mark.parametrize("text, want", [
    ("hey garbis, every time you hear this phrase, what the dog doing? say wolf wolf.", "task_set"),
    ("hey garbis, tell kristi i'm gonna pee when you hear her voice.", "task_set"),
    ("garbis, when kristika is back, tell her I'm in the bathroom", "task_set"),
    ("garbis every time someone says gg roast them", "task_set"),
    ("garbis, in 5 seconds say something funny", "task_set"),
    ("garbis what are your commands", "task_list"),
    ("garbis stop the woof woof one", "task_cancel"),
    ("garbis clear all your commands", "task_cancel"),
    ("garbis when you hear me laugh what do you think", None),
    ("garbis did you hear what she said when i told you", None),
    ("garbis what did you say when i died", None),
    ("garbis what are the chat commands", None),
    ("hey garbis how are you", None),
    ("garbis, in 5 minutes remind me to drink water", "remind_set"),     # reminders.py, not this
])
def test_spotting(text, want):
    assert commands.match(text) == want


@pytest.mark.parametrize("heard, want", [
    ("okay, i'm going to test this out now. what's a dog doing?", True),     # whisper, 12-19 23:51
    ("what the dog doing?", True),
    ("what is the dog doing", True),
    ("the dog is sleeping", False),
    ("what are you doing", False),
])
def test_phrase_in(heard, want):
    assert phrase_in("what the dog doing", heard) is want


def test_one_word_phrases_are_exact():
    assert phrase_in("gg", "gg ez") and not phrase_in("gg", "egg")


@pytest.mark.parametrize("name, want", [("Kristi", True), ("Christy", True), ("kristika", True), ("Kristy", True),
                                        ("chris", False), ("Ivan", False), ("kristen", False)])
def test_name_matches(name, want):
    assert name_matches("kristi", name) is want


def test_back_name():
    assert name_matches("kristi", back_name("hey garbis, kristi's back."))
    assert back_name("i'm back") is None and back_name("we're back") is None


def test_from_parsed():
    kind, t = from_parsed(DOG, "said")
    assert kind == "task" and (t.trigger, t.phrase, t.say, t.repeat) == ("phrase", "what the dog doing", "woof woof", True)
    kind, t = from_parsed(KRISTI, "said")
    assert (t.trigger, t.person, t.do, t.repeat) == ("person", "kristi", "tell Kristi that I'm going to pee", False)
    assert from_parsed({"trigger": "time", "seconds": 5, "do": "say something funny"}, "x") == \
        ("timed", (5.0, "", "say something funny"))
    assert from_parsed({"trigger": "phrase", "phrase": "", "say": "hi"}, "x") is None      # nothing to listen for
    assert from_parsed({"trigger": "person", "person": "someone", "say": "hi"}, "x") is None
    assert from_parsed({"trigger": "phrase", "phrase": "gg"}, "x") is None                  # nothing to do
    assert from_parsed("nonsense", "x") is None


def test_exact_words_come_from_my_sentence():
    said = "hey garbis, every time you hear what the dog doing, say woof woof."
    _, t = from_parsed(dict(DOG, say="woof wo's"), said)          # what qwen3:4b gave back, 2026-12-20
    assert t.say == "woof woof"
    _, t = from_parsed(dict(DOG, say="bark"), "say bark when you hear what the dog doing")
    assert t.say == "bark"
    said = "hey garbis, whenever you hear anyone say what the dog doing, reply with woof woof."   # 00:11:59
    _, t = from_parsed(dict(DOG, say="woof wo"), said)
    assert t.say == "woof woof"


def test_confirm_line():
    assert tasks.confirm_line(from_parsed(DOG, "")[1]) == 'Got it. Every time I hear "what the dog doing", I\'ll say "woof woof".'
    assert tasks.confirm_line(from_parsed(KRISTI, "")[1]) == "Got it. When Kristi talks, I'll tell Kristi that you're going to pee."


def test_parse_reply():
    assert tasks.parse_reply('Sure: {"trigger": "phrase"} ok') == {"trigger": "phrase"}
    assert tasks.parse_reply("no json here") is None


def test_store_cancel_by_words_and_persist(tmp_path):
    path = tmp_path / "t.json"
    t = Tasks(path)
    t.add(from_parsed(DOG, "")[1])
    t.add(from_parsed({"trigger": "phrase", "phrase": "gg", "say": "ez"}, "")[1])
    assert len(t.items) == 2
    again = Tasks(path)
    again.load()
    assert [x.phrase for x in again.items] == ["what the dog doing", "gg"]
    gone = again.cancel("garbis stop the woof woof one")
    assert [x.say for x in gone] == ["woof woof"]
    assert len(again.cancel("garbis clear all your commands")) == 1 and again.items == []


def test_saved_mangled_words_heal_on_load(tmp_path):
    path = tmp_path / "t.json"
    t = Tasks(path)
    t.add(Task("phrase", phrase="what the dog doing", say="woof wo",
               said="hey garbis, whenever you hear anyone say what the dog doing, reply with woof woof."))
    again = Tasks(path)
    again.load()
    assert again.items[0].say == "woof woof"


def test_same_trigger_replaces():
    t = Tasks()
    t.add(from_parsed(DOG, "")[1])
    t.add(from_parsed(dict(DOG, say="bark bark"), "")[1])
    assert [x.say for x in t.items] == ["bark bark"]


def test_once_goes_away_and_cooldown():
    t = Tasks()
    once = from_parsed(dict(DOG, repeat=False), "")[1]
    t.add(once)
    hit = t.match("what the dog doing")
    t.fired(hit[0])
    assert t.items == []
    every = from_parsed(DOG, "")[1]
    t.add(every)
    t.fired(t.match("what the dog doing")[0])
    assert t.match("what the dog doing") is None              # said twice in a row: once
    every.last_fired -= config.TASK_PHRASE_COOLDOWN_S + 1
    assert t.match("what the dog doing")


# ---- in the conversation ----
async def hear(g, text, source="mic", who=None):
    await g._on_utterance(SpeechEvent("utterance", source, audio=text), time.monotonic(), who=who) if who else \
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


async def test_woof_woof():
    g, app, brain, voice = make_garbis()
    brain.task_parse = DOG
    await hear(g, "hey garbis, every time you hear this phrase, what the dog doing? say wolf wolf.")
    await idle(g)
    assert brain.task_instructions == ["every time you hear this phrase, what the dog doing? say wolf wolf."]
    assert voice.spoken[-1] == 'Got it. Every time I hear "what the dog doing", I\'ll say "wolf wolf".'  # my words, as whisper wrote them

    await hear(g, "okay, i'm going to test this out now. what's a dog doing?")       # no "garbis", whisper's spelling
    await idle(g)
    assert voice.spoken[-1] == "wolf wolf"
    assert app.heard()[-1] == ("okay, i'm going to test this out now. what's a dog doing?", "command (phrase)")
    assert brain.texts == []                       # not answered, not routed to a screen look

    await hear(g, "what the dog doing", "desktop")                     # a friend on the call, right after: cooldown
    await idle(g)
    assert voice.spoken.count("wolf wolf") == 1


async def test_a_new_line_every_time():
    g, app, brain, voice = make_garbis(brain=None)
    brain.task_parse = {"trigger": "phrase", "phrase": "gg", "say": "", "do": "say something funny", "repeat": True}
    await hear(g, "garbis every time someone says gg say something funny")
    await idle(g)
    brain.replies = ["A funny line."]
    await hear(g, "gg")                            # (desktop is muted for a moment after he talks: his own echo)
    await idle(g)
    assert voice.spoken[-1] == "A funny line."
    assert 'say something funny' in brain.texts[-1] and '"gg"' in brain.texts[-1]
    assert brain.remembered == []                  # like a callout: not remembered


async def test_kristi_by_voice_or_when_im_told_shes_back():
    g, app, brain, voice = make_garbis()
    brain.task_parse = KRISTI
    await hear(g, "hey garbis, tell kristi i'm gonna pee when you hear her voice.")
    await idle(g)
    assert "I don't know Kristi's voice yet" in voice.spoken[-1]
    brain.replies = ["Kristi, he went to pee."]
    await hear(g, "hey garbis, kristi's back.")
    await idle(g)
    assert voice.spoken[-1] == "Kristi, he went to pee."
    assert "Kristi is back" in brain.texts[-1]
    assert g.tasks.items == []                     # once


async def test_not_an_order_after_all_he_just_answers():
    g, app, brain, voice = make_garbis()
    brain.task_parse = None
    brain.replies = ["An answer."]
    await hear(g, "garbis every time you hear a car say what it is")
    await idle(g)
    assert voice.spoken[-1] == "An answer."
    assert g.tasks.items == []


async def test_timed_say_something_funny():
    g, app, brain, voice = make_garbis()
    now = [1000.0]
    g.reminders = Reminders(clock=lambda: now[0])
    brain.task_parse = {"trigger": "time", "seconds": 5, "say": "", "do": "say something funny", "repeat": False}
    await hear(g, "garbis, in 5 seconds say something funny")
    await idle(g)
    assert voice.spoken[-1] == "Okay, in 5 seconds."
    assert [r.do for r in g.reminders.items] == ["say something funny"]
    brain.replies = ["Ha."]
    task = asyncio.ensure_future(g.reminders.run(g.remind, act=g.do_timed, free=lambda: g.turn is None,
                                                 quiet=lambda: True, has_app=lambda: True, poll=0.01))
    now[0] += 6
    await until(lambda: "Ha." in voice.spoken)
    assert "the time I gave you is up" in brain.texts[-1]
    task.cancel()


async def test_remind_me_to_do_something_is_done_not_read_out():
    g, app, brain, voice = make_garbis()
    g.reminders = Reminders(clock=lambda: 1000.0)
    await hear(g, "hey garbis in five seconds remind me to do say something funny. go.")     # 12-19 23:43
    await idle(g)
    assert voice.spoken[-1] == "Okay, in 5 seconds."
    assert [(r.text, r.do) for r in g.reminders.items] == [("", "say something funny")]


async def test_friends_cant_set_or_stop_them():
    g, app, brain, voice = make_garbis()
    brain.task_parse = DOG
    await hear(g, "hey garbis every time you hear what the dog doing say woof woof", "desktop")
    await idle(g)
    assert brain.task_instructions == [] and g.tasks.items == []


async def test_list_and_stop_by_voice():
    g, app, brain, voice = make_garbis()
    g.tasks.add(from_parsed(DOG, "")[1])
    await hear(g, "garbis what are your commands")
    await idle(g)
    assert voice.spoken[-1] == 'One command: "what the dog doing": "woof woof".'
    await hear(g, "garbis stop the woof woof one")
    await idle(g)
    assert voice.spoken[-1] == 'Stopped: "what the dog doing": "woof woof".'
    assert g.tasks.items == []


async def test_stop_that_thing_with_no_commands_isnt_one():
    assert commands.match("garbis stop that thing") == "task_cancel"
    g, app, brain, voice = make_garbis()
    await hear(g, "garbis stop that thing")
    await idle(g)
    assert app.heard()[-1][1] != "command"


async def test_his_own_bro_doesnt_set_it_off_again():
    g, app, brain, voice = make_garbis()
    g.tasks.add(from_parsed({"trigger": "phrase", "phrase": "bro", "say": "bro", "repeat": True}, "")[1])
    await hear(g, "yo bro")
    await idle(g)
    g.tasks.items[0].last_fired -= 60                  # past the cooldown, but he just said "bro"
    await hear(g, "bro")
    await idle(g)
    assert voice.spoken.count("bro") == 1


def test_descriptions_and_messages_are_done_not_repeated():
    assert from_parsed({"trigger": "time", "seconds": 5, "say": "something funny"}, "in 5 seconds say something funny") \
        == ("timed", (5.0, "", "say something funny"))
    _, t = from_parsed({"trigger": "person", "person": "Kristika", "say": "I went to get food"},
                       "when kristika is back, tell her I went to get food")
    assert (t.say, t.do) == ("", 'tell Kristika: "I went to get food"')
