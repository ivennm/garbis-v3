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
    w.fortnite, w.fortnite_at = True, time.monotonic()      # the Fortnite check said yes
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


# ---- is it Fortnite? (2026-12-14) ----

async def test_a_movie_the_scene_look_calls_fight_is_just_other():
    """The Sonic movie: "FIGHT | Sonic and friends dodging laser beams" turned chatty on and let callouts through."""
    g, app, brain, voice, w = await watching()
    w.fortnite = False                                            # the check said no
    for _ in range(config.CHATTY_FIGHT_LOOKS + 1):
        await w.on_scene("FIGHT", "Sonic dodging laser beams")
    await w.on_scene("DEAD", "a character falls")
    await asyncio.sleep(0.05)
    assert w.state == "OTHER" and not g.switches["chatty"] and voice.spoken == []


async def test_tick_checks_for_fortnite_first_then_every_so_often():
    g, app, brain, voice, w = await watching()
    w.fortnite, w.fortnite_at = False, -1e9                       # watch just turned on: not checked yet
    brain.in_fortnite = "No."                                     # (from off, one no keeps it off)
    await w.tick()
    assert len(brain.game_checks) == 1 and not w.in_fortnite()
    w.last_look = -1e9
    g.screenshot_at = time.monotonic()
    await w.tick()
    assert len(brain.game_checks) == 1                            # not due again for FORTNITE_CHECK_S
    w.fortnite_at -= config.FORTNITE_CHECK_S
    w.last_look = -1e9
    brain.in_fortnite = "YES"
    await w.tick()
    assert len(brain.game_checks) == 2 and w.in_fortnite()


async def test_going_from_a_movie_into_a_match_checks_right_away():
    g, app, brain, voice, w = await watching()
    w.state, w.fortnite, w.fortnite_at = "OTHER", False, time.monotonic() - 20   # checked 20 s ago: a movie
    brain.in_fortnite = "YES"
    brain.scenes = ["PLAYING | gliding over blue trees"]
    await w.tick()
    assert len(brain.game_checks) == 1 and w.in_fortnite() and w.state == "PLAYING"


async def test_one_no_in_a_match_isnt_enough_to_stop():
    """One look in a match can say no (knocked, mid-loot): it asks again at the next look, off after two."""
    g, app, brain, voice, w = await watching()
    brain.in_fortnite = "NO"
    await w.check_fortnite(b"jpg")
    assert w.in_fortnite() and w.fortnite_nos == 1
    brain.in_fortnite = "YES"
    await w.check_fortnite(b"jpg")
    assert w.in_fortnite() and w.fortnite_nos == 0
    brain.in_fortnite = "NO"
    await w.check_fortnite(b"jpg")
    w.last_look = -1e9
    g.screenshot_at = time.monotonic()
    await w.tick()                                                # the second no comes at the next look, not in 30 s
    assert not w.in_fortnite() and len(brain.game_checks) == 4


async def test_an_answer_that_isnt_yes_or_no_keeps_the_last_one():
    g, app, brain, voice, w = await watching()
    brain.in_fortnite = ""                                        # a screen question had the vision model
    await w.check_fortnite(b"jpg")
    assert w.in_fortnite()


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


async def test_each_comment_has_another_angle():
    g, app, brain, voice, w = await watching()
    brain.replies = ["Nice one.", "Check that barn first."]
    for _ in range(2):
        g.last_talk_at = g.last_turn_end = -1e9
        w.next_filler_at = 0.0
        await w.on_scene("PLAYING", "looting in a barn")
        await idle(g)
    assert config.WATCH_ANGLES[0] in brain.texts[-2] and config.WATCH_ANGLES[1] in brain.texts[-1]
    assert "looting in a barn" in brain.texts[-1] and "already said" not in brain.texts[-1]


async def test_a_simile_is_dropped_and_the_next_look_tries_again():
    g, app, brain, voice, w = await watching()
    brain.replies = ["You’re looting like you know where the drops are."]
    g.last_talk_at = -1e9
    await w.on_scene("PLAYING", "looting in a barn")
    await idle(g)
    assert voice.spoken == [] and g.recent_comments == []
    assert w.next_filler_at <= time.monotonic() and w.angle == 1


async def test_a_scrap_after_a_dropped_sentence_is_dropped():
    g, app, brain, voice, w = await watching()
    brain.replies = ["Looting an ammo box on the roof.", "Got it."]
    g.last_talk_at = -1e9
    await w.on_scene("PLAYING", "looting an ammo box on the roof")
    await idle(g)
    assert voice.spoken == []


async def test_a_simile_now_and_then_is_fine():
    g, app, brain, voice, w = await watching()
    line = "You’re looting like you know where the drops are."
    brain.replies = [line]
    g.last_talk_at, g.since_simile = -1e9, config.SIMILE_EVERY
    await w.on_scene("PLAYING", "looting in a barn")
    await idle(g)
    assert voice.spoken == [line] and g.since_simile == 0


async def test_a_copied_example_isnt_a_scene():
    g, app, brain, voice, w = await watching()
    assert parse_scene("PLAYING | " + config.SCENE_EXAMPLES[0]) == ("PLAYING", "")
    assert parse_scene("MENU | " + config.SCENE_EXAMPLES[1]) == ("MENU", "")
    g.last_talk_at = -1e9
    await w.on_scene("PLAYING", "")
    await idle(g)
    assert voice.spoken == []


async def test_watch_reloads_vision_at_a_quiet_moment():
    g, app, brain, voice, w = await watching()
    brain.refresh_due = True
    g.last_turn_end = -1e9
    w.last_look, w.next_filler_at = -1e9, time.monotonic() + 600     # a look, no comment due
    await w.tick()
    assert brain.refreshed == 1


async def test_hud_crops_only_during_a_fortnite_match():
    # 2026-12-25: the app grabbed the whole screen every 750 ms while I was just browsing
    g, app, brain, voice, w = await watching()
    g.hud_wanted = w.in_fortnite
    w.sync_hud()
    await asyncio.sleep(0.05)
    assert app.of("hud_crops")[-1]["boxes"]
    n = len(app.of("hud_crops"))
    w.sync_hud()
    await asyncio.sleep(0.05)
    assert len(app.of("hud_crops")) == n                          # nothing changed: nothing sent
    w.fortnite_at -= config.FORTNITE_CHECK_MAX_AGE_S + 1          # the last yes is too old
    w.sync_hud()
    await asyncio.sleep(0.05)
    assert app.of("hud_crops")[-1]["boxes"] == []
    g._post_hud()                                                 # an app connecting outside a match
    await asyncio.sleep(0.05)
    assert app.of("hud_crops")[-1]["boxes"] == []
