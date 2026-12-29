"""Stackable modes (2026-12-10, BIG_UPDATE_PLAN.md §1): constant watch and chatty, on top of the brain mode."""
import asyncio
import time

import pytest

from garbis_server import config
from garbis_server.commands import match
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
    await until(lambda: g.turn is None and not g._tasks)
    await asyncio.sleep(0.01)


@pytest.mark.parametrize("text, kind", [
    ("garbis constant watch on", "switch:constant_watch:on"),
    ("hey garbis, turn off constant watch", "switch:constant_watch:off"),
    ("garbis chatty mode", "switch:chatty:on"),
    ("garbis turn on chatty mode", "switch:chatty:on"),
    ("garbis stop chatty mode", "switch:chatty:off"),
    ("garbis turn off chat commands", "chat_off"),          # still the chat switch
    ("garbis you're chatty today", None),                   # not a switch
    ("garbis constant watch", None),                        # on or off?
])
def test_switch_phrases(text, kind):
    assert match(text) == kind


def test_switches_start_off_or_from_saved_state():
    g, *_ = make_garbis()
    assert g.switches == {"constant_watch": False, "chatty": False, "camera": False}
    g2, *_ = make_garbis(switches={"chatty": True, "unknown": True})
    assert g2.switches == {"constant_watch": False, "chatty": True, "camera": False}


def test_welcome_carries_the_switches():
    brain = FakeBrain()
    brain.mode = "high"                                       # constant watch is a locked in thing
    g, *_ = make_garbis(brain, switches={"constant_watch": True})
    assert g.welcome()["switches"] == {"constant_watch": True, "chatty": False, "camera": False,
                                        "chatty_auto": False}


def test_watch_saved_in_regular_mode_starts_off():
    g, *_ = make_garbis(switches={"constant_watch": True})
    assert not g.switches["constant_watch"]


async def test_app_button_flips_a_switch_and_every_app_hears_it():
    saved = []
    g, app, brain, voice = make_garbis(on_switches_changed=lambda: saved.append(dict(g.switches)))
    g.on_message({"type": "set_switch", "name": "constant_watch", "on": True})
    g.on_message({"type": "set_switch", "name": "chatty", "on": True})
    assert app.of("switches")[-1] == {"type": "switches", "constant_watch": True, "chatty": True,
                                      "camera": False, "chatty_auto": False}
    assert saved[-1] == {"constant_watch": True, "chatty": True, "camera": False}
    assert voice.spoken == []                                 # buttons are silent
    g.on_message({"type": "set_switch", "name": "nope", "on": True})
    assert "nope" not in g.switches


async def test_switches_stack():
    g, app, *_ = make_garbis()
    g.set_switch("constant_watch", True)
    g.set_switch("chatty", True)
    g.set_switch("constant_watch", False)
    assert g.switches == {"constant_watch": False, "chatty": True, "camera": False}


async def test_by_voice_he_says_so():
    g, app, brain, voice = make_garbis()
    await hear(g, "garbis constant watch on")
    await idle(g)
    assert g.switches["constant_watch"]
    # constant watch runs in locked in (2026-12-10): he locks in first, then says it in the locked in voice
    assert voice.spoken == [config.SWITCHING_LINES["high"], config.SWITCH_LINES[("constant_watch", True)]["high"]]
    assert brain.switched == ["high"]
    assert app.heard() == [("garbis constant watch on", "command")]


async def test_voice_needs_garbis_and_the_mic():
    g, app, brain, voice = make_garbis()
    await hear(g, "turn on chatty mode")                      # no "garbis"
    await hear(g, "garbis turn on chatty mode", "desktop")   # a guest
    await idle(g)
    assert not g.switches["chatty"]


async def test_only_my_voice_flips_them():
    voices = FakeVoices()
    voices.who["garbis chatty mode on"] = Who("", 0.0, 0.05, 2.0)
    g, app, brain, voice = make_garbis(voices=voices)
    await hear(g, "garbis chatty mode on")
    await idle(g)
    assert not g.switches["chatty"] and voice.spoken == [config.NOT_OWNER_LINES["low"]]


async def test_garbis_turns_chatty_on_silently_but_not_right_after_i_did():
    g, app, brain, voice = make_garbis()
    assert g.set_switch("chatty", True, by="auto")
    assert g.chatty_auto and app.of("switches")[-1]["chatty_auto"] is True
    assert voice.spoken == []
    g.set_switch("chatty", False, by="app")                   # I turned it off
    assert not g.chatty_auto
    assert not g.set_switch("chatty", True, by="auto")        # he holds off for a while
    assert not g.switches["chatty"]
    g.chatty_manual_at -= config.CHATTY_MANUAL_HOLD_S
    assert g.set_switch("chatty", True, by="auto") and g.switches["chatty"]
