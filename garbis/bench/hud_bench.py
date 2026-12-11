"""
The Fortnite HUD reader (server/garbis_server/hud.py) on real screenshots: data/screens/*.jpg, saved with
"garbis, save a screenshot" (1920 px wide, as the app sends them). Crops each one with hud.BOXES the way the app
does and prints what it reads, next to what Fortnite showed (EXPECTED, by file name) when known.
Re-run after a Fortnite update or a HUD scale change. Usage (from server/):
    .venv/bin/python ../bench/hud_bench.py
2026-12-10: 17/17 known right (within 3), menus and loading screens read as nothing.
"""
import glob, io, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../server"))
from PIL import Image
from garbis_server import config, hud

# file stem -> (health, shield, knocked, teammate (value, knocked) or None); None for "not the HUD".
# Spectating frames show the teammate's bars (constant watch skips them: scene state DEAD).
EXPECTED = {
    "2026-12-10_194400": (100, 0, False, None), "2026-12-10_194434": (100, 80, False, None),
    "2026-12-10_194554": None, "2026-12-10_194603": (100, 0, False, (100, False)),
    "2026-12-10_194636": (100, 0, False, (100, False)), "2026-12-10_194647": (100, 0, False, (100, False)),
    "2026-12-10_194823": (100, 20, False, (100, False)), "2026-12-10_194927": (1, 0, False, (100, False)),
    "2026-12-10_194935": (None, None, True, (100, False)), "2026-12-10_195005": (30, 38, False, (100, False)),
    "2026-12-10_195026": (54, 100, False, (100, False)), "2026-12-10_195139": (100, 100, False, (100, False)),
    "2026-12-10_195158": (100, 100, False, (100, False)), "2026-12-10_195258": (100, 55, False, (55, True)),
    "2026-12-10_195453": (100, 100, False, (100, False)), "2026-12-10_195459": (100, 100, False, (100, False)),
    "2026-12-10_195725": None, "2026-12-10_195731": None, "2026-12-10_195758": None,
}


def crops_of(path):
    im = Image.open(path).convert("RGB")
    w, h = im.size
    out = {}
    for b in hud.BOXES:
        box = (round(b["x"] * w), round(b["y"] * h), round((b["x"] + b["w"]) * w), round((b["y"] + b["h"]) * h))
        buf = io.BytesIO()
        im.crop(box).save(buf, "PNG")
        out[b["id"]] = buf.getvalue()
    return out


def close(a, b):
    return a == b or (a is not None and b is not None and abs(a - b) <= 3)


right = known = 0
for path in sorted(glob.glob(str(config.DATA_DIR / "screens" / "*.jpg"))):
    stem = os.path.basename(path)[:-4]
    h = hud.read(crops_of(path))
    got = None if h is None else (h.health, h.shield, h.knocked, next(iter(h.teammates.values()), None))
    want = EXPECTED.get(stem, "?")
    ok = "  "
    if want != "?":
        known += 1
        good = (got is None and want is None) or (got is not None and want is not None and close(got[0], want[0])
                and close(got[1], want[1]) and got[2] == want[2]
                and (got[3] is None) == (want[3] is None)
                and (want[3] is None or (close(got[3][0], want[3][0]) and got[3][1] == want[3][1])))
        right += good
        ok = "ok" if good else "XX"
    print(f"{ok} {stem}  read {got}  want {want}")
print(f"{right}/{known} right")
