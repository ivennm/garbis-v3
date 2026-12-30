"""2026-12-25: hearing on the RTX 3060 PC (voice/stt_server.py), with whisper here as the backup."""
import asyncio
import time

import httpx
import numpy as np

from garbis_server import config
from garbis_server.stt import Transcriber

AUDIO = np.zeros(1600, dtype=np.float32)


def ears(handler):
    t = Transcriber()
    t.url = "http://pc:8771"
    t.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    t.local = []
    t._run = lambda audio: t.local.append(1) or "Hey Garvis, from here."
    return t


async def test_the_3060_hears():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"text": "Hey Garbis, what's up?"})
    t = ears(handler)
    assert await t.transcribe(AUDIO) == "hey garbis, what's up?"
    assert len(seen[0].content) == 6400 and seen[0].url.params["prompt"] == config.STT_INITIAL_PROMPT
    assert t.local == [] and t.busy == 0


async def test_whisper_here_when_it_fails_then_the_3060_again():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(500) if len(calls) == 1 else httpx.Response(200, json={"text": "back again"})
    t = ears(handler)
    assert "from here" in await t.transcribe(AUDIO)
    await t.transcribe(AUDIO)
    assert len(calls) == 1 and len(t.local) == 2                  # not tried again right away
    t._skip_until = 0
    assert await t.transcribe(AUDIO) == "back again"


async def test_without_a_url_only_here():
    t = ears(lambda req: httpx.Response(500))
    t.url = ""
    assert "from here" in await t.transcribe(AUDIO)


async def test_a_stall_on_the_3060_costs_a_second_at_most(monkeypatch):
    monkeypatch.setattr(config, "STT_HEDGE_S", 0.02)

    async def handler(req):
        await asyncio.sleep(1)
        return httpx.Response(200, json={"text": "too late"})
    t = ears(handler)
    began = time.monotonic()
    assert "from here" in await t.transcribe(AUDIO)
    assert time.monotonic() - began < 0.5 and t.busy == 0
    assert t._skip_until > time.monotonic()                       # whisper here for a while


async def test_a_slow_3060_can_still_be_first(monkeypatch):
    monkeypatch.setattr(config, "STT_HEDGE_S", 0.01)

    async def handler(req):
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"text": "just made it"})
    t = ears(handler)
    t._run = lambda audio: time.sleep(0.3) or "from here"
    assert await t.transcribe(AUDIO) == "just made it" and t._skip_until == 0
