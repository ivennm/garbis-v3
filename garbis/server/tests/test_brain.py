"""Brain keeps only the model it needs in video memory (2026-12-09: the 8 GB RTX 3060 PC can't hold two)."""
import asyncio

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
