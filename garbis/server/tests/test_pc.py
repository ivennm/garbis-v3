"""pc.py with a stand-in for the Windows app: what counts as a request, who may ask, and what gets sent."""
import asyncio
import time

import pytest

from garbis_server import config
from garbis_server.pc import Pc, find, from_model, parse, spoken_title
from garbis_server.search import Result, SearchError
from garbis_server.voices import Who

from fakes import FakeVoices, make_garbis
from test_conversation import hear, idle, until

APPS = ["Google Chrome", "Discord", "OBS Studio (64bit)", "Steam", "Steam Support", "Paint", "Paint 3D", "OneNote",
        "Fortnite", "Spotify", "Visual Studio Code", "Calculator"]
SOUNDS = ["Bruh", "Vine Boom", "Sad Violin", "GTA Wasted", "What the dog doing"]


class PcApp:
    """The app's end of the socket: answers pc_action like controller.ts + main/pc.ts."""
    device_name = "ivean-pc"

    def __init__(self):
        self.pc = None
        self.done: list[tuple] = []
        self.fail: dict[str, str] = {}
        self.silent = False
        self.sounds, self.soundpad, self.allowed = list(SOUNDS), True, True

    def status(self):
        self.pc.on_message(self, {
            "type": "pc_status", "allowed": self.allowed, "soundpad": self.soundpad,
            "apps": [{"id": f"id-{a}", "name": a} for a in APPS] if self.allowed else [],
            "sounds": [{"title": s, "seconds": 2} for s in self.sounds] if self.allowed else []})

    def post(self, msg):
        assert msg["type"] == "pc_action"
        if self.silent:
            return
        if msg["action"] == "status":
            self.status()
        else:
            self.done.append((msg["action"], *msg["args"].values()))
        reason = self.fail.get(msg["action"], "")
        asyncio.get_running_loop().call_soon(
            self.pc.on_message, self, {"type": "pc_result", "id": msg["id"], "ok": not reason, "reason": reason})


class Videos:
    def __init__(self):
        self.asked, self.fail = [], False

    async def videos(self, query):
        self.asked.append(query)
        if self.fail:
            raise SearchError("down")
        return [Result("Never Gonna Give You Up (Official Video) (4K)", "Rick", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
                Result("An ad", "x", "https://evil.example/watch?v=dQw4w9WgXcQ"),
                Result("Never Gonna | Lyrics", "Y", "https://www.youtube.com/watch?v=7FwDP17XPlk")]


@pytest.fixture
def rig():
    g, app, brain, voice = make_garbis(voices=FakeVoices(), searcher=Videos())
    win = PcApp()
    g.pc = win.pc = Pc(g, active=lambda: win)
    win.status()
    return g, win, voice, brain, app


async def ask(g, text, source="mic"):
    await hear(g, text, source)
    await asyncio.sleep(0.02)
    await idle(g)


# ---- what counts as a request ----
@pytest.mark.parametrize("text, kind, name", [
    ("garbis, open Discord", "app", "Discord"), ("Garbis, can you open up Chrome?", "app", "Google Chrome"),
    ("garbis open steam please", "app", "Steam"), ("garbis, launch OBS", "app", "OBS Studio (64bit)"),
    ("garbis, open paint", "app", "Paint"), ("garbis open one note", "app", "OneNote"),
    ("garbis, start fort nite", "app", "Fortnite"), ("garbis, open blender", "app", "blender"),
    ("garbis, open youtube", "site", "youtube"), ("garbis, pull up twitch", "site", "twitch"),
    ("garbis, play the MrBeast squid game video", "video", "the mrbeast squid game video"),
    ("garbis, play never gonna give you up", "video", "never gonna give you up"),
    ("garbis, pull up a video of a cat playing piano", "video", "a video of a cat playing piano"),
    ("garbis, play despacito on youtube", "video", "despacito"), ("garbis, play a lofi song", "video", "a lofi song"),
    ("garbis, search up funny cats on youtube", "youtube", "funny cats"),
    ("garbis, open youtube and search for funny cats", "youtube", "funny cats"),
    ("garbis, open chrome and search up pasta recipes", "google", "pasta recipes"),
    ("garbis, search pasta recipes in my browser", "google", "pasta recipes"),
    ("garbis, play the bruh sound", "sound", "the bruh sound"), ("garbis, play vine boom", "sound", "vine boom"),
    ("garbis, play the banana sound effect", "sound", "the banana sound effect"),
    ("garbis, stop the sound", "stop_sound", ""), ("garbis, what sounds do you have?", "sounds", ""),
    ("garbis, pause", "media", "pause"), ("garbis, pause the video", "media", "pause"),
    ("garbis, stop the music", "media", "pause"), ("garbis resume", "media", "play"),
    ("garbis, skip this song", "media", "next"), ("garbis, turn the volume down", "media", "volume_down"),
    ("garbis, turn it up", "media", "volume_up"), ("garbis, play the video", "media", "play"),
    ("garbis, play your favorite song", "loose", ""), ("garbis, show me a good video", "loose", ""), ("garbis, play some music", "loose", ""),
    ("garbis, get a youtube tab going on my computer", "loose", ""),
    ("hey garbis, open a new chrome tab.", "tab", ""), ("garbis, open another tab", "tab", ""),
    ("garbis, open a new tab in chrome", "tab", ""), ("garbis, open a new youtube tab", "site", "youtube"),
    ("garbis, open a new tab and search for pasta recipes", "google", "pasta recipes"),
    ("garbis, play drums", "maybe_sound", "drums"),
])
def test_requests(text, kind, name):
    got = parse(text, APPS, SOUNDS)
    assert got is not None and (got.kind, got.name) == (kind, name)


@pytest.mark.parametrize("text", [
    "garbis, play a game with me", "garbis, play dead", "garbis, play along", "garbis, what do you think of chrome?",
    "garbis, who opened the door", "garbis, don't open discord", "garbis, start talking", "garbis, not that one",
    "garbis, how do I open a jar?", "garbis, look at this", "garbis, tell me a joke", "garbis, run for president",
    "garbis, look at this video", "garbis, play roblox with me", "garbis, play a prank on my friend",
    "garbis, play as the bad guy", "garbis, play something", "garbis, go to sleep", "garbis, open your eyes and tell me what you see", "garbis, turn it into a joke",
])
def test_not_requests(text):
    assert parse(text, APPS, SOUNDS) is None


def test_names():
    assert find("steam", APPS) == "Steam" and find("vs code", APPS) is None and find("studio code", APPS) == "Visual Studio Code"
    assert find("the wasted sound", SOUNDS) == "GTA Wasted" and find("door", APPS) is None
    assert spoken_title("Rick Astley - Never Gonna Give You Up (Official Video) (4K)") == "Rick Astley - Never Gonna Give You Up"


def test_the_model_can_only_pick_real_things():
    pick = lambda do, what="": from_model({"do": do, "what": what}, APPS, SOUNDS)      # noqa: E731
    assert pick("open_app", "chrome").name == "Google Chrome" and pick("play_sound", "bruh").kind == "sound"
    assert pick("pause").name == "pause" and pick("open_app", "youtube").kind == "site"
    for bad in (pick("open_app", "powershell"), pick("run_command", "del *"), pick("open_site", "evil.example"),
                pick("play_sound", "nope"), pick("play_video", ""), pick("none"), from_model(None, APPS, SOUNDS)):
        assert bad is None


# ---- doing it ----
async def test_open_an_app(rig):
    g, win, voice, brain, _ = rig
    await ask(g, "garbis, open chrome")
    assert win.done == [("open_app", "id-Google Chrome")] and voice.spoken == ["Opening Google Chrome, beep."]
    await ask(g, "garbis, open blender")
    assert len(win.done) == 1 and voice.spoken[-1] == "I don't see blender on your PC, beep." and brain.texts == []


async def test_play_a_video_then_not_that_one(rig):
    g, win, voice, _, _ = rig
    await ask(g, "garbis, play never gonna give you up")
    assert win.done == [("media", "pause"), ("open_url", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")]
    assert voice.spoken == ["Playing Never Gonna Give You Up."]
    await ask(g, "garbis, not that one")
    assert win.done[-1] == ("open_url", "https://www.youtube.com/watch?v=7FwDP17XPlk")        # never the other site
    await ask(g, "garbis, not that one")
    assert voice.spoken[-1] == config.PC_NO_VIDEO_LINES["low"]


async def test_a_video_still_plays_when_nothing_was_playing(rig):
    g, win, voice, _, _ = rig
    win.fail["media"] = "nothing_playing"
    await ask(g, "garbis, play never gonna give you up")
    assert win.done[-1][0] == "open_url"
    await ask(g, "garbis, pause")
    assert voice.spoken[-1] == "Nothing's playing, beep."


async def test_a_sound_plays_without_words_and_he_ignores_it(rig):
    g, win, voice, brain, app = rig
    await ask(g, "garbis, play the bruh sound")
    assert win.done == [("sound", "Bruh")] and voice.spoken == []
    heard = "hey garbis what's up"
    g.voices.who[heard] = Who("", 0.0, 0.1, 2.0)                # the sound itself, through my mic
    await ask(g, heard)
    await ask(g, "hey garbis what's up now", source="desktop")
    assert brain.texts == [] and g.overheard.has_recent() is False
    await ask(g, "garbis, stop")
    assert win.done[-1] == ("stop_sound",)
    await ask(g, "garbis, play vine boom")                      # surely me: still works during a sound
    assert win.done[-1] == ("sound", "Vine Boom")
    g.pc.deaf_until = time.monotonic()
    await ask(g, "hey garbis how are you")
    assert brain.texts == ["hey garbis how are you"]


async def test_soundpad_opened_later_or_not_at_all(rig):
    g, win, voice, _, _ = rig
    win.sounds, win.soundpad = [], False
    win.status()
    await ask(g, "garbis, play the bruh sound")
    assert voice.spoken == ["Soundpad isn't open, beep."]
    win.sounds, win.soundpad = list(SOUNDS), True
    await ask(g, "garbis, play the bruh sound")
    assert win.done == [("sound", "Bruh")]
    await ask(g, "garbis, play the banana sound")
    assert voice.spoken[-1] == config.PC_NO_SOUND_LINES["low"]


async def test_a_renamed_sound_works_right_away(rig):
    """2026-12-28: renamed to "drums" in Soundpad, asked within the minute: "I can't play drums"."""
    g, win, voice, brain, _ = rig
    win.sounds = ["drums", "cue"]                               # the server still has the old list
    await ask(g, "hey garbis, play drums.")
    assert win.done == [("sound", "drums")] and voice.spoken == [] and brain.texts == []
    await ask(g, "hey garbis, play q.")
    assert win.done[-1] == ("sound", "cue")
    await ask(g, "garbis, play despacito")
    assert voice.spoken[-1] == config.PC_NOT_A_SOUND_LINES["low"].format(name="despacito") and len(win.done) == 2


async def test_a_new_tab_is_a_page_not_the_chrome_app(rig):
    g, win, voice, _, _ = rig
    await ask(g, "hey garbis, open a new chrome tab.")
    assert win.done == [("open_url", "https://www.google.com/")] and voice.spoken == [config.PC_TAB_LINES["low"]]


# ---- who may ask ----
async def test_only_my_voice_for_sure(rig):
    g, win, voice, _, app = rig
    text = "garbis, open discord"
    g.voices.who[text] = Who("christy", 0.8, 0.1, 3.0)
    await ask(g, text)
    assert app.heard()[-1][1] == "refused"
    g.voices.who[text] = Who("", 0.0, 0.33, 1.2)                # might be me: other commands allow this
    await ask(g, text)
    assert voice.spoken[-1] == config.PC_UNSURE_LINES["low"]
    del g.voices.who[text]
    await ask(g, text, source="desktop")                        # the call, or a video
    await ask(g, "open discord")                                # not to him
    assert win.done == []
    g.voices.people = {}                                        # he never learned my voice
    await ask(g, text)
    assert win.done == [] and voice.spoken[-1] == config.PC_LEARN_FIRST_LINES["low"]


async def test_off_or_gone(rig, monkeypatch):
    g, win, voice, brain, _ = rig
    win.allowed = False
    win.status()
    await ask(g, "garbis, open discord")
    assert win.done == [] and voice.spoken == [config.PC_ERROR_LINES["off"]["low"]]
    win.allowed, win.silent = True, True
    win.status()
    monkeypatch.setattr(config, "PC_TIMEOUT_S", 0.05)
    await hear(g, "garbis, open discord")
    await until(lambda: len(voice.spoken) == 2)
    await idle(g)
    assert voice.spoken[-1] == config.PC_ERROR_LINES["no_answer"]["low"]
    g.on_pc_gone(win)
    await ask(g, "garbis, open discord")                        # no Windows app: like before this existed
    assert brain.texts == ["garbis, open discord"]


async def test_another_app_cant_answer_for_the_pc(rig):
    g, win, voice, _, _ = rig
    win.silent = True
    task = asyncio.create_task(g.pc.act("open_app", id="x"))
    await asyncio.sleep(0)
    rid = next(iter(g.pc._waiting))
    g.on_pc(object(), {"type": "pc_result", "id": rid, "ok": True})
    await asyncio.sleep(0.01)
    assert not task.done()
    g.on_pc(win, {"type": "pc_result", "id": rid, "ok": True})
    await task


async def test_stop_the_music_while_he_talks(rig):
    g, win, voice, _, _ = rig
    g._start_turn("tell me a story", "mic")
    await hear(g, "garbis, stop the music")
    await until(lambda: win.done)
    await idle(g)
    assert win.done == [("media", "pause")]


async def test_an_unexpected_error_from_the_app_is_said(rig):
    g, win, voice, _, _ = rig
    win.fail["open_app"] = "Access is denied {x}"
    await ask(g, "garbis, open discord")
    assert voice.spoken == [config.PC_ERROR_LINES["failed"]["low"]]


# ---- worded some other way ----
async def test_loose_requests_go_through_the_model(rig):
    g, win, voice, brain, _ = rig
    brain.pc_answer = {"do": "play_video", "what": "lofi music"}
    await ask(g, "garbis, play some music")
    assert g.searcher.asked == ["lofi music"] and win.done[-1][0] == "open_url"
    brain.pc_answer = {"do": "none", "what": ""}
    await ask(g, "garbis, go delete the videos on my computer")
    assert len(win.done) == 2 and brain.texts == ["garbis, go delete the videos on my computer"]     # he just answers
    text = "garbis, get me some music on my computer"
    g.voices.who[text] = Who("", 0.0, 0.33, 1.2)                # not surely me: answered, never done
    brain.pc_answer = {"do": "play_video", "what": "music"}
    await ask(g, text)
    assert len(win.done) == 2 and brain.texts[-1] == text
