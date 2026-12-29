"""
My camera (2026-12-28): Garbis sees my face, and says something when I look sleepy.

    "garbis, watch my camera" / "stop watching my camera"       (a switch like chatty, off until I ask, saved)
    "garbis, how do I look?" / "what am I doing on camera?"     (one look, answered)

The picture comes from OBS (GetSourceScreenshot of my webcam source): OBS has the webcam open already, and nothing
new is needed in the app. No OBS, or a scene without the camera: he sees nothing. Pictures stay in RAM, are never
saved, and only go to my own machines.

FaceReader  a picture -> Face (how open the eyes and mouth are, smile, brows, head tilt): MediaPipe, ~18 ms of CPU.
Mood        faces over time -> "yawn" / "sleepy" / "laughing" / "frowning". No model: a blink, talking or looking
            down at the keyboard isn't sleepy, and my eyes are compared with my own normal.
Camera      the loop, the comments (through the watcher, so "garbis, quiet" holds), and my questions.

Why not ask the vision model for the mood: on 75 labelled faces qwen3.5:2b called nearly everyone SLEEPY, smiling
ones too. It does describe what I'm doing well, so it answers my questions.
"""
import asyncio
import base64
import io
import logging
import math
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional

from . import config
from .obs import ObsError

log = logging.getLogger(__name__)


# =========================================================
# A picture -> a face
# =========================================================
@dataclass
class Face:
    eyes: float             # how open (eye aspect ratio): ~0.05 shut, 0.2-0.4 open, depends on the person
    jaw: float = 0.0        # 0-1: mouth open
    smile: float = 0.0      # 0-1
    brows: float = 0.0      # 0-1: pulled down (a frown, but some calm faces are 0.6)
    down: float = 0.0       # degrees the head is tilted down


_LEFT, _RIGHT = (33, 160, 158, 133, 153, 144), (362, 385, 387, 263, 373, 380)      # corner, 2 top, corner, 2 bottom


class FaceReader:
    def __init__(self, path=config.CAMERA_MODEL):
        self.path = path
        self._model = None
        self._lock = threading.Lock()             # the loop and a question can come at once

    def load(self) -> bool:
        """~1 s the first time. False: not installed (tools/get_face_model.sh)."""
        with self._lock:
            return self._load()

    def _load(self) -> bool:
        if self._model is None:
            try:
                from mediapipe.tasks import python as mp_python
                from mediapipe.tasks.python import vision
                self._model = vision.FaceLandmarker.create_from_options(vision.FaceLandmarkerOptions(
                    base_options=mp_python.BaseOptions(model_asset_path=str(self.path)), num_faces=1,
                    output_face_blendshapes=True, output_facial_transformation_matrixes=True))
            except Exception as e:
                log.warning("camera: no face model (%s); run tools/get_face_model.sh", e)
        return self._model is not None

    def read(self, jpeg: bytes) -> Optional[Face]:
        """None: nobody there (or turned away)."""
        import mediapipe as mp
        import numpy as np
        from PIL import Image
        pixels = np.array(Image.open(io.BytesIO(jpeg)).convert("RGB"))
        with self._lock:
            got = self._model.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=pixels))
        if not got.face_landmarks:
            return None
        h, w = pixels.shape[:2]
        points = got.face_landmarks[0]

        def far(a: int, b: int) -> float:
            return math.hypot((points[a].x - points[b].x) * w, (points[a].y - points[b].y) * h)

        def opened(e) -> float:
            return (far(e[1], e[5]) + far(e[2], e[4])) / (2 * far(e[0], e[3]) or 1)
        shape = {s.category_name: s.score for s in got.face_blendshapes[0]}
        ahead = got.facial_transformation_matrixes[0][:3, 2]                  # where the nose points, y up
        return Face(eyes=(opened(_LEFT) + opened(_RIGHT)) / 2, jaw=shape["jawOpen"],
                    smile=(shape["mouthSmileLeft"] + shape["mouthSmileRight"]) / 2,
                    brows=(shape["browDownLeft"] + shape["browDownRight"]) / 2,
                    down=-math.degrees(math.asin(max(-1.0, min(1.0, float(ahead[1]))))))


# =========================================================
# Faces over time -> a mood
# =========================================================
def _middle(values, part: float = 0.5) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, int(len(s) * part))]


class Mood:
    """One face a second. add() returns what just became true, once: it's said again only after it stopped."""

    def __init__(self):
        self.normal: deque[Face] = deque(maxlen=config.CAMERA_NORMAL_LOOKS)      # awake faces: my own normal
        self.tilts: deque[float] = deque(maxlen=config.CAMERA_NORMAL_LOOKS)      # every face: where the camera sits
        self.recent: deque[tuple[float, Face]] = deque()
        self.since: dict[str, float] = {}         # what's going on now -> since when
        self.told: set[str] = set()
        self.yawns: deque[float] = deque(maxlen=5)
        self.last_at = -1e9
        self.now = ""                             # the mood for my questions

    def add(self, t: float, face: Optional[Face], talking: bool = False) -> Optional[str]:
        if t - self.last_at > config.CAMERA_GAP_S:            # the camera was off or away: nothing lasted through it
            self.since, self.told = {}, set()
            self.recent.clear()
        if face is None:
            return None
        self.last_at = t
        knows = len(self.normal) >= config.CAMERA_LEARN_LOOKS
        self.tilts.append(face.down)
        level = _middle(self.tilts) if len(self.tilts) >= config.CAMERA_LEARN_LOOKS else 0
        looking_down = face.down - level > config.CAMERA_DOWN_DEG
        shut = face.eyes < config.CAMERA_SHUT and not looking_down and face.smile < config.CAMERA_SMILE
        if not looking_down:                                  # eyes on the keyboard look half shut
            self.recent.append((t, face))
            if not shut:
                self.normal.append(face)
        while self.recent and t - self.recent[0][0] > config.CAMERA_DROOP_S:
            self.recent.popleft()
        droopy = (knows and t - self.recent[0][0] > config.CAMERA_DROOP_S * 0.8 if self.recent else False) and (
            _middle(f.eyes for _, f in self.recent) < config.CAMERA_DROOP * _middle((f.eyes for f in self.normal), 0.7))
        frown = knows and face.brows > _middle(f.brows for f in self.normal) + config.CAMERA_FROWN

        yawned = self._lasts("yawn", t, face.jaw > config.CAMERA_YAWN and face.smile < config.CAMERA_SMILE
                             and not talking, config.CAMERA_YAWN_S)
        if yawned:
            self.yawns.append(t)
        many = sum(t - y < config.CAMERA_YAWNS_S for y in self.yawns) >= 2
        asleep = self._lasts("shut", t, shut, config.CAMERA_SHUT_S)
        tired = self._lasts("droopy", t, droopy, 0)
        laughed = self._lasts("laughing", t, face.smile > config.CAMERA_SMILE and face.jaw > config.CAMERA_LAUGH_JAW,
                              config.CAMERA_LAUGH_S)
        frowned = self._lasts("frowning", t, frown, config.CAMERA_FROWN_S)
        self.now = ("eyes shut" if "shut" in self.told else "yawning" if "yawn" in self.told
                    else "sleepy" if droopy or many else "laughing" if "laughing" in self.told
                    else "smiling" if face.smile > config.CAMERA_SMILE else "frowning" if "frowning" in self.told else "")
        if asleep:
            return "asleep"
        if tired or (yawned and many):
            return "sleepy"
        return "yawn" if yawned else "laughing" if laughed else "frowning" if frowned else None

    def _lasts(self, what: str, t: float, on: bool, seconds: float) -> bool:
        if not on:
            self.since.pop(what, None)
            self.told.discard(what)
            return False
        if t - self.since.setdefault(what, t) < seconds or what in self.told:
            return False
        self.told.add(what)
        return True


# =========================================================
# What I said
# =========================================================
_LEAD = rf"^(?:(?:hey|yo|okay|ok|and|so|but|well) )*(?:{config.WAKE_WORD} )?(?:(?:can|could|do) you (?:tell me |tell )?)?"
_TAIL = rf"(?: (?:right now|now|today|tonight|to you|bro|dude|man|please|{config.WAKE_WORD}))*$"
_CAM = r"(?:on|in|through|from|with) (?:my |the )?(?:camera|webcam|cam|face ?cam)"
_ASK = re.compile(_LEAD + r"(?:how (?:do|am) i look(?:ing)?|do i (?:look|seem) (?:\w+ ){0,2}\w+|am i (?:smiling|yawning|frowning)|"
                  r"(?:see|look at) (?:me|my face)|what(?:s| is) (?:my|on my) face(?: (?:doing|saying))?|"
                  r"what am i (?:wearing|holding)(?: in my hands?)?)(?: " + _CAM + r")?" + _TAIL)
_ASK_CAM = re.compile(rf"\b(?:what|how|see|look|who|am i|do i)\b.* {_CAM}{_TAIL}|"
                      rf"\blook at (?:my |the )(?:camera|webcam|cam|face ?cam){_TAIL}")
_ASK_DOING = re.compile(_LEAD + r"what am i doing" + _TAIL)


def asks(text: str, in_game: bool = False) -> bool:
    """ "how do I look?" / "what am I doing on camera?". "What am I doing?" too, but in a match that's the game."""
    said = " ".join(re.sub(r"[^a-z ]+", " ", text.lower().replace("'", "").replace("’", "")).split())
    return bool(_ASK.search(said) or _ASK_CAM.search(said) or (not in_game and _ASK_DOING.search(said)))


# =========================================================
# The loop
# =========================================================
class Camera:
    def __init__(self, obs, garbis, watcher, has_app: Callable[[], bool], reader: Optional[FaceReader] = None):
        self.obs = obs
        self.g = garbis
        self.watcher = watcher
        self.has_app = has_app
        self.reader = reader or FaceReader()
        self.mood = Mood()
        self.source = ""
        self.shown = False                        # my camera is in the scene that's up
        self._checked = -1e9
        self._said = ""                           # the last problem logged (each one once)
        self.next_at = 0.0
        self.next_of: dict[str, float] = {}       # event -> when he may mention it again
        self._comment: Optional[asyncio.Task] = None

    @property
    def on(self) -> bool:
        return bool(self.g.switches.get("camera"))

    async def run(self):
        while True:
            await asyncio.sleep(config.CAMERA_EVERY_S)
            try:
                if self.on and self.has_app() and self.obs.connected.is_set():
                    await self.look()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._problem(str(e) or type(e).__name__)

    def _problem(self, what: str):
        if what != self._said:
            log.warning("camera: %s; trying again quietly", what)
        self._said = what

    # ---- the picture ----
    async def find(self) -> str:
        """My webcam's name in OBS: OBS_CAMERA, else a video device named like one (mine is "webcam"; "switch2" is a
        capture card), else the only one there is."""
        if config.OBS_CAMERA:
            return config.OBS_CAMERA
        inputs = (await self.obs.request("GetInputList")).get("inputs", [])
        names = [i["inputName"] for i in inputs if str(i.get("inputKind", "")).startswith(config.CAMERA_KINDS)]
        named = [n for n in names if re.search(r"cam(?:era)?\b", n.lower())]
        return named[0] if named else names[0] if len(names) == 1 else ""

    async def picture(self) -> Optional[bytes]:
        """None: no camera in OBS, or it isn't in the scene that's up (OBS turns it off then)."""
        now = time.monotonic()
        if now - self._checked >= config.CAMERA_CHECK_S or not self.shown:
            self.source = await self.find()
            self.shown = bool(self.source) and bool(
                (await self.obs.request("GetSourceActive", sourceName=self.source)).get("videoShowing"))
            self._checked = now
        if not self.shown:
            return None
        d = await self.obs.request("GetSourceScreenshot", sourceName=self.source, imageFormat="jpg",
                                   imageWidth=config.CAMERA_WIDTH, imageCompressionQuality=80)
        return base64.b64decode(d["imageData"].partition(",")[2])

    async def look(self):
        if not await asyncio.to_thread(self.reader.load):
            raise RuntimeError("no face model")
        jpeg = await self.picture()
        face = await asyncio.to_thread(self.reader.read, jpeg) if jpeg else None
        event = self.mood.add(time.monotonic(), face, talking=self.g.mic_speaking)
        self._said = ""
        if event:
            log.info("camera: %s (eyes %.2f, mouth %.2f)", event, face.eyes, face.jaw)
            self.happened(event)

    # ---- comments ----
    def happened(self, event: str):
        now = time.monotonic()
        busy = self._comment is not None and not self._comment.done()
        if (busy or now < self.next_of.get(event, 0) or now < self.g.watch_quiet_until
                or (now < self.next_at and event != "asleep")):
            return
        self._comment = self.g._spawn(self._say(event))

    async def _say(self, event: str):
        """Waits for a lull; a minute-old yawn isn't worth a word."""
        end = time.monotonic() + config.CAMERA_WAIT_S
        while not self.watcher._free(lull=event != "asleep"):
            if time.monotonic() > end or not self.on:
                return
            await asyncio.sleep(0.25)
        if self.on and await self.watcher.comment(config.CAMERA_PROMPT, config.CAMERA_SCENES[event], event=True):
            now = time.monotonic()
            self.next_at = now + config.CAMERA_GAP_ANY_S
            self.next_of[event] = now + config.CAMERA_AGAIN_S[event]
            if event in ("sleepy", "asleep"):                # one yawn right after "go to bed" is the same news
                self.next_of["yawn"] = self.next_of["sleepy"] = now + config.CAMERA_AGAIN_S["sleepy"]

    # ---- my questions ----
    async def describe(self) -> Optional[str]:
        """What he sees right now, in words. None: no picture."""
        try:
            jpeg = await self.picture() if await self.obs.ready() else None
        except ObsError as e:
            log.warning("camera: %s", e)
            jpeg = None
        if jpeg is None:
            return None
        parts = []
        if self.g.brain.vision_fits():                       # else it would push out the model he talks with
            end = time.monotonic() + config.CAMERA_LOOK_WAIT_S
            seen = ""
            while not seen and time.monotonic() < end:       # "" = constant watch has the vision model right now
                seen = (await self.g.brain.scene(jpeg, config.CAMERA_LOOK_PROMPT, 60)).strip()
                if not seen:
                    await asyncio.sleep(0.2)
            if seen.upper().startswith("NOBODY"):
                return config.CAMERA_NOBODY
            parts.append(seen.rstrip("."))
        if await asyncio.to_thread(self.reader.load):
            face = await asyncio.to_thread(self.reader.read, jpeg)
            if face is None and not parts:
                return config.CAMERA_NOBODY
            if face is not None:
                watched = self.on and time.monotonic() - self.mood.last_at < config.CAMERA_GAP_S
                mood = self.mood.now if watched else "smiling" if face.smile > config.CAMERA_SMILE else ""
                parts.append(f"my face: {mood or 'calm, awake'}")
        return "; ".join(parts) or None

    async def check(self) -> bool:
        """I just turned it on: can he see me?"""
        try:
            return bool(await asyncio.to_thread(self.reader.load) and await self.obs.ready() and await self.picture())
        except ObsError as e:
            log.warning("camera: %s", e)
            return False
