"""Ending my turn by how it sounds, and whisper starting during the pause (2026-12-29)."""
import asyncio

import numpy as np
import pytest

from fakes import make_garbis
from garbis_server import config, vad
from garbis_server.turn_end import TurnEnd

FRAME = np.zeros(vad.FRAME, dtype=np.float32)


class FakeVAD:
    p = 1.0

    def reset(self):
        pass

    def __call__(self, frame):
        return self.p


class Judge:
    def __init__(self, p):
        self.p = p

    async def finished(self, audio):
        return self.p


class Hears:
    busy = 0

    def __init__(self):
        self.calls = 0

    async def transcribe(self, audio):
        self.calls += 1
        await asyncio.sleep(0)
        return f"heard {self.calls}"


def setup(p):
    made = make_garbis()
    g = made[0] if isinstance(made, tuple) else made
    g.turn_end = Judge(p) if p is not None else None
    g.stt = Hears()
    g.segmenters["mic"].vad = FakeVAD()
    done = []

    async def on_utterance(ev, t_heard):
        done.append((ev, await g._transcribe(ev)))

    g._on_utterance = on_utterance
    return g, done


async def say(g, ms, voiced):
    g.segmenters["mic"].vad.p = 1.0 if voiced else 0.0
    for _ in range(round(ms / vad.FRAME_MS)):
        g.on_samples("mic", FRAME)
        for _ in range(4):
            await asyncio.sleep(0)


async def test_a_finished_phrase_ends_early_and_is_transcribed_once():
    g, done = setup(0.97)
    await say(g, 1500, True)
    await say(g, 320, False)
    assert len(done) == 1 and done[0][1] == "heard 1" and g.stt.calls == 1
    assert done[0][0].waited_s < 0.3
    await say(g, 1000, False)
    assert len(done) == 1


async def test_unsure_keeps_the_usual_pause():
    g, done = setup(0.5)
    await say(g, 1500, True)
    await say(g, config.MIC_END_SILENCE_MS - 60, False)
    assert not done
    await say(g, 120, False)
    assert len(done) == 1 and g.stt.calls == 1


async def test_an_unfinished_phrase_gets_longer_and_going_on_drops_the_half_text():
    g, done = setup(0.05)
    await say(g, 1500, True)
    await say(g, 750, False)
    assert not done                                  # would have been cut off at 550 ms
    await say(g, 600, True)
    g.turn_end.p = 0.99
    await say(g, 350, False)
    assert len(done) == 1 and done[0][1] == "heard 2"   # the whole phrase, not the first half


async def test_a_short_word_never_waits_longer():
    g, done = setup(0.01)                            # what the model says about "Why?"
    await say(g, 400, True)
    await say(g, config.MIC_END_SILENCE_MS + 60, False)
    assert len(done) == 1


async def test_without_the_model_nothing_changes():
    g, done = setup(None)
    await say(g, 1500, True)
    await say(g, config.MIC_END_SILENCE_MS - 60, False)
    assert not done and g.stt.calls == 0
    await say(g, 120, False)
    assert len(done) == 1 and g.stt.calls == 1


async def test_a_late_answer_after_i_went_on_is_ignored():
    g, done = setup(None)
    seg = g.segmenters["mic"]
    seg.on_event = lambda ev: events.append(ev)
    events = []
    g.turn_end = Judge(None)
    await say(g, 1000, True)
    await say(g, 300, False)
    pause = events[-1]
    assert pause.kind == "pause"
    await say(g, 200, True)
    seg.settle(pause.pause_id, True)
    assert seg.in_speech and events[-1].kind == "pause"


async def test_a_failed_early_transcription_is_done_again():
    g, done = setup(0.97)
    real, tries = g.stt.transcribe, []

    async def flaky(audio):
        tries.append(1)
        if len(tries) == 1:
            raise RuntimeError("gone")
        return await real(audio)

    g.stt.transcribe = flaky
    await say(g, 1500, True)
    await say(g, 320, False)
    assert done and done[0][1] == "heard 1"


def test_no_model_file_means_off(tmp_path):
    assert TurnEnd(tmp_path / "none.onnx").load() is False


@pytest.mark.skipif(not config.TURN_MODEL.exists(), reason="tools/get_turn_model.sh not run")
def test_the_real_model_answers():
    t = TurnEnd()
    assert t.load() and 0.0 <= t._run(np.random.randn(16000).astype(np.float32) * 0.01) <= 1.0
