"""Daily conversation logs (transcript.py)."""
import time
from datetime import datetime

from garbis_server.transcript import Transcript
from garbis_server.vad import SpeechEvent

from fakes import FakeApp, FakeBrain, make_garbis
from test_conversation import idle, until


async def hear(g, text, source="mic"):
    await g._on_utterance(SpeechEvent("utterance", source, audio=text), time.monotonic())


def test_one_file_per_day_and_rolls_over_at_midnight(tmp_path):
    t = Transcript(tmp_path / "logs")                 # folder is created on first write
    t.write("before midnight", datetime(2026, 11, 23, 23, 59, 58))
    t.write("after midnight", datetime(2026, 11, 24, 0, 0, 2))
    assert (tmp_path / "logs" / "2026-11-23.log").read_text() == "23:59:58  before midnight\n"
    assert (tmp_path / "logs" / "2026-11-24.log").read_text() == "00:00:02  after midnight\n"


def test_started_header_appends_to_same_day(tmp_path):
    t = Transcript(tmp_path)
    t.started("0.1.4", "low")
    t.started("0.1.4", "high")                        # a restart the same day adds to the file
    lines = t.path_for(datetime.now()).read_text().splitlines()
    assert [l.split("  ", 1)[1] for l in lines] == ["===== Garbis 0.1.4 started (low mode) =====",
                                                    "===== Garbis 0.1.4 started (high mode) ====="]


def test_unwritable_folder_never_raises(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    Transcript(blocker / "logs").write("hi")         # parent is a file: mkdir fails, Garbis keeps going


def _bodies(t):
    return [l.split("  ", 1)[1] for l in t.path_for(datetime.now()).read_text().splitlines()]


async def test_conversation_is_logged(tmp_path):
    t = Transcript(tmp_path)
    g, app, brain, voice = make_garbis(transcript=t)
    await hear(g, "hey garbis   how are you")
    await idle(g)
    g.followup_until = 0                             # follow-up window over
    await hear(g, "just talking to my friend")       # not for him: not logged
    await idle(g)
    assert _bodies(t) == ["You: hey garbis how are you", "Garbis: Hi there. Beep boop."]


async def test_interrupted_reply_is_tagged(tmp_path):
    t = Transcript(tmp_path)
    brain = FakeBrain(replies=[f"Sentence {i}." for i in range(8)])
    g, app, _, _ = make_garbis(brain, FakeApp(play_time=0.2), transcript=t)
    await hear(g, "hey garbis tell me a long story")
    await until(lambda: g.turn is not None and g.turn.spoken)
    await hear(g, "stop")
    await idle(g)
    body = _bodies(t)
    assert body[0] == "You: hey garbis tell me a long story"
    assert "You: stop  [stop]" in body
    assert body[-1].startswith("Garbis: Sentence 0.") and body[-1].endswith("[interrupted]")
