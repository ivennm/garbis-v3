"""The second graphics card's own Ollama (2026-12-29, config.SIDE_OLLAMA_HOST)."""
import asyncio

import pytest

from garbis_server import brain as brain_mod
from garbis_server import config
from garbis_server.brain import Brain
from garbis_server.memory import Memory
from test_brain import FakeOllama, full

VISION = full(config.VISION_MODEL)
TALK = full(config.MODES["high"]["model"])


class Ollama(FakeOllama):
    def __init__(self, broken=False, **kw):
        super().__init__(**kw)
        self.broken = broken
        self.chats = []

    async def chat(self, model, messages, **kw):
        if self.broken:
            raise ConnectionError("card's gone")
        self.chats.append((model, messages, kw))
        return await super().chat(model, messages, **kw)


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setattr(config, "VRAM_BUDGET_GB", 0.0)
    monkeypatch.setattr(config, "SIDE_VRAM_BUDGET_GB", 0.0)
    monkeypatch.setattr(config, "SIDE_CHAT_MODEL", "")
    monkeypatch.setattr(config, "SIDE_JOBS", frozenset({"vision", "viewers"}))


def make(broken=False):
    main, side = Ollama(loaded=[TALK]), Ollama(broken=broken)
    b = Brain(Memory(None, 10), "high", client=main, side=side)
    b.side_ready = True                                 # its models are loaded (run_side)
    return b, main, side


async def ask(b):
    return [s async for s in b.stream_sentences("what's that", "mic", image=b"jpg")]


async def test_looks_and_questions_leave_the_talking_model_alone():
    b, main, side = make()
    assert b.vision_fits()                              # whatever the main card's budget says
    assert await b.scene(b"jpg") == "ok"
    assert await ask(b) == ["I see a panda."]
    assert not b.vision_used                            # nothing to restore
    assert main.loaded == [TALK] and not main.unloaded and not main.chats
    assert side.loaded == [VISION]


async def test_viewer_replies_go_there_without_my_memory():
    b, main, side = make()
    b.memory.add("my address is a secret", "Got it.")
    await b.reply_to_viewer("hi garbis")
    assert not main.chats and "secret" not in str(side.chats[0][1])
    await b.scene(b"jpg")
    assert len({c[2]["options"]["num_ctx"] for c in side.chats}) == 1      # else Ollama reloads the shared model


async def test_moderation_stays_on_the_talking_model_unless_asked(monkeypatch):
    b, main, side = make()
    await b.moderate("bannable?", 5)
    assert len(main.chats) == 1 and not side.chats
    monkeypatch.setattr(config, "SIDE_JOBS", frozenset({"moderation"}))
    await b.moderate("bannable?", 5)
    assert len(main.chats) == 1 and len(side.chats) == 1


async def test_card_down_chat_and_questions_use_the_main_card():
    b, main, side = make(broken=True)
    assert await b.reply_to_viewer("hi garbis") == "ok" and len(main.chats) == 1
    assert not b.side_does("viewers")
    assert await ask(b) == ["I see a panda."] and b.vision_used


async def test_a_question_that_finds_the_card_down_is_still_answered():
    b, main, side = make(broken=True)
    assert await ask(b) == ["I see a panda."]
    assert b.vision_used                                # restore() brings the talking model back


async def test_card_down_background_looks_never_push_out_the_talking_model():
    b, main, side = make(broken=True)
    assert await b.scene(b"jpg") == ""                  # finds out
    assert await b.scene(b"jpg") == "" and not b.vision_fits()
    assert main.loaded == [TALK] and not main.unloaded


async def test_nothing_waits_on_it_until_its_model_is_loaded():
    b, main, side = make()
    b.side_ready = False                                # just started: a first load took 57 s
    assert await b.reply_to_viewer("hi garbis") == "ok" and len(main.chats) == 1 and not side.chats


async def test_it_is_loaded_again_after_a_failure_or_when_it_unloaded(monkeypatch):
    monkeypatch.setattr(config, "SIDE_RETRY_S", 0.01)
    b, main, side = make(broken=True)
    await b.scene(b"jpg")
    assert not b.side_ready
    side.broken = False
    task = asyncio.create_task(b.run_side())
    await asyncio.sleep(0.05)
    assert b.side_ready and side.loaded == [VISION]
    side.loaded.clear()                                 # keep_alive ran out
    await asyncio.sleep(0.05)
    assert b.side_ready and side.loaded == [VISION]
    task.cancel()


async def test_warm_side_loads_one_shared_model():
    b, main, side = make()
    await b.warm_side()
    assert side.loaded == [VISION] and main.loaded == [TALK]
    assert side.chats[0][1][0]["images"]               # one practice look: the first is very slow


async def test_planned_vision_reload_happens_on_that_card():
    b, main, side = make()
    await b.scene(b"jpg")
    await b.refresh_vision()
    assert side.unloaded == [VISION] and not main.unloaded
    assert b.side_ready and side.loaded == [VISION] and b.images_seen == 0


# ---- my screen questions on the main card's own copy (2026-12-30: 1.5 s there, 9.2 s on the GTX 1660 Super) ----
@pytest.fixture
def room(monkeypatch):
    """Both models fit on the main card, and the voice answers."""
    monkeypatch.setattr(config, "VRAM_BUDGET_GB", 99.0)
    monkeypatch.setattr(config, "LOCAL_VOICE_URL", "")


async def test_questions_use_the_main_cards_copy_and_looks_the_second_card(room):
    b, main, side = make()
    await b.keep_eyes()
    assert b.questions_here() and set(main.loaded) == {TALK, VISION}
    main.chats.clear()
    async with b.vision_lock:                           # a slow look is running over there: no waiting for it
        assert await asyncio.wait_for(ask(b), 1) == ["I see a panda."]
    assert len(main.chats) == 1 and not side.chats
    await b.scene(b"jpg")
    assert len(main.chats) == 1 and len(side.chats) == 1
    assert TALK in main.loaded and not main.unloaded


async def test_no_room_or_not_loaded_yet_means_the_second_card_answers(monkeypatch, room):
    b, main, side = make()
    assert await ask(b) == ["I see a panda."] and side.chats and not main.chats      # not loaded yet
    monkeypatch.setattr(config, "VRAM_BUDGET_GB", 0.0)
    await b.keep_eyes()
    assert not b.questions_here() and main.loaded == [TALK]


async def test_questions_job_keeps_them_on_the_second_card(monkeypatch, room):
    monkeypatch.setattr(config, "SIDE_JOBS", frozenset({"vision", "questions"}))
    b, main, side = make()
    await b.keep_eyes()
    assert not b.questions_here() and main.loaded == [TALK]


async def test_a_failed_question_on_the_main_card_goes_to_the_second(room):
    b, main, side = make()
    await b.keep_eyes()
    main.broken = True
    assert await ask(b) == ["I see a panda."] and side.chats and not b.eyes_ready


async def test_the_copy_makes_room_for_the_voice_to_start(monkeypatch, room):
    b, main, side = make()
    await b.keep_eyes()
    up = False

    async def voice_up():
        return up

    monkeypatch.setattr(b, "_voice_up", voice_up)
    await b.keep_eyes()
    assert VISION in main.loaded                        # one missed answer isn't "down"
    await b.keep_eyes()
    assert main.loaded == [TALK] and not b.questions_here()
    up = True
    await b.keep_eyes()
    assert b.questions_here()


async def test_a_mode_switch_waits_for_the_copy_again(room):
    b, main, side = make()
    await b.keep_eyes()
    await b.switch_mode("low")
    assert not b.questions_here()


async def test_the_copy_is_reloaded_after_many_questions(monkeypatch, room):
    monkeypatch.setattr(config, "VISION_REFRESH_EVERY", 2)
    b, main, side = make()
    await b.keep_eyes()
    await ask(b), await ask(b)
    await b.keep_eyes()
    assert main.unloaded == [VISION] and b.questions_here() and b.eyes_images == 0


def test_no_host_or_the_same_host_means_no_second_card(monkeypatch):
    monkeypatch.setattr(config, "SIDE_OLLAMA_HOST", "")
    assert Brain(Memory(None, 10), client=FakeOllama()).side is None
    monkeypatch.setattr(config, "SIDE_OLLAMA_HOST", config.OLLAMA_HOST + "/")
    assert Brain(Memory(None, 10), client=FakeOllama()).side is None
    monkeypatch.setattr(config, "SIDE_OLLAMA_HOST", "http://127.0.0.1:1")
    assert isinstance(Brain(Memory(None, 10), client=FakeOllama()).side, brain_mod.ollama.AsyncClient)


@pytest.mark.parametrize("vram, warned", [(0, True), (2_350_000_000, False)])
async def test_a_model_that_landed_on_the_cpu_is_called_out(vram, warned, caplog):
    b, main, side = make()

    async def ps():
        return {"models": [{"name": n, "size": 2_350_000_000, "size_vram": vram} for n in side.loaded]}

    side.ps = ps
    await b.warm_side()
    assert ("runs on the CPU" in caplog.text) == warned
