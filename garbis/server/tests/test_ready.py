"""ready.py: the talking model is loaded before anyone needs it, and "I'm online" means it is (2026-12-28: the app
connected while the 3060 PC was booting, the only load tried failed, and the first reply took 17 s)."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from garbis_server import config
from garbis_server.ready import Ready

from fakes import make_garbis
from test_brain import FakeOllama, brain as real_brain, low_model
from test_conversation import hear, idle, until

ONLINE = config.ONLINE_LINES["low"]


def app_on(name="pc"):
    return SimpleNamespace(device_name=name)


def make(up=True, loaded=False):
    g, app, brain, voice = make_garbis()
    brain.up, brain.is_loaded = up, loaded
    here = {"app": False}
    r = Ready(g, has_app=lambda: here["app"])

    def connect(conn):
        here["app"] = conn is not None
        r.on_app(conn)
    return r, g, brain, voice, connect


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(config, "READY_RETRY_S", 0.01)
    monkeypatch.setattr(config, "READY_CHECK_S", 0.01)


async def test_app_opened_while_the_pc_boots_keeps_trying_then_says_online(fast):
    r, g, brain, voice, connect = make(up=False)
    task = asyncio.create_task(r.run())
    try:
        connect(app_on())
        await asyncio.sleep(0.05)
        assert brain.loads == 0 and voice.spoken == []         # nothing said while he can't answer
        brain.up = True                                        # Ollama is up now
        await until(lambda: voice.spoken)
        await idle(g)
        await asyncio.sleep(0.05)
        assert brain.loads == 1 and voice.spoken == [ONLINE]   # once
        assert brain.remembered == [] and brain.texts == []    # no prompt, nothing in his memory
    finally:
        task.cancel()


async def test_the_pc_coming_on_loads_the_model_with_no_app_open():
    r, g, brain, voice, _ = make(up=False)
    await r.check()
    brain.up = True
    await r.check()
    assert brain.loads == 1 and voice.spoken == []


async def test_no_app_and_an_unloaded_model_is_left_alone():
    r, _, brain, _, _ = make()
    await r.check()
    assert brain.loads == 0


async def test_a_failed_load_is_tried_again():
    r, g, brain, voice, connect = make(up=False)
    await r.check()
    brain.up, brain.load_fail = True, True
    connect(app_on())
    await r.check()
    assert voice.spoken == [] and not r.ready
    brain.load_fail = False
    await r.check()
    assert brain.loads == 2 and voice.spoken == [ONLINE]


async def test_a_model_that_unloaded_while_the_app_is_open_comes_back_quietly():
    r, g, brain, voice, connect = make(loaded=True)
    connect(app_on())
    await r.check()
    brain.is_loaded = False
    await r.check()
    assert brain.loads == 1 and voice.spoken == [ONLINE]       # only the greeting from opening the app


async def test_the_pc_restarting_with_the_app_open_says_online_again():
    r, g, brain, voice, connect = make(loaded=True)
    connect(app_on())
    await r.check()
    brain.up = brain.is_loaded = False
    await r.check()
    brain.up = True
    await r.check()
    assert voice.spoken == [ONLINE, ONLINE]


async def test_a_short_disconnect_is_not_opening_the_app_but_another_device_is():
    r, g, brain, voice, connect = make(loaded=True)
    for conn in (app_on(), None, app_on()):
        connect(conn)
        await r.check()
    assert voice.spoken == [ONLINE]
    connect(app_on("phone"))
    await r.check()
    assert voice.spoken == [ONLINE, ONLINE]
    connect(None)
    r.seen["pc"] = time.monotonic() - config.ONLINE_AGAIN_S - 1
    connect(app_on())
    await r.check()
    assert len(voice.spoken) == 3


async def test_he_waits_for_me_to_finish_and_skips_it_if_we_already_talked():
    r, g, brain, voice, connect = make(loaded=True)
    connect(app_on())
    g.mic_speaking = True
    await r.check()
    assert voice.spoken == []
    g.mic_speaking = False
    await hear(g, "hey garbis how are you")
    await idle(g)
    await r.check()
    assert ONLINE not in voice.spoken


async def test_an_error_reply_while_the_pc_boots_does_not_cancel_the_greeting():
    r, g, brain, voice, connect = make(up=False)
    connect(app_on())
    await r.check()
    brain.fail = True
    await hear(g, "hey garbis how are you")
    await idle(g)
    brain.up = True
    await r.check()
    assert voice.spoken[-1] == ONLINE


async def test_leaves_the_models_alone_during_a_look_or_a_mode_switch():
    r, g, brain, _, connect = make()
    connect(app_on())
    brain.vision_used = True
    await r.check()
    brain.vision_used = False
    g.mode_status = "loading"
    await r.check()
    assert brain.loads == 0


async def test_the_engine_tells_ready_about_apps():
    g, _, brain, _ = make_garbis()
    told = []
    g.on_app = told.append
    conn = app_on()
    g.on_active_changed(conn)
    await until(lambda: told == [conn])
    g.on_active_changed(None)
    await until(lambda: told == [conn, None])
    assert brain.woken == 0                                    # ready.py loads it instead


async def test_brain_loaded_raises_when_ollama_is_off_and_load_loads():
    with pytest.raises(ConnectionError):
        await real_brain(FakeOllama(fail_ps=True)).loaded()
    client = FakeOllama()
    b = real_brain(client)
    assert not await b.loaded()
    await b.load()
    assert await b.loaded() and client.loaded == [low_model()]
