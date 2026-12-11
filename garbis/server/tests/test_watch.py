"""2026-12-10: constant watch (watch.py: scene looks, comments, cooldowns, quiet), its switch to locked in, and
chatty mode switched by Garbis himself (BIG_UPDATE_PLAN.md phases 6-7)."""
import asyncio
import io
import time

import pytest
from PIL import Image

from garbis_server import config
from garbis_server.vad import SpeechEvent
from garbis_server.watch import Watcher, parse_scene, shrink

from fakes import FakeBrain, make_garbis


async def hear(g, text, source="mic"):
    await g._on_utterance(SpeechEvent("utterance", source, audio=text), time.monotonic())


async def until(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out waiting")
        await asyncio.sleep(0.005)


async def idle(g):
    await until(lambda: g.turn is None and all(t is g._learn_timer for t in g._tasks))
    await asyncio.sleep(0.01)


def jpeg(width=1920, height=1080) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), (40, 120, 200)).save(out, "JPEG")
    return out.getvalue()


async def watching(chatty=False, **kw):
    """Garbis in locked in with constant watch on, a fresh screenshot, and a Watcher that's past its first wait."""
    brain = FakeBrain(replies=["Nice one."])
    brain.mode = "high"
    g, app, _, voice = make_garbis(brain, switches={"constant_watch": True, "chatty": chatty}, **kw)
    g.screenshot, g.screenshot_at = jpeg(), time.monotonic()
    w = Watcher(g, has_app=lambda: True)
    w.state, w.next_filler_at = "PLAYING", 0.0
    return g, app, brain, voice, w


# ---- pieces ----

@pytest.mark.parametrize("raw, want", [
    ("FIGHT | building a ramp while being shot", ("FIGHT", "building a ramp while being shot")),
    ("MENU | in the lobby.", ("MENU", "in the lobby")),
    ("**WIN** | victory royale", ("WIN", "victory royale")),
    ("DEAD: spectating a teammate", ("DEAD", "spectating a teammate")),
    ("I see a desktop with a browser", ("OTHER", "I see a desktop with a browser")),
    ("", ("OTHER", "")),
])
def test_parse_scene(raw, want):
    assert parse_scene(raw) == want


def test_shrink_to_1280():
    small = Image.open(io.BytesIO(shrink(jpeg())))
    assert small.size == (1280, 720)
    already = jpeg(800, 450)
    assert shrink(already) is already


# ---- constant watch runs in locked in ----

async def test_watch_on_locks_in_and_off_goes_back():
    g, app, brain, voice = make_garbis()
    g.set_switch("constant_watch", True)
    await idle(g)
    assert brain.mode == "high" and voice.spoken == [config.SWITCHING_LINES["high"]]
    g.set_switch("constant_watch", False)
    await idle(g)
    assert brain.switched == ["high", "low"]


async def test_watch_in_locked_in_already_stays_there():
    brain = FakeBrain()
    brain.mode = "high"
    g, app, _, voice = make_garbis(brain)
    g.set_switch("constant_watch", True)
    g.set_switch("constant_watch", False)
    await idle(g)
    assert brain.switched == []


async def test_locking_out_turns_watch_off():
    g, app, brain, voice = make_garbis()
    g.set_switch("constant_watch", True)
    await idle(g)
    await hear(g, "garbis lock out")
    await idle(g)
    assert brain.mode == "low" and not g.switches["constant_watch"]
    assert voice.spoken[-2:] == [config.SWITCHING_LINES["low"], config.WATCH_MODE_OFF_LINE]
    assert brain.switched == ["high", "low"]                      # no switching back and forth after


# ---- scene looks ----

async def test_tick_looks_at_a_shrunk_screenshot():
    g, app, brain, voice, w = await watching()
    w.state = ""
    await w.tick()
    assert len(brain.scene_images) == 1 and Image.open(io.BytesIO(brain.scene_images[0])).width == 1280
    await w.tick()
    assert len(brain.scene_images) == 1                           # not again for SCENE_EVERY_S


@pytest.mark.parametrize("why", ["stale", "low", "doesnt_fit", "off"])
async def test_tick_doesnt_look(why):
    g, app, brain, voice, w = await watching()
    if why == "stale":
        g.screenshot_at = time.monotonic() - config.SCENE_MAX_AGE_S - 1
    elif why == "low":
        brain.mode = "low"
    elif why == "doesnt_fit":
        brain.fits = False
    else:
        g.switches["constant_watch"] = False
    await w.tick()
    assert brain.scene_images == []


async def test_filler_waits_for_its_gap_and_isnt_remembered():
    g, app, brain, voice, w = await watching()
    w.next_filler_at = time.monotonic() + 100
    await w.on_scene("PLAYING", "looting a house")
    assert voice.spoken == []
    w.next_filler_at = 0.0
    await w.on_scene("PLAYING", "looting a house")
    await idle(g)
    assert voice.spoken == ["Nice one."] and "looting a house" in brain.texts[-1]
    assert brain.remembered == [] and w.next_filler_at - time.monotonic() >= config.FILLER_MIN_S - 1
    assert g.followup_until == 0.0                                # no conversation window after a comment


async def test_chatty_gap_is_short():
    g, app, brain, voice, w = await watching(chatty=True)
    await w.on_scene("PLAYING", "driving")
    await idle(g)
    assert abs(w.next_filler_at - time.monotonic() - config.FILLER_CHATTY_S) < 1


async def test_menus_and_other_stay_quiet():
    g, app, brain, voice, w = await watching()
    await w.on_scene("MENU", "in the lobby")
    await w.on_scene("OTHER", "a browser")
    await idle(g)
    assert voice.spoken == []


async def test_win_and_death_skip_the_cooldown():
    g, app, brain, voice, w = await watching()
    w.next_filler_at = time.monotonic() + 500
    await w.on_scene("WIN", "victory royale")
    await idle(g)
    assert voice.spoken == ["Nice one."] and "I just won" in brain.texts[-1]
    await w.on_scene("WIN", "victory royale")                     # still the same win: once
    await idle(g)
    assert len(voice.spoken) == 1


async def test_never_over_me():
    g, app, brain, voice, w = await watching()
    g.mic_speaking = True
    await w.on_scene("PLAYING", "looting")
    await idle(g)
    assert voice.spoken == []


async def test_garbis_quiet_pauses_comments():
    g, app, brain, voice, w = await watching()
    await hear(g, "garbis quiet")
    await idle(g)
    assert voice.spoken == [config.WATCH_QUIET_LINES["high"]] and g.switches["constant_watch"]
    g.followup_until = 0.0
    await w.on_scene("PLAYING", "looting")
    await w.on_scene("PLAYING", "looting")
    await idle(g)
    assert voice.spoken == [config.WATCH_QUIET_LINES["high"]]


async def test_stopping_a_comment_pauses_them_too():
    g, app, brain, voice, w = await watching()
    brain.gate = asyncio.Event()
    task = asyncio.ensure_future(w.on_scene("PLAYING", "looting"))
    await until(lambda: g.turn is not None)
    await hear(g, "stop")
    brain.gate.set()
    await task
    await idle(g)
    assert g.watch_quiet_until > time.monotonic() + config.WATCH_QUIET_S - 5


# ---- chatty by himself ----

async def test_a_long_fight_turns_chatty_on_and_calm_turns_it_off():
    g, app, brain, voice, w = await watching()
    w.next_filler_at = time.monotonic() + 500
    for _ in range(config.CHATTY_FIGHT_LOOKS):
        await w.on_scene("FIGHT", "build fight")
    assert g.switches["chatty"] and g.chatty_auto
    assert voice.spoken == []                                     # silently
    g.chatty_busy_at = time.monotonic() - config.CHATTY_CALM_S - 1
    await w.tick()
    assert not g.switches["chatty"]


async def test_fight_doesnt_override_my_off():
    g, app, brain, voice, w = await watching()
    g.set_switch("chatty", False, by="app")
    for _ in range(config.CHATTY_FIGHT_LOOKS):
        await w.on_scene("FIGHT", "build fight")
    assert not g.switches["chatty"]


async def test_i_need_help_turns_chatty_on_and_he_still_answers():
    g, app, brain, voice = make_garbis()
    g.set_switch("chatty", False, by="app")                       # even right after I turned it off
    await hear(g, "garbis i need help here")
    await idle(g)
    assert g.switches["chatty"] and g.chatty_auto
    assert brain.texts == ["garbis i need help here"]


async def test_chill_out_turns_chatty_off():
    g, app, brain, voice = make_garbis(switches={"chatty": True})
    await hear(g, "garbis chill out")
    await idle(g)
    assert not g.switches["chatty"] and voice.spoken == [config.SWITCH_LINES[("chatty", False)]["low"]]


async def test_chatty_makes_the_followup_window_longer():
    g, app, brain, voice = make_garbis(switches={"chatty": True})
    await hear(g, "hey garbis how are you")
    await idle(g)
    window = g.followup_until - g.last_turn_end
    assert window == pytest.approx(config.FOLLOWUP_SECONDS * config.CHATTY_FOLLOWUP_X)


async def test_filler_waits_for_a_lull_in_talking():
    # 2026-12-10: "You holding a balloon?" landed between my callouts to a friend mid-fight
    g, app, brain, voice, w = await watching()
    g.last_talk_at = time.monotonic()                        # someone just talked (mic or call)
    await w.comment(config.WATCH_COMMENT_PROMPT, "looting")
    await asyncio.sleep(0.05)
    assert voice.spoken == []
    g.last_talk_at = time.monotonic() - config.WATCH_LULL_S - 1
    await w.comment(config.WATCH_COMMENT_PROMPT, "looting")
    await idle(g)
    assert voice.spoken == ["Nice one."]


async def test_events_dont_wait_for_a_lull():
    g, app, brain, voice, w = await watching()
    g.last_talk_at = time.monotonic()
    await w.comment(config.WATCH_EVENT_PROMPTS["WIN"], "victory royale", event=True)
    await idle(g)
    assert voice.spoken == ["Nice one."]


async def test_comments_dont_repeat_earlier_ones():
    g, app, brain, voice, w = await watching()
    g.last_talk_at = -1e9
    await w.comment(config.WATCH_COMMENT_PROMPT, "looting")
    await idle(g)
    assert g.recent_comments == ["Nice one."]
    g.last_turn_end = -1e9                                   # past the gap after his last line
    await w.comment(config.WATCH_COMMENT_PROMPT, "looting")
    await idle(g)
    assert "You already said: Nice one." in brain.texts[-1]


async def test_watch_reloads_vision_at_a_quiet_moment():
    g, app, brain, voice, w = await watching()
    brain.refresh_due = True
    g.last_turn_end = -1e9
    w.last_look, w.next_filler_at = -1e9, time.monotonic() + 600     # a look, no comment due
    await w.tick()
    assert brain.refreshed == 1
