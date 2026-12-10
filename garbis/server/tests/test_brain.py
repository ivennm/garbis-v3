"""Brain keeps only the models it needs in video memory (2026-12-09: the 8 GB RTX 3060 PC can't hold two big ones;
2026-12-10: ones that fit together under config.VRAM_BUDGET_GB stay loaded)."""
import asyncio

import pytest

from garbis_server import config
from garbis_server.brain import Brain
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
