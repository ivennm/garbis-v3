"""Locked-in voice (2026-12-14): our own F5 clone of Ryan first, edge-tts when it's slow or down."""
import httpx
import pytest

from garbis_server import config, tts


def make_voice(handler, url="http://voice:8770"):
    import tempfile
    v = tts.Voice(url=url, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                  cache_dir=tempfile.mkdtemp(prefix="voice-cache-"))
    calls = []

    async def edge(text, mode):
        calls.append((text, mode))
        return b"EDGE"

    v._edge = edge
    return v, calls


async def test_locked_in_uses_local_voice():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, content=b"F5MP3")

    v, edge = make_voice(handler)
    assert await v.synthesize("Heal up first.", "high") == b"F5MP3"
    assert seen[0].url.path == "/tts" and b"Heal up first." in seen[0].content
    assert edge == []


async def test_regular_mode_stays_on_edge_tts():
    v, edge = make_voice(lambda req: pytest.fail("regular mode called the local voice"))
    assert await v.synthesize("Yo.", "low") == b"EDGE"
    assert edge == [("Yo.", "low")]


async def test_no_url_means_edge_tts_only():
    v, edge = make_voice(lambda req: pytest.fail("called with no url"), url="")
    assert await v.synthesize("Hi.", "high") == b"EDGE"


@pytest.mark.parametrize("handler", [
    lambda req: httpx.Response(500, json={"error": "boom"}),
    lambda req: httpx.Response(200, content=b""),
])
async def test_falls_back_and_rests_after_a_failure(handler, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(tts.time, "monotonic", lambda: now[0])
    hits = []

    def counting(req):
        hits.append(req)
        return handler(req)

    v, edge = make_voice(counting)
    assert await v.synthesize("One.", "high") == b"EDGE"
    assert await v.synthesize("Two.", "high") == b"EDGE"
    assert len(hits) == 1                               # second sentence didn't wait on it again
    now[0] += config.LOCAL_VOICE_RETRY_S
    await v.synthesize("Three.", "high")
    assert len(hits) == 2                               # tried again after the rest


async def test_timeout_falls_back():
    def slow(req):
        raise httpx.ReadTimeout("slow", request=req)

    v, edge = make_voice(slow)
    assert await v.synthesize("Push them.", "high") == b"EDGE"


# ---- the voice cache (2026-12-14: F5 takes ~2 s a line; a callout can't wait that long) ----

def counting():
    seen = []

    def handler(req):
        seen.append(req.content)
        return httpx.Response(200, content=b"F5:" + req.content)
    return seen, handler


async def test_a_short_line_is_made_once_then_played_from_disk():
    seen, handler = counting()
    v, edge = make_voice(handler)
    first = await v.synthesize("Taking damage. Get to cover.", "high")
    again = await v.synthesize("Taking damage. Get to cover.", "high")
    assert first == again and len(seen) == 1


async def test_long_lines_and_regular_mode_arent_cached():
    seen, handler = counting()
    v, edge = make_voice(handler)
    long = "This is a much longer reply sentence that goes on for well over the twelve word limit set."
    await v.synthesize(long, "high")
    await v.synthesize(long, "high")
    assert len(seen) == 2
    await v.synthesize("Yo.", "low")
    assert not any(v.cache_dir.iterdir()) if v.cache_dir.exists() else True


async def test_a_new_cache_tag_means_new_clips(monkeypatch):
    seen, handler = counting()
    v, edge = make_voice(handler)
    await v.synthesize("One moment.", "high")
    monkeypatch.setattr(config, "LOCAL_VOICE_CACHE_TAG", "another-voice")
    await v.synthesize("One moment.", "high")
    assert len(seen) == 2


async def test_cached_lines_still_play_when_the_service_is_down():
    seen, handler = counting()
    v, edge = make_voice(handler)
    await v.synthesize("Shield's down.", "high")
    v._skip_until = 1e18                                     # the voice service failed a moment ago
    assert await v.synthesize("Shield's down.", "high") == b'F5:{"text":"Shield\'s down."}'
    assert edge == []


async def test_prewarm_waits_for_idle_and_skips_what_it_has(monkeypatch):
    monkeypatch.setattr(config, "VOICE_PREWARM_IDLE_S", 0.0)
    seen, handler = counting()
    v, edge = make_voice(handler)
    await v.synthesize("One moment.", "high")
    busy = [True]
    import asyncio
    task = asyncio.create_task(v.prewarm(["One moment.", "Looking.", "Looking."], idle=lambda: not busy[0]))
    await asyncio.sleep(0.6)
    assert len(seen) == 1                                    # busy: nothing made
    busy[0] = False
    await asyncio.wait_for(task, 3)
    assert len(seen) == 2 and v.cached("Looking.")           # only the missing one, once


def test_fixed_lines_cover_callouts_and_openers():
    lines = tts.fixed_lines("high")
    assert "Taking damage. Get to cover." in lines and "One moment." in lines
    assert not any("{" in line for line in lines)


# ---- the first clip of a reply is made in fewer steps (2026-12-29) ----

async def test_the_awaited_clip_is_made_faster_and_kept_apart():
    seen, handler = counting()
    v, edge = make_voice(handler)
    fast = await v.synthesize("On your left.", "high", fast=True)
    assert f'"steps":{config.LOCAL_VOICE_FAST_STEPS}'.encode() in seen[0]
    assert await v.synthesize("On your left.", "high", fast=True) == fast and len(seen) == 1
    full = await v.synthesize("On your left.", "high")
    assert b"steps" not in seen[1]
    assert await v.synthesize("On your left.", "high", fast=True) == full and len(seen) == 2   # full quality wins
