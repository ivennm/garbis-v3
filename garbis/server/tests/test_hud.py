"""2026-12-10: the Fortnite HUD reader (hud.py, phase 3) on painted bars in the colours measured from real
screenshots (those stay out of git; bench/hud_bench.py checks the reader on them)."""
import asyncio
import io
import time

import pytest
from PIL import Image

from garbis_server import config, hud
from garbis_server.callouts import Hud
from garbis_server.watch import Watcher

from fakes import FakeBrain, FakeVoices, make_garbis

GREEN, BLUE, RED, TIP = (100, 203, 50), (14, 171, 238), (220, 30, 84), (236, 254, 30)
TRACK, GRASS, MENU = (70, 60, 50), (120, 130, 45), (200, 40, 200)


def bar(value, colour, back=TRACK, width=255, height=7, tip=False):
    img = Image.new("RGB", (width, height), back)
    end = round(width * value / 100)
    if end:
        img.paste(colour, (0, 0, end, height))
        if tip:
            img.paste(TIP, (max(0, end - 3), 0, end, height))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


@pytest.mark.parametrize("value", [1, 30, 54, 100])
def test_health_values(value):
    h = hud.read({"health": bar(value, GREEN, tip=True), "shield": bar(0, BLUE, back=GRASS)})
    assert abs(h.health - value) <= 2 and h.shield == 0 and not h.knocked


def test_scenery_through_an_empty_shield_isnt_shield():
    """2026-12-13 00:09, gliding over Weeping Waters with no shield: blue trees under the see-through track read as a
    ragged 7 ("obbbbbobbbooboo..."), then 0 -> "Shield's down". A real fill is one solid run."""
    img = Image.new("RGB", (255, 7), GRASS)
    for x in range(0, 70, 3):                                     # blue leaves between grass, not a solid fill
        img.paste(BLUE, (x, 0, x + 2, 7))
    out = io.BytesIO()
    img.save(out, "PNG")
    h = hud.read({"health": bar(100, GREEN, tip=True), "shield": out.getvalue()})
    assert h.health == 100 and h.shield is None


def test_shield_reads_only_blue():
    h = hud.read({"health": bar(100, GREEN), "shield": bar(38, BLUE, back=GRASS)})
    assert abs(h.shield - 38) <= 2


def test_knocked_is_not_low_health():
    h = hud.read({"health": bar(98, RED), "shield": bar(0, BLUE)})
    assert h.knocked and h.health is None


def test_not_the_hud():
    assert hud.read({"health": bar(0, GREEN, back=MENU)}) is None            # a menu behind
    assert hud.read({"health": bar(0, GREEN)}) is None                        # a dark screen: health 0
    assert hud.read({}) is None


def test_teammate_bars():
    h = hud.read({"health": bar(100, GREEN), "mate1": bar(54, RED, width=158)})
    assert h.teammates == {"": (54, True)}
    h = hud.read({"health": bar(100, GREEN), "mate1": bar(25, GREEN, width=158)})
    assert h.teammates[""][1] is False and abs(h.teammates[""][0] - 25) <= 2


def test_boxes_are_fractions_inside_the_screen():
    for b in hud.BOXES:
        assert 0 <= b["x"] and b["x"] + b["w"] <= 1 and 0 <= b["y"] and b["y"] + b["h"] <= 1


async def test_teammate_gets_the_name_of_my_one_friend_on_the_call():
    voices = FakeVoices()
    voices.squad = lambda: ["Christy"]
    brain = FakeBrain()
    brain.mode = "high"
    g, app, _, voice = make_garbis(brain, switches={"constant_watch": True}, voices=voices)
    w = Watcher(g, has_app=lambda: True)
    w.state = "PLAYING"
    w.fortnite, w.fortnite_at = True, time.monotonic()
    await w.on_hud(Hud(teammates={"": (40, True)}))
    await w.on_hud(Hud(teammates={"": (40, True)}))               # a second read confirms it
    end = time.monotonic() + 2
    while not voice.spoken and time.monotonic() < end:
        await asyncio.sleep(0.01)
    assert "Christy" in voice.spoken[0]


async def test_no_callouts_while_spectating():
    brain = FakeBrain()
    brain.mode = "high"
    g, app, _, voice = make_garbis(brain, switches={"constant_watch": True})
    w = Watcher(g, has_app=lambda: True)
    w.state = "DEAD"
    await w.on_hud(Hud(health=10, shield=0))
    await asyncio.sleep(0.05)
    assert voice.spoken == []


def banner_crop(indigo=0.45, white=0.4, size=(300, 75)):
    """The INFINITE INVASION banner's colours (measured on the 2026-12-10 19:51:39 screenshot) in stripes."""
    w, h = size
    img = Image.new("RGB", size, (90, 130, 60))                 # grass behind it
    a, b = round(w * indigo), round(w * (indigo + white))
    img.paste((40, 30, 125), (0, 0, a, h))                       # the indigo tint
    img.paste((250, 235, 255), (a, 0, b, h))                     # the white-pink letters
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def test_infinite_invasion_banner():
    assert hud.banner(banner_crop()) == "infinites"
    assert hud.banner(banner_crop(indigo=1.0, white=0.0)) is None     # a night sky
    assert hud.banner(banner_crop(indigo=0.0, white=0.4)) is None     # white clouds / the lobby
    assert hud.banner(bar(100, GREEN)) is None


def test_banner_comes_with_the_hud_read():
    crops = {"health": bar(100, GREEN, tip=True), "banner": banner_crop()}
    assert hud.read(crops).banner == "infinites"
    assert hud.read({"health": bar(100, GREEN, tip=True)}).banner is None
