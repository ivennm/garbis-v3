"""Brain keeps only the models it needs in video memory (2026-12-09: the 8 GB RTX 3060 PC can't hold two big ones;
2026-12-10: ones that fit together under config.VRAM_BUDGET_GB stay loaded)."""
import asyncio

import pytest

from garbis_server import config
from garbis_server.brain import Brain, looping
from garbis_server.memory import Memory


class FakeOllama:
    """Tracks which models are 'loaded' the way Ollama does: a request loads its model, keep_alive=0 unloads."""

    def __init__(self, loaded=(), fail_ps=False):
        self.loaded = [m if ":" in m else m + ":latest" for m in loaded]
        self.fail_ps = fail_ps
        self.unloaded = []

    def _load(self, model):
        name = model if ":" in model else model + ":latest"
        if name not in self.loaded:
            self.loaded.append(name)

    async def ps(self):
        if self.fail_ps:
            raise ConnectionError("down")
        return {"models": [{"name": n, "model": n} for n in self.loaded]}

    async def generate(self, model, prompt="", keep_alive=None, options=None):
        if keep_alive == 0:
            name = model if ":" in model else model + ":latest"
            self.loaded = [n for n in self.loaded if n != name]
            self.unloaded.append(name)
        else:
            self._load(model)
        return {}

    async def chat(self, model, messages, stream=False, think=False, keep_alive=None, options=None):
        self._load(model)
        if not stream:
            return {"message": {"content": "ok"}}

        async def parts():
            yield {"message": {"content": "I see a panda."}}
        return parts()


@pytest.fixture(autouse=True)
def one_at_a_time(monkeypatch):
    monkeypatch.setattr(config, "VRAM_BUDGET_GB", 0.0)       # server/.env may set it for the 3060


def brain(client, mode="low"):
    return Brain(Memory(None, 10), mode, client=client)


def low_model():
    m = config.MODES["low"]["model"]
    return m if ":" in m else m + ":latest"


def test_warmup_unloads_everything_else():
    client = FakeOllama(loaded=[config.VISION_MODEL, "someother:7b"])
    asyncio.run(brain(client).warmup())
    assert client.loaded == [low_model()]


def test_warmup_keeps_the_model_it_wants():
    client = FakeOllama(loaded=[config.MODES["low"]["model"]])
    asyncio.run(brain(client).warmup())
    assert client.unloaded == [] and client.loaded == [low_model()]


def test_look_unloads_talking_model_and_restore_brings_it_back():
    async def go():
        b = brain(client)
        await b.warmup()
        said = [s async for s in b.stream_sentences("what am i looking at", "mic", image=b"jpeg")]
        during = list(client.loaded)
        await b.restore()
        return said, during

    client = FakeOllama()
    said, during = asyncio.run(go())
    vision = config.VISION_MODEL if ":" in config.VISION_MODEL else config.VISION_MODEL + ":latest"
    assert said == ["I see a panda."]
    assert during == [vision]                 # only the vision model while looking
    assert client.loaded == [low_model()]     # and only the talking model again after


def test_switch_mode_unloads_the_old_mode():
    async def go():
        b = brain(client)
        await b.warmup()
        await b.switch_mode("high")

    client = FakeOllama()
    asyncio.run(go())
    high = config.MODES["high"]["model"]
    assert client.loaded == [high if ":" in high else high + ":latest"]


def test_wake_loads_an_unloaded_model_and_primes_it():
    client = FakeOllama()
    b = brain(client)
    asyncio.run(b.wake())
    assert client.loaded == [low_model()]


def test_wake_leaves_a_loaded_model_alone():
    class Counting(FakeOllama):
        calls = 0

        async def chat(self, *a, **kw):
            Counting.calls += 1
            return await super().chat(*a, **kw)
    client = Counting(loaded=[low_model()])
    asyncio.run(brain(client).wake())
    assert Counting.calls == 0 and client.unloaded == []


def test_wake_failure_is_quiet():
    asyncio.run(brain(FakeOllama(fail_ps=True)).wake())


def test_ps_failure_never_costs_a_reply():
    client = FakeOllama(fail_ps=True)

    async def go():
        b = brain(client)
        await b.warmup()
        return [s async for s in b.stream_sentences("what am i looking at", "mic", image=b"jpeg")]

    assert asyncio.run(go()) == ["I see a panda."]


# ---- 2026-12-10: models that fit together stay loaded (config.VRAM_BUDGET_GB) ----

class SizedOllama(FakeOllama):
    def __init__(self, sizes, **kw):
        super().__init__(**kw)
        self.sizes = sizes                    # name -> GB

    async def ps(self):
        return {"models": [{"name": n, "model": n, "size_vram": int(self.sizes.get(n, 0) * 1e9)}
                           for n in reversed(self.loaded)]}


def full(m):
    return m if ":" in m else m + ":latest"


def test_locked_in_and_vision_stay_loaded_together(monkeypatch):
    monkeypatch.setattr(config, "VRAM_BUDGET_GB", 7.0)
    talk, vision = full(config.MODES["high"]["model"]), full(config.VISION_MODEL)
    client = SizedOllama({talk: 3.18, vision: 3.13})

    async def go():
        b = brain(client, "high")
        await b.warmup()
        _ = [s async for s in b.stream_sentences("what am i looking at", "mic", image=b"jpeg")]
        await b.restore()

    asyncio.run(go())
    assert client.unloaded == [] and set(client.loaded) == {talk, vision}


def test_too_big_together_still_swaps(monkeypatch):
    monkeypatch.setattr(config, "VRAM_BUDGET_GB", 7.0)
    vision = full(config.VISION_MODEL)
    client = SizedOllama({"big:8b": 4.92, vision: 3.13}, loaded=["big:8b"])
    b = brain(client)
    b.vram_gb["big:8b"] = 4.92
    asyncio.run(b.only_loaded(vision))
    assert client.unloaded == ["big:8b"]


def test_unknown_size_never_counts_as_fitting(monkeypatch):
    monkeypatch.setattr(config, "VRAM_BUDGET_GB", 7.0)
    client = SizedOllama({}, loaded=["mystery:3b"])
    b = brain(client)
    asyncio.run(b.only_loaded("other:1b"))
    assert client.unloaded == ["mystery:3b"]


def test_one_image_at_a_time_on_the_vision_model():
    # 2026-12-10: a scene look still running when a screen question started crashed the vision runner on the 3060
    class Slow(FakeOllama):
        def __init__(self):
            super().__init__()
            self.running = self.most = 0

        async def chat(self, model, messages, stream=False, **kw):
            self.running += 1
            self.most = max(self.most, self.running)
            await asyncio.sleep(0.05)
            self.running -= 1
            return await super().chat(model, messages, stream=stream, **kw)

    async def run():
        client = Slow()
        b = brain(client, mode="high")

        async def ask():
            return [s async for s in b.stream_sentences("what's that", "mic", image=b"jpg")]

        look = asyncio.ensure_future(b.scene(b"jpg"))          # constant watch looks first...
        await asyncio.sleep(0.01)
        answer = await ask()                                   # ...the question waits for it
        assert await look == "ok" and answer == ["I see a panda."]
        question = asyncio.ensure_future(ask())
        await asyncio.sleep(0.01)
        assert await b.scene(b"jpg") == ""                     # a look during a question is skipped
        await question
        return client.most

    assert asyncio.run(run()) == 1


def test_vision_model_is_reloaded_after_enough_images(monkeypatch):
    monkeypatch.setattr(config, "VISION_REFRESH_EVERY", 3)

    async def run():
        client = FakeOllama()
        b = brain(client, mode="high")
        for _ in range(2):
            await b.scene(b"jpg")
        assert not b.vision_due()
        [s async for s in b.stream_sentences("what's that", "mic", image=b"jpg")]   # questions count too
        assert b.vision_due()
        await b.refresh_vision()
        vision = config.VISION_MODEL if ":" in config.VISION_MODEL else config.VISION_MODEL + ":latest"
        return b, client, vision

    b, client, vision = asyncio.run(run())
    assert client.unloaded == [vision] and vision in client.loaded       # unloaded, then loaded again
    assert b.images_seen == 0 and not b.vision_due()


def test_vision_refresh_can_be_off(monkeypatch):
    monkeypatch.setattr(config, "VISION_REFRESH_EVERY", 0)
    b = brain(FakeOllama(), mode="high")
    b.images_seen = 1000
    assert not b.vision_due()


@pytest.mark.parametrize("sentence, want", [
    ("Sir, sir, sir, sir,", True),
    ("sir, sir, sir, sir, sir, sir, sir, sir, sir, sir,", True),
    ("No, no, no, that's not it.", False),
    ("Sir, let's watch it first!", False),
    ("No no.", False),
])
def test_looping(sentence, want):
    # 2026-12-10: the vision model said "sir," 35 times in a row
    assert looping(sentence) is want


def test_a_looping_answer_is_cut_off():
    class Loops(FakeOllama):
        async def chat(self, model, messages, stream=False, **kw):
            self._load(model)

            async def parts():
                yield {"message": {"content": "One sec. "}}
                for _ in range(35):
                    yield {"message": {"content": "sir, "}}
            return parts()

    async def run():
        b = brain(Loops(), mode="high")
        return [s async for s in b.stream_sentences("should we keep watching", "mic", image=b"jpg")]

    said = asyncio.run(run())
    assert said == ["One sec."]
