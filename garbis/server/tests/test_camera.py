"""camera.py (2026-12-28): my face over time, sleepy comments, "how do I look?", through the fake OBS."""
import asyncio
import time

import pytest

from garbis_server import config
from garbis_server.camera import Camera, Face, Mood, asks
from garbis_server.commands import match
from garbis_server.voices import Who
from garbis_server.watch import Watcher

from test_conversation import hear, idle
from test_obs import rig  # noqa: F401  (fixture)

AWAKE = Face(eyes=0.30)
SHUT = Face(eyes=0.05)
YAWN = Face(eyes=0.15, jaw=0.8)


def feed(mood, face, seconds, start, **kw):
    """One look a second; returns (events, the time after)."""
    got = [mood.add(start + i, face, **kw) for i in range(int(seconds))]
    return [e for e in got if e], start + int(seconds)


def used_to_me():
    mood = Mood()
    events, t = feed(mood, AWAKE, 200, 1000.0)
    assert events == [] and mood.now == ""
    return mood, t


# ---- faces over time ----

def test_eyes_shut_is_asleep_once_until_they_open():
    mood, t = used_to_me()
    events, t = feed(mood, SHUT, 30, t)
    assert events == ["asleep"] and mood.now == "eyes shut"
    _, t = feed(mood, AWAKE, 5, t)
    assert feed(mood, SHUT, 10, t)[0] == ["asleep"]


def test_blinks_are_nothing():
    mood, t = used_to_me()
    for _ in range(40):
        for face, n in ((SHUT, 1), (AWAKE, 3)):
            events, t = feed(mood, face, n, t)
            assert events == []


def test_looking_down_at_the_keyboard_is_not_sleep():
    mood, t = used_to_me()
    assert feed(mood, Face(eyes=0.05, down=30), 60, t)[0] == []


def test_a_camera_above_me_is_not_looking_down():
    mood = Mood()
    _, t = feed(mood, Face(eyes=0.3, down=20), 300, 1000.0)
    assert feed(mood, Face(eyes=0.05, down=22), 10, t)[0] == ["asleep"]


def test_one_yawn_then_sleepy_on_the_second():
    mood, t = used_to_me()
    events, t = feed(mood, YAWN, 5, t)
    assert events == ["yawn"]
    _, t = feed(mood, AWAKE, 60, t)
    events, t = feed(mood, YAWN, 5, t)
    assert events == ["sleepy"]


def test_talking_shouting_and_laughing_are_not_yawns():
    mood, t = used_to_me()
    assert feed(mood, YAWN, 10, t, talking=True)[0] == []
    mood, t = used_to_me()
    assert feed(mood, Face(eyes=0.1, jaw=0.8, smile=0.9), 10, t)[0] == ["laughing"]     # squeezed shut: not asleep


def test_heavy_eyes_count_against_my_own_normal():
    mood, t = used_to_me()
    events, t = feed(mood, Face(eyes=0.19), 120, t)
    assert events == ["sleepy"] and mood.now == "sleepy"
    narrow = Mood()                                           # my eyes are always like that
    assert feed(narrow, Face(eyes=0.19), 600, 1000.0)[0] == []


def test_low_brows_are_a_frown_only_when_lower_than_usual():
    mood, t = used_to_me()
    assert feed(mood, Face(eyes=0.3, brows=0.6), 40, t)[0] == ["frowning"]
    calm = Mood()
    assert feed(calm, Face(eyes=0.3, brows=0.6), 600, 1000.0)[0] == []


def test_nothing_lasts_through_a_gap():
    mood, t = used_to_me()
    _, t = feed(mood, SHUT, 3, t)
    assert feed(mood, None, 60, t)[0] == []
    assert feed(mood, SHUT, 3, t + 60)[0] == []


# ---- what I say ----

@pytest.mark.parametrize("text, kind", [
    ("Garbis, watch my camera.", "switch:camera:on"),
    ("garbis watch me", "switch:camera:on"),
    ("Garbis, start watching my webcam please", "switch:camera:on"),
    ("garbis keep an eye on me", "switch:camera:on"),
    ("garbis, stop watching me", "switch:camera:off"),
    ("Garbis, don't look at my camera", "switch:camera:off"),
    ("garbis camera watch off", "switch:camera:off"),
    ("garbis watch me beat this guy", None),
    ("garbis were you watching me", None),
    ("garbis turn off my camera", None),
    ("garbis constant watch on", "switch:constant_watch:on"),
])
def test_switch_phrases(text, kind):
    assert match(text) == kind


@pytest.mark.parametrize("text, want", [
    ("Garbis, how do I look?", True),
    ("garbis do i look tired", True),
    ("Garbis, can you see me?", True),
    ("Garbis, what am I doing on camera right now?", True),
    ("garbis what am i holding", True),
    ("garbis look at my camera", True),
    ("Garbis, how do I look up my order?", False),
    ("garbis do i look for the key in the basement first or later", False),
    ("garbis what camera should i buy", False),
    ("garbis can you see me winning this", False),
])
def test_asks(text, want):
    assert asks(text) is want


def test_what_am_i_doing_is_the_game_in_a_match():
    assert asks("garbis what am I doing?") and not asks("garbis what am I doing?", in_game=True)
    assert asks("garbis what am I doing on camera?", in_game=True)


# ---- the whole way, through OBS ----

class Reader:
    def __init__(self):
        self.face, self.there = AWAKE, True

    def load(self):
        return self.there

    def read(self, jpeg):
        assert jpeg == b"a jpeg"
        return self.face


@pytest.fixture
async def cam(rig, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "OBS_CAMERA", "")
    monkeypatch.setattr(config, "CAMERA_WAIT_S", 0.3)
    monkeypatch.setattr(config, "CAMERA_CHECK_S", 0)
    monkeypatch.setattr(config, "CAMERA_LOOK_WAIT_S", 0.3)
    fake, obs, g, app, brain, voice = rig
    w = Watcher(g, has_app=lambda: True)
    g.last_turn_end = -1e9
    g.voices.squad = lambda: []
    g.camera = Camera(obs, g, w, has_app=lambda: True, reader=Reader())
    g.switches["camera"] = True
    return fake, g, app, brain, voice, g.camera


async def test_he_takes_the_webcam_not_the_capture_card(cam):
    fake, *_, c = cam
    await c.look()
    assert fake.shots[0]["sourceName"] == "webcam"


async def test_sleepy_gets_a_comment_with_a_cooldown_and_is_not_remembered(cam):
    fake, g, app, brain, voice, c = cam
    c.happened("sleepy")
    await idle(g)
    assert len(voice.spoken) == 2 and config.CAMERA_SCENES["sleepy"] in brain.texts[0]
    assert brain.remembered == []
    c.happened("sleepy")
    c.happened("yawn")
    c.happened("laughing")                                    # too soon after the last one
    await idle(g)
    assert len(brain.texts) == 1


async def test_quiet_holds_with_only_the_camera_on(cam):
    fake, g, app, brain, voice, c = cam
    await hear(g, "garbis quiet")
    await idle(g)
    assert voice.spoken == [config.WATCH_QUIET_LINES["low"]]
    c.happened("asleep")
    await idle(g)
    assert brain.texts == []


async def test_never_over_me(cam):
    fake, g, app, brain, voice, c = cam
    g.mic_speaking = True
    c.happened("sleepy")
    await idle(g)
    assert brain.texts == []


async def test_camera_not_in_the_scene_sees_nothing(cam):
    fake, g, app, brain, voice, c = cam
    fake.cam_shown = False
    c.reader.face = SHUT
    await c.look()
    assert fake.shots == [] and c.mood.last_at < 0
    await hear(g, "garbis how do i look?")
    await idle(g)
    assert voice.spoken == [config.CAMERA_CANT_SEE_LINES["low"]]


async def test_how_do_i_look(cam):
    fake, g, app, brain, voice, c = cam
    brain.scenes = ["The person is wearing a red hoodie."]
    c.reader.face = Face(eyes=0.3, smile=0.9)
    await hear(g, "garbis how do i look?")
    await idle(g)
    assert app.heard()[-1] == ("garbis how do i look?", "camera")
    assert "red hoodie; my face: smiling" in brain.contexts[-1] and brain.images[-1] is None


async def test_how_do_i_look_without_room_for_the_vision_model(cam):
    fake, g, app, brain, voice, c = cam
    brain.fits = False
    await hear(g, "garbis how do i look?")
    await idle(g)
    assert brain.scene_images == [] and "my face: calm" in brain.contexts[-1]


async def test_switch_off_he_says_so_or_answers_like_always(cam):
    fake, g, app, brain, voice, c = cam
    g.switches["camera"] = False
    await hear(g, "garbis can you see me?")
    await idle(g)
    assert voice.spoken == [config.CAMERA_OFF_LINES["low"]] and fake.shots == []
    await hear(g, "garbis how do i look?")
    await idle(g)
    assert brain.texts and fake.shots == []


async def test_on_by_voice_says_if_he_can_see_me(cam):
    fake, g, app, brain, voice, c = cam
    g.switches["camera"] = False
    fake.cam_shown = False
    await hear(g, "garbis watch my camera")
    await idle(g)
    fake.cam_shown = True
    await hear(g, "garbis watch my camera")
    await idle(g)
    assert voice.spoken == [config.CAMERA_ON_BLIND_LINES["low"], config.SWITCH_LINES[("camera", True)]["low"]]
    assert g.switches["camera"]


async def test_only_i_can_ask_or_switch_it(cam):
    fake, g, app, brain, voice, c = cam
    for text in ("garbis stop watching me", "garbis how do i look?"):
        g.voices.who[text] = Who("", 0.0, 0.05, 2.0)
        await hear(g, text)
        await idle(g)
    assert g.switches["camera"] and fake.shots == []


async def test_the_loop_only_looks_while_the_switch_is_on(cam, monkeypatch):
    fake, g, app, brain, voice, c = cam
    monkeypatch.setattr(config, "CAMERA_EVERY_S", 0.01)
    g.switches["camera"] = False
    task = asyncio.create_task(c.run())
    await asyncio.sleep(0.1)
    assert fake.shots == []
    g.switches["camera"] = True
    end = time.monotonic() + 2
    while not fake.shots and time.monotonic() < end:
        await asyncio.sleep(0.01)
    task.cancel()
    assert fake.shots
