"""
Fortnite HUD reader (2026-12-10, BIG_UPDATE_PLAN.md phase 3): health / shield / knocked, mine and a teammate's,
from the bar crops the app sends (protocol.HUD, config.HUD_BOXES). No OCR: Fortnite's bars are flat colours over a
dark see-through track, so the filled length is the value (measured on 19 of my screenshots at 1920 x 804, my
3440 x 1440 ultrawide scaled: shield 38 read as 36, health 30 as 30, health 54 as 54, shield 80 as 79).

    green (yellow tip)   health
    blue                 shield
    pinkish red          knocked (the bar is the knock health then), mine or a teammate's

A crop is a thin band through the middle of one bar, from the bar's left end to its right end, so the fill fraction
is the value. A band where most columns are neither a bar colour nor the dark track isn't a bar (menus, the map, a
loading screen): no reading. Heals, ammo and the storm aren't read yet (None: no callouts for them).
One more crop isn't a bar: the big banner at the top (banner(), "INFINITE INVASION" -> "Oh no, the Infinites").
"""
import io
from typing import Optional

from . import config
from .callouts import Hud

# Fractions of the main monitor (measured on the 1920 x 804 frames the app sends; the app crops at full resolution).
_W, _H = 1920, 804


def _box(box_id: str, x0: int, y0: int, x1: int, y1: int) -> dict:
    return {"id": box_id, "x": x0 / _W, "y": y0 / _H, "w": (x1 - x0) / _W, "h": (y1 - y0) / _H}


BOXES = [
    _box("shield", 49, 716, 304, 723),
    _box("health", 49, 740, 304, 751),
    _box("mate1", 49, 666, 207, 673),     # duos: the one teammate; squads add rows above (not measured yet)
    _box("banner", 820, 135, 1120, 210),  # the middle of the big top-centre banner ("INFINITE INVASION")
]


def _kind(r: int, g: int, b: int) -> str:
    if r > 120 and g < 60 and 45 < b < 0.6 * r:     # knocked: (220, 30, 84); purple menus have b close to r
        return "red"
    if b > 170 and g > 110 and r < 70:
        return "blue"
    if g > 140 and b < 100 and r < 180:
        return "green"
    if r > 190 and g > 190 and b < 90:
        return "tip"                         # the yellow end of a health bar
    if max(r, g, b) < 115:
        return "track"
    return "other"


_FILL = ("green", "blue", "red", "tip")


def read_bar(png: bytes, strict: bool = True, fill: tuple = _FILL) -> Optional[tuple[int, str]]:
    """(value 0-100, colour) for one bar crop, or None if it doesn't look like a bar. Colour is the bar's fill colour
    ("green", "blue", "red"), or "" when it's empty. strict=False skips the "is this a bar" check: for the shield,
    whose empty track is see-through light grey (any colour behind it), once the health bar proved the HUD is up."""
    from PIL import Image
    img = Image.open(io.BytesIO(png)).convert("RGB")
    w, h = img.size
    if w < 8 or h < 1:
        return None
    rows = sorted({h // 2, max(0, h // 2 - 1), min(h - 1, h // 2 + 1)})
    px = img.load()
    cols = []
    for x in range(w):
        kinds = [_kind(*px[x, y]) for y in rows]
        cols.append(max(set(kinds), key=kinds.count))
    if strict and sum(k == "other" for k in cols) > config.HUD_MAX_OTHER * w:
        return None
    filled = [k for k in cols if k in fill]
    colour = max((c for c in ("green", "blue", "red") if c in fill), key=lambda c: cols.count(c)) if filled else ""
    end = 0                                  # the fill runs from the left; small gaps are JPEG noise
    gap = 0
    for i, k in enumerate(cols):
        if k in fill:
            end, gap = i + 1, 0
        else:
            gap += 1
            if gap > max(3, w // 40):
                break
    # a real fill is one solid run; scenery through an empty see-through track is ragged (config.HUD_MIN_FILL)
    if end and sum(k in fill for k in cols[:end]) < config.HUD_MIN_FILL * end:
        return None
    return round(100 * end / w), colour


def banner(png: bytes) -> Optional[str]:
    """ "infinites" for the INFINITE INVASION banner (2026-12-10, one screenshot: 19:51:39): white letters on a deep
    indigo tint, with a pink and blue infinity ring around it. In that crop 45% indigo and 39% white; in my other
    18 screenshots at most 10% white (the lobby, with no indigo at all) and a night sky is all indigo, no white."""
    from PIL import Image
    img = Image.open(io.BytesIO(png)).convert("RGB").reduce(2)
    raw = img.tobytes()
    px = [(raw[i], raw[i + 1], raw[i + 2]) for i in range(0, len(raw), 3)]
    if not px:
        return None
    indigo = sum(1 for r, g, b in px if b >= 90 and r < 90 and g < 80 and b > 1.6 * max(r, g))
    white = sum(1 for r, g, b in px if r > 215 and g > 190 and b > 225)
    if indigo >= config.HUD_BANNER_INDIGO * len(px) and white >= config.HUD_BANNER_WHITE * len(px):
        return "infinites"
    return None


def read(crops: dict[str, bytes]) -> Optional[Hud]:
    """A Hud from the app's crops, or None when my health bar isn't on screen."""
    health = read_bar(crops["health"]) if "health" in crops else None
    if health is None:
        return None
    value, colour = health
    if value == 0:
        return None                          # never alive with 0 health: a dark screen, not the HUD
    hud = Hud(knocked=colour == "red")
    if not hud.knocked:
        hud.health = value
        shield = read_bar(crops["shield"], strict=False, fill=("blue",)) if "shield" in crops else None
        hud.shield = shield[0] if shield is not None else None   # grass behind an empty track isn't shield
    for box_id, png in crops.items():
        if not box_id.startswith("mate"):
            continue
        mate = read_bar(png)
        if mate is not None and mate[1] in ("green", "red"):
            hud.teammates[config.HUD_MATE_NAMES.get(box_id, "")] = (mate[0], mate[1] == "red")
    if "banner" in crops:
        hud.banner = banner(crops["banner"])
    return hud
