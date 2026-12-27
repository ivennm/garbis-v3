"""2026-12-10: danger callouts from HUD reads (callouts.py, watch.py on_hud; BIG_UPDATE_PLAN.md §2.2-2.3, phase 5)."""
import asyncio
import time

import pytest

from garbis_server import config
from garbis_server.callouts import Callouts, Event, Hud, best, line_for
from garbis_server.watch import Watcher

from fakes import FakeBrain, make_garbis


def keys(events):
    return [(e.key, e.level) for e in events]


def read(c, t, **kw):
    return c.update(Hud(t=t, **kw))


# ---- severity rules ----
def test_low_health_said_once_then_again_when_worse():
    c = Callouts()
    assert keys(read(c, 0, health=100, shield=0, heals=2)) == []
    assert read(c, 1, health=28, shield=0, heals=2) == []          # one read could be a stray: wait for a second
    ev = read(c, 1.75, health=28, shield=0, heals=2)
    assert ("health", 1) in keys(ev)
    for e in ev:
        c.mark_said(e)
    assert read(c, 2, health=25, shield=0, heals=2) == []          # same level: once
    read(c, 3, health=10, shield=0, heals=2)
    assert ("health", 2) in keys(read(c, 3.75, health=10, shield=0, heals=2))   # worse: always


def test_healing_resets_it():
    c = Callouts()
    read(c, 0, health=20, shield=0, heals=1)
    for e in read(c, 0.5, health=20, shield=0, heals=1):
        c.mark_said(e)
    read(c, 1, health=80, shield=0, heals=1)                         # healed up
    read(c, 2, health=20, shield=0, heals=1)
    assert ("health", 1) in keys(read(c, 2.5, health=20, shield=0, heals=1))


def test_no_heals_outranks_and_covers_low_health():
    c = Callouts()
    read(c, 0, health=25, shield=0, heals=0)
    ev = read(c, 0, health=25, shield=0, heals=0)
    top = best(ev, 0)
    assert (top.key, top.level) == ("no_heals", 1)
    c.mark_said(top)
    assert read(c, 1, health=24, shield=0, heals=0) == []          # "you're low" is covered by it


def test_big_damage_in_two_seconds():
    c = Callouts()
    read(c, 0.0, health=100, shield=100, heals=3)
    assert read(c, 0.5, health=100, shield=80, heals=3) == []       # chip damage
    assert read(c, 1.5, health=100, shield=30, heals=3) == []       # one read could be a stray
    ev = read(c, 1.9, health=100, shield=30, heals=3)
    assert ("damage", 1) in keys(ev)
    for e in ev:
        c.mark_said(e)
    assert ("damage", 1) not in keys(read(c, 2.0, health=60, shield=0, heals=3))   # still the same fight


def test_shield_breaks():
    c = Callouts()
    read(c, 0, health=100, shield=40)
    assert read(c, 5, health=100, shield=0) == []
    assert ("shield", 1) in keys(read(c, 5.75, health=100, shield=0))
    assert read(c, 6.5, health=100, shield=0) == []                # still broken: said once


def test_gliding_in_with_no_shield_isnt_a_break():
    """2026-12-13 00:09 (data/screens/2026-12-13_000938.jpg): gliding in with no shield, the trees under me showed
    through the empty bar as a stray 7, then 0 -> "Shield's down", twice."""
    c = Callouts()
    for t, shield in enumerate([0, 7, 0, 0, 5, 0, 0]):
        assert read(c, t, health=100, shield=shield) == []


def test_one_stray_low_read_isnt_a_callout():
    """A single read of a movie frame or a menu flicker: no "you're nearly dead"."""
    c = Callouts()
    for t, hp in enumerate([100, 12, 100, 9, 100]):                # "taking damage" needs two reads too
        assert read(c, t, health=hp, shield=0, heals=2) == []
    assert read(c, 9, teammates={"Christy": (None, True)}) == []


def test_storm_and_ammo_and_teammates():
    c = Callouts()
    assert ("storm", 1) in keys(read(c, 0, outside_zone=True, in_storm=False, storm_s=25))
    assert ("storm", 2) in keys(read(c, 1, outside_zone=True, in_storm=True, storm_s=0))
    assert ("ammo", 1) in keys(read(c, 2, ammo=5))
    read(c, 3, teammates={"Christy": (None, True)})
    ev = read(c, 3, teammates={"Christy": (None, True)})
    assert ("mate:Christy", 2) in keys(ev)
    assert line_for(best(ev, 3), "high") in [l.format(name="Christy") for l in config.CALLOUT_LINES[("mate", 2)]["high"]]


def test_unread_fields_never_fire():
    assert Callouts().update(Hud()) == []


def test_old_news_is_dropped():
    assert best([Event("health", 1, 0.0)], now=config.CALLOUT_STALE_S + 0.5) is None


def test_my_danger_beats_a_teammate():
    ev = [Event("mate:Christy", 2, 0.0), Event("health", 1, 0.0), Event("ammo", 2, 0.0)]
    assert best(ev, 0.0).key == "health"


def test_every_ranked_event_has_lines_in_both_modes():
    assert set(config.CALLOUT_RANK) == set(config.CALLOUT_LINES)
    for lines in config.CALLOUT_LINES.values():
        assert lines["low"] and lines["high"]


# ---- through Garbis ----
async def until(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out waiting")
        await asyncio.sleep(0.005)


def watching(**switches):
    brain = FakeBrain()
    brain.mode = "high"
    g, app, _, voice = make_garbis(brain, switches={"constant_watch": True, **switches})
    w = Watcher(g, has_app=lambda: True)
    w.state = "PLAYING"
    w.fortnite, w.fortnite_at = True, time.monotonic()      # the Fortnite check said yes
    return g, app, brain, voice, w


async def test_callout_is_spoken_right_away_without_the_llm():
    g, app, brain, voice, w = watching()
    await w.on_hud(Hud(health=100, shield=0, heals=0))
    await w.on_hud(Hud(health=20, shield=0, heals=0))
    await w.on_hud(Hud(health=20, shield=0, heals=0))
    await until(lambda: g.turn is None and voice.spoken)
    assert voice.spoken[0] in config.CALLOUT_LINES[("no_heals", 1)]["high"]
    assert brain.texts == [] and brain.remembered == []           # no LLM, not remembered
    await w.on_hud(Hud(health=19, shield=0, heals=0))
    await asyncio.sleep(0.05)
    assert len(voice.spoken) == 1                                 # said once


async def test_no_callouts_unless_the_fortnite_check_said_yes():
    """2026-12-14: "you're nearly dead" / "teammate's down" during the Sonic movie."""
    g, app, brain, voice, w = watching()
    w.fortnite = False                                            # the check said no: a movie
    for _ in range(3):
        await w.on_hud(Hud(health=10, shield=0, heals=0, teammates={"": (None, True)}))
    w.fortnite, w.fortnite_at = True, time.monotonic() - config.FORTNITE_CHECK_MAX_AGE_S - 1   # yes, but too old
    for _ in range(3):
        await w.on_hud(Hud(health=10, shield=0, heals=0))
    await asyncio.sleep(0.05)
    assert voice.spoken == []


async def test_no_callouts_in_the_lobby_or_when_quiet_or_watch_off():
    g, app, brain, voice, w = watching()
    w.state = "MENU"
    await w.on_hud(Hud(health=10, shield=0, heals=0))
    w.state = "PLAYING"
    g.watch_quiet_until = time.monotonic() + 60
    await w.on_hud(Hud(health=10, shield=0, heals=0))
    g.watch_quiet_until = 0.0
    g.switches["constant_watch"] = False
    await w.on_hud(Hud(health=5, shield=0, heals=0))
    await asyncio.sleep(0.05)
    assert voice.spoken == []


async def test_callout_never_starts_over_me_and_is_dropped_when_stale(monkeypatch):
    monkeypatch.setattr(config, "CALLOUT_WAIT_S", 0.05)
    g, app, brain, voice, w = watching()
    g.mic_speaking = True                                         # I'm mid-sentence
    await w.on_hud(Hud(health=10, shield=0, heals=2))
    await asyncio.sleep(0.05)
    assert voice.spoken == []


async def test_opening_the_map_doesnt_let_callouts_repeat():
    g, app, brain, voice, w = watching()
    w.callouts.said["health"] = 1
    await w.on_scene("MENU", "map screen")                         # the in-game map
    await w.on_scene("PLAYING", "running")
    assert w.callouts.said == {"health": 1}
    await w.on_scene("MENU", "lobby")
    await w.on_scene("MENU", "lobby")                              # really back in the lobby
    assert w.callouts.said == {}


# ---- HUD crops on the wire (phase 5 transport) ----
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 20


def test_hud_frame_round_trip():
    from garbis_server import protocol
    crops = {"health": PNG, "shield": PNG + b"y"}
    assert protocol.parse_hud(protocol.pack_hud(crops)) == crops
    assert protocol.parse_hud(protocol.pack_hud({})) == {}


@pytest.mark.parametrize("bad", [b"", bytes([0x04]), bytes([0x03, 0]), bytes([0x04, 1, 3]) + b"abc",
                                 bytes([0x04, 1, 1]) + b"a" + (5).to_bytes(4, "little") + b"notpn"])
def test_bad_hud_frames_are_dropped(bad):
    from garbis_server import protocol
    assert protocol.parse_hud(bad) is None


async def test_hud_crops_go_through_the_reader_to_the_watcher(monkeypatch):
    g, app, brain, voice, w = watching()
    g.on_hud_read = w.on_hud
    g.hud_reader = lambda crops: Hud(health=10, shield=0, heals=0) if "health" in crops else None
    g.on_hud({"health": PNG})
    g.on_hud({"health": PNG})
    await until(lambda: voice.spoken)
    assert voice.spoken[0] in config.CALLOUT_LINES[("no_heals", 2)]["high"]


async def test_app_is_told_which_boxes_to_send(monkeypatch):
    monkeypatch.setattr(config, "HUD_READER", False)          # no measured boxes: the configured ones
    monkeypatch.setattr(config, "HUD_BOXES", [{"id": "health", "x": 0.1, "y": 0.9, "w": 0.1, "h": 0.02}])
    brain = FakeBrain()
    brain.mode = "high"
    g, app, _, _ = make_garbis(brain)
    g.set_switch("constant_watch", True)
    await asyncio.sleep(0.05)
    assert app.of("hud_crops")[-1]["boxes"] == config.HUD_BOXES
    g.set_switch("constant_watch", False)
    await asyncio.sleep(0.05)
    assert app.of("hud_crops")[-1]["boxes"] == []


def test_hud_frame_matches_the_app():
    # the same bytes app/src/renderer/src/net/net.test.ts expects from packHud
    from garbis_server import protocol
    frame = bytes([0x04, 1, 2, 104, 112, 6, 0, 0, 0, 0x89, 0x50, 0x4E, 0x47, 1, 2])
    assert protocol.parse_hud(frame) == {"hp": bytes([0x89, 0x50, 0x4E, 0x47, 1, 2])}


def test_infinite_invasion_banner_said_once_per_invasion():
    # 2026-12-10: "when the infinites arrive, have garbis say 'oh no the infinites that we hate'"
    c = Callouts()
    events = read(c, 0, health=100, banner="infinites")
    assert keys(events) == [("infinites", 1)]
    for e in events:
        c.mark_said(e)
    assert read(c, 0.75, health=100, banner="infinites") == []          # still up a few reads: once
    assert read(c, 5, health=100) == []
    assert read(c, 30, health=100, banner="infinites") == []            # back within a minute: same invasion
    read(c, 100, health=100)                                            # gone over a minute
    assert keys(read(c, 101, health=100, banner="infinites")) == [("infinites", 1)]


def test_infinites_lines_keep_the_one_asked_for():
    for mode in ("low", "high"):
        options = config.CALLOUT_LINES[("infinites", 1)][mode]
        assert options[0] == "Oh no, the Infinites that we hate." and len(options) > 1
        assert line_for(Event("infinites", 1, 0.0), mode) in options
