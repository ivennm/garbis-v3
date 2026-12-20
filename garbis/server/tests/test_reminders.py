"""Timed reminders (reminders.py, 2026-12-19)."""
import asyncio
import datetime as dt
import time

import pytest

from garbis_server import commands, config
from garbis_server.reminders import Reminder, Reminders, parse, spoken, when_words
from garbis_server.vad import SpeechEvent
from fakes import make_garbis

NOW = dt.datetime(2026, 12, 19, 21, 0, 0).timestamp()      # 9 PM local


@pytest.mark.parametrize("text, seconds, task", [
    ("Hey Garbis, in 5 minutes remind me to drink water.", 300, "drink water"),
    ("Garbis, remind me in 10 minutes to check my oven.", 600, "check your oven"),
    ("Garbis remind me to stretch in 30 seconds.", 30, "stretch"),
    ("Garbis, in an hour remind me that I am live.", 3600, "that you are live"),
    ("Garbis, remind me in half an hour to eat.", 1800, "eat"),
    ("Garbis, in a few minutes remind me to grab my charger.", 180, "grab your charger"),
    ("Garbis, remind me in 2 hours to go to bed.", 7200, "go to bed"),
    ("Garbis, set a reminder for 15 minutes to switch games.", 900, "switch games"),
    ("Garbis, in five minutes, remind me to text Christy.", 300, "text christy"),
    ("Garbis, remind me in 5 to drink.", 300, "drink"),
    ("Garbis, in 1 and a half minutes remind me.", 90, ""),
    ("Garbis, in 5 minutes remind me to clip that.", 300, "clip that"),
])
def test_parse_durations(text, seconds, task):
    kind, due, got = parse(text, now=NOW)
    assert kind == "remind_set"
    assert due == pytest.approx(NOW + seconds)
    assert got.removeprefix("that ") == task.removeprefix("that ")


@pytest.mark.parametrize("text, hour, minute", [
    ("Garbis, remind me at 10 pm to stop streaming.", 22, 0),
    ("Garbis, remind me at 10:30 PM to stop streaming.", 22, 30),
    ("Garbis, remind me at 9:15 to stop streaming.", 21, 15),       # the next 9:15: tonight
    ("Garbis, remind me at 8 to stop streaming.", 8, 0),            # 8 PM has passed: 8 AM tomorrow
    ("Garbis, remind me at 10.30 p.m. to stop streaming.", 22, 30),
])
def test_parse_clock_times(text, hour, minute):
    kind, due, task = parse(text, now=NOW)
    t = dt.datetime.fromtimestamp(due)
    assert (kind, t.hour, t.minute, task) == ("remind_set", hour, minute, "stop streaming")
    assert NOW < due <= NOW + 24 * 3600


def test_no_time_asks_when():
    assert parse("Garbis, remind me to call mom.", now=NOW) == ("remind_set", None, "call mom")


def test_at_10_people_is_not_pm():
    kind, due, task = parse("Garbis, remind me to wave at 10 people in 5 minutes", now=NOW)
    assert due == pytest.approx(NOW + 300)


@pytest.mark.parametrize("text, want", [
    ("Garbis, what are my reminders?", ("remind_list",)),
    ("Garbis, do I have any reminders?", ("remind_list",)),
    ("Garbis, list my reminders.", ("remind_list",)),
    ("Garbis, cancel that reminder.", ("remind_cancel", False)),
    ("Garbis, cancel all my reminders.", ("remind_cancel", True)),
    ("Garbis, delete the reminder.", ("remind_cancel", False)),
])
def test_parse_list_and_cancel(text, want):
    assert parse(text, now=NOW) == want


@pytest.mark.parametrize("text", [
    "hey garbis how are you", "garbis, do you remember what I said", "garbis, in 5 minutes the zone closes",
    "that reminds me of something", "garbis, what time is it", "garbis clip that",
])
def test_not_reminders(text):
    assert parse(text, now=NOW) is None


def test_match_puts_reminders_first():
    assert commands.match("Garbis, in 5 minutes remind me to clip that.") == "remind_set"
    assert commands.match("garbis clip that") == "clip"


@pytest.mark.parametrize("seconds, want", [
    (30, "in 30 seconds"), (60, "in a minute"), (300, "in 5 minutes"), (3600, "in an hour"),
    (3600 + 600, "in an hour and 10 minutes"), (7200, "in 2 hours"),
])
def test_when_words(seconds, want):
    assert when_words(NOW + seconds, NOW) == want


def test_when_words_far_away_uses_the_clock():
    assert when_words(NOW + 5 * 3600, NOW) == "at 2 AM tomorrow"


def test_spoken():
    assert spoken(Reminder(0, "drink water")) == "Reminder: drink water."
    assert spoken(Reminder(0, "")) == "Reminder!"


def test_add_cancel_and_summary(tmp_path):
    clock = [NOW]
    r = Reminders(tmp_path / "r.json", clock=lambda: clock[0])
    assert r.summary() == "No reminders."
    r.add(NOW + 600, "eat")
    clock[0] += 1
    r.add(NOW + 300, "drink water")
    assert [x.text for x in r.items] == ["drink water", "eat"]          # soonest first
    assert r.summary() == "2 reminders: drink water in 5 minutes, and eat in 10 minutes."
    assert [x.text for x in r.cancel()] == ["drink water"]            # the last one set
    assert len(r.cancel(everything=True)) == 1 and r.items == []


def test_saved_and_loaded(tmp_path, monkeypatch):
    path = tmp_path / "r.json"
    first = Reminders(path, clock=lambda: NOW)
    first.add(NOW + 300, "drink water")
    first.add(NOW - 7200, "too old")                                   # never added like this, but on disk
    later = Reminders(path, clock=lambda: NOW + 400)                    # the server was off when it came due
    later.load()
    assert [x.text for x in later.items] == ["drink water"]             # 100 s late: still said; 2 h late: dropped


def test_max_reminders(monkeypatch):
    monkeypatch.setattr(config, "REMINDER_MAX", 2)
    r = Reminders()
    assert r.add(NOW + 1, "a") and r.add(NOW + 2, "b")
    assert r.add(NOW + 3, "c") is None


async def until(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out waiting")
        await asyncio.sleep(0.005)


async def test_run_says_it_when_due_and_free():
    clock = [NOW]
    r = Reminders(clock=lambda: clock[0])
    said, state = [], {"free": False, "app": True}

    async def say(line):
        said.append(line)
    task = asyncio.ensure_future(r.run(say, free=lambda: state["free"], quiet=lambda: False,
                                       has_app=lambda: state["app"], poll=0.01))
    r.add(NOW + 60, "drink water")
    await asyncio.sleep(0.05)
    assert said == []                         # not due yet
    clock[0] += 61
    await asyncio.sleep(0.05)
    assert said == []                         # due, but I'm talking
    state["free"] = True
    await until(lambda: said == ["Reminder: drink water."])
    assert r.items == []
    task.cancel()


async def test_run_stops_waiting_for_a_gap_after_a_while(monkeypatch):
    monkeypatch.setattr(config, "REMINDER_WAIT_S", 0.05)
    r = Reminders(clock=lambda: NOW)
    said = []

    async def say(line):
        said.append(line)
    r.add(NOW - 1, "eat")
    task = asyncio.ensure_future(r.run(say, free=lambda: False, quiet=lambda: True, has_app=lambda: True,
                                       poll=0.01))
    await until(lambda: said == ["Reminder: eat."])
    task.cancel()


async def test_run_waits_for_an_app():
    r = Reminders(clock=lambda: NOW)
    said, app = [], [False]

    async def say(line):
        said.append(line)
    r.add(NOW - 1, "eat")
    task = asyncio.ensure_future(r.run(say, free=lambda: True, quiet=lambda: True, has_app=lambda: app[0],
                                       poll=0.01))
    await asyncio.sleep(0.05)
    assert said == []
    app[0] = True
    await until(lambda: said == ["Reminder: eat."])
    task.cancel()


async def hear(g, text, source="mic"):
    await g._on_utterance(SpeechEvent("utterance", source, audio=text), time.monotonic())


async def idle(g):
    await until(lambda: g.turn is None)
    await asyncio.sleep(0.01)


async def test_set_by_voice_and_said_later():
    g, app, brain, voice = make_garbis()
    clock = [NOW]
    g.reminders = Reminders(clock=lambda: clock[0])
    await hear(g, "hey garbis in 5 minutes remind me to drink water")
    await idle(g)
    assert app.heard() == [("hey garbis in 5 minutes remind me to drink water", "command")]
    assert voice.spoken[-1] == "Okay, I'll remind you in 5 minutes."
    assert brain.remembered == []                                 # a command, not a chat turn

    task = asyncio.ensure_future(g.reminders.run(
        g.remind, free=lambda: g.turn is None, quiet=lambda: g.turn is None, has_app=lambda: True, poll=0.01))
    clock[0] += 301
    await until(lambda: "Reminder: drink water." in voice.spoken)
    task.cancel()


async def test_without_garbis_or_from_the_call_it_isnt_a_command():
    g, app, brain, voice = make_garbis()
    g.reminders = Reminders(clock=lambda: NOW)
    await hear(g, "in 5 minutes remind me to drink water")
    await hear(g, "hey garbis in 5 minutes remind me to drink water", "desktop")
    await idle(g)
    assert g.reminders.items == []


async def test_list_and_cancel_by_voice():
    g, app, brain, voice = make_garbis()
    g.reminders = Reminders(clock=lambda: NOW)
    g.reminders.add(NOW + 300, "drink water")
    await hear(g, "hey garbis what are my reminders")
    await idle(g)
    assert voice.spoken[-1] == "One reminder: drink water in 5 minutes."
    await hear(g, "hey garbis cancel that reminder")
    await idle(g)
    assert voice.spoken[-1] == "Cancelled the reminder to drink water."
    assert g.reminders.items == []


async def test_no_time_he_asks_when():
    g, app, brain, voice = make_garbis()
    g.reminders = Reminders(clock=lambda: NOW)
    await hear(g, "hey garbis remind me to call mom")
    await idle(g)
    assert voice.spoken[-1] == config.REMINDER_WHEN_LINE
    assert g.reminders.items == []
