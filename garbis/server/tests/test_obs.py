"""obs.py against a fake OBS that speaks the real obs-websocket 5 protocol over a real socket."""
import asyncio
import base64
import json
import time

import pytest
import websockets

from garbis_server import config
from garbis_server.obs import claims_stream, MicGuard, Obs, ObsError, Scenes, auth_string, find, parse
from garbis_server.voices import Who

from fakes import FakeVoices, make_garbis
from test_conversation import hear, idle, until

SCENES = ["Fortnite + Cam", "Just Chatting", "BRB 💤", "Starting Soon", "Game with chat", "Game solo"]


class FakeObs:
    def __init__(self, password="secret"):
        self.password = password
        self.scenes, self.current = list(SCENES), "Just Chatting"
        self.live, self.muted = True, {"globalMIc": True, "mic": False}
        self.refuse: set[str] = set()
        self.stuck = False                                  # says OK to StartStream, then never goes live
        self.asked: list[str] = []
        self.cam_shown, self.shots = True, []
        self.clients = set()

    async def __aenter__(self):
        self.server = await websockets.serve(self._client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_):
        self.server.close()
        await self.server.wait_closed()

    async def _client(self, ws):
        self.clients.add(ws)
        auth = {"salt": "lM1GncleQOaCu9lT1yeUZhFYnqhsLLP1G5lAGo3ixaI=",
                "challenge": "+IxH4CnCiqpX1rM9scsNynZzbOe4KhDeYcTNS3PDaeY="}
        await ws.send(json.dumps({"op": 0, "d": {"rpcVersion": 1, "authentication": auth}}))
        d = json.loads(await ws.recv())["d"]
        if d.get("authentication") != auth_string(self.password, auth["salt"], auth["challenge"]):
            await ws.close(4009, "Authentication failed.")
            return
        await ws.send(json.dumps({"op": 2, "d": {"negotiatedRpcVersion": 1}}))
        async for raw in ws:
            d = json.loads(raw)["d"]
            kind, data = d["requestType"], d["requestData"]
            self.asked.append(kind)
            out, ok = {}, kind not in self.refuse
            if kind == "GetSceneList":
                out = {"currentProgramSceneName": self.current,
                       "scenes": [{"sceneName": s} for s in reversed(self.scenes)]}
            elif kind == "SetCurrentProgramScene" and ok:
                ok = data["sceneName"] in self.scenes
                self.current = data["sceneName"] if ok else self.current
            elif kind in ("StartStream", "StopStream") and ok and not self.stuck:
                asyncio.get_running_loop().call_later(0.03, setattr, self, "live", kind == "StartStream")
            elif kind == "GetStreamStatus":
                out = {"outputActive": self.live}
            elif kind == "GetInputList":                    # the owner's real setup (2026-12-28)
                out = {"inputs": [{"inputName": n, "inputKind": k} for n, k in (
                    ("globalMIc", "wasapi_input_capture"), ("mic", "wasapi_input_capture"),
                    ("desktop", "wasapi_output_capture"), ("switch2", "dshow_input"),
                    ("webcam", "dshow_input"),
                    ("SE.Live audio wrapper 2", "streamelements_transition_audio_wrapper_source"))]}
            elif kind == "GetSourceActive":
                out = {"videoActive": self.cam_shown, "videoShowing": self.cam_shown}
            elif kind == "GetSourceScreenshot":
                self.shots.append(data)
                out = {"imageData": "data:image/jpg;base64," + base64.b64encode(b"a jpeg").decode()}
            elif kind == "GetInputMute":
                ok = data["inputName"] in self.muted        # "The specified input does not support audio."
                out = {"inputMuted": self.muted.get(data["inputName"])}
            await ws.send(json.dumps({"op": 7, "d": {
                "requestType": kind, "requestId": d["requestId"], "responseData": out,
                "requestStatus": {"result": ok, "code": 100 if ok else 600, "comment": None if ok else "no"}}}))


@pytest.fixture
async def rig(monkeypatch):
    monkeypatch.setattr(config, "OBS_RETRY_S", 0.02)
    monkeypatch.setattr(config, "OBS_WAIT_S", 0.3)
    monkeypatch.setattr(config, "OBS_MIC_INPUT", "")
    monkeypatch.setattr(config, "OBS_STREAM_WAIT_S", 0.3)
    monkeypatch.setattr(config, "OBS_END_SCENE_S", 0.05)
    monkeypatch.setattr(config, "OBS_STREAM_CHECK_S", 0.01)
    async with FakeObs() as fake:
        obs = Obs("127.0.0.1", fake.port, "secret")
        voices = FakeVoices()
        g, app, brain, voice = make_garbis(voices=voices)
        g.obs = Scenes(obs, g)
        task = asyncio.create_task(obs.run())
        await until(lambda: obs.scenes)
        yield fake, obs, g, app, brain, voice
        task.cancel()


# ---- the connection ----
async def test_connects_with_a_password_and_reads_the_scenes_top_first(rig):
    fake, obs, *_ = rig
    assert obs.connected.is_set() and obs.scenes == SCENES


async def test_a_wrong_password_never_connects(rig, caplog):
    fake, *_ = rig
    obs = Obs("127.0.0.1", fake.port, "nope")
    task = asyncio.create_task(obs.run())
    await until(lambda: "wrong password" in caplog.text)
    assert not obs.connected.is_set()
    task.cancel()


async def test_reconnects_after_obs_restarts(rig):
    fake, obs, *_ = rig
    for ws in list(fake.clients):
        await ws.close()
    await until(lambda: len(fake.clients) == 2 and obs.connected.is_set())
    assert await obs.scene_list() == "Just Chatting"


async def test_a_refused_request_raises(rig):
    _, obs, *_ = rig
    with pytest.raises(ObsError):
        await obs.set_scene("Nope")


# ---- names ----
@pytest.mark.parametrize("said, scene", [
    ("BRB", "BRB 💤"), ("be right back", "BRB 💤"), ("b r b", "BRB 💤"), ("the BRB screen", "BRB 💤"),
    ("just chatting", "Just Chatting"), ("chatting", "Just Chatting"), ("just chat", "Just Chatting"),
    ("fortnite", "Fortnite + Cam"), ("fort nite", "Fortnite + Cam"), ("starting", "Starting Soon"), ("start soon", "Starting Soon"),
    ("game solo", "Game solo"), ("solo", "Game solo"), ("sleep", None),
])
def test_find(said, scene):
    assert find(said, SCENES) == ([scene] if scene else [])


def test_find_asks_between_two_and_takes_an_exact_name():
    assert sorted(find("game", SCENES)) == ["Game solo", "Game with chat"]
    assert find("game", SCENES + ["Game"]) == ["Game"]
    assert find("scene two", ["Scene", "Scene 2"]) == ["Scene 2"] and find("scene", ["Scene", "Scene 2"]) == ["Scene"]


MINE = ["Scene", "brb", "wemcam", "stream over", "test", "screen-only", "stream starting"]


@pytest.mark.parametrize("said, scene", [
    ("webcam", "wemcam"), ("my webcam", "wemcam"), ("the screen", "screen-only"), ("screen only", "screen-only"),
    ("starting soon", "stream starting"), ("starting", "stream starting"), ("ending", "stream over"),
    ("stream over", "stream over"), ("be right back", "brb"), ("test", "test"),
])
def test_my_real_scenes(said, scene):
    ask = parse(f"garbis, switch to {said}", MINE)
    assert ask is not None and find(ask.name, MINE) == [scene]


@pytest.mark.parametrize("text, kind", [
    ("garbis, switch to BRB", "switch"), ("Garbis switch to be right back.", "switch"),
    ("hey garbis, can you change the scene to just chatting please", "switch"),
    ("garbis go back to fortnite", "switch"), ("garbis, put me on starting soon", "switch"),
    ("garbis, show the BRB scene", "switch"), ("garbis, switch to the banana scene", "switch"),
    ("garbis, go back to the last scene", "back"), ("garbis change scenes", "choose"),
    ("garbis, what scene am I on?", "current"), ("garbis what's my current scene", "current"),
    ("garbis, what scenes do I have?", "list"), ("garbis list my scenes", "list"),
    # not OBS
    ("garbis, go to sleep", None), ("garbis, switch to regular mode", None), ("garbis, go on, tell me", None),
    ("garbis, what scene is this from?", None), ("garbis, don't switch to BRB", None),
    ("garbis, should I switch to BRB?", None), ("garbis, go to the just chatting category on twitch", None),
    ("garbis, change the title to just chatting", None),
])
def test_parse(text, kind):
    ask = parse(text, SCENES)
    assert (ask.kind if ask else None) == kind


def test_parse_before_obs_was_ever_seen():
    assert parse("garbis, switch to BRB", []).kind == "switch"
    assert parse("garbis, switch to english", []) is None


# ---- by voice ----
async def test_switch_by_voice(rig):
    fake, _, g, app, brain, voice = rig
    await hear(g, "garbis, switch to be right back")
    await until(lambda: voice.spoken)
    await idle(g)
    assert fake.current == "BRB 💤" and voice.spoken == ["Switched to BRB, beep."]
    assert app.heard()[-1][1] == "command" and brain.texts == []
    await hear(g, "garbis, go back to the last scene")
    await until(lambda: fake.current == "Just Chatting")


async def test_which_one_then_my_answer(rig):
    fake, _, g, app, _, voice = rig
    await hear(g, "garbis, switch to the game")
    await until(lambda: voice.spoken)
    await idle(g)
    assert "Game with chat or Game solo" in voice.spoken[0] and fake.current == "Just Chatting"
    await hear(g, "the second one")                             # no "garbis" needed
    await until(lambda: fake.current == "Game solo")
    await idle(g)
    assert not g.obs.awaiting()


async def test_never_mind_after_which_one(rig):
    fake, _, g, _, _, voice = rig
    await hear(g, "garbis, change scenes")
    await until(lambda: voice.spoken)
    await idle(g)
    await hear(g, "never mind")
    await until(lambda: len(voice.spoken) == 2)
    assert fake.current == "Just Chatting" and voice.spoken[1] == config.OBS_NEVER_MIND_LINES["low"]


async def test_unknown_scene_and_already_there(rig):
    fake, _, g, _, _, voice = rig
    await hear(g, "garbis, switch to the banana scene")
    await until(lambda: voice.spoken)
    await idle(g)
    assert voice.spoken[0].startswith("I don't see that scene")
    await hear(g, "garbis, switch to just chatting")
    await until(lambda: len(voice.spoken) > 1)
    await idle(g)
    assert "already on Just Chatting" in voice.spoken[-1] and "SetCurrentProgramScene" not in fake.asked


async def test_the_chat_scene_is_a_scene_not_a_chat_recap(rig):
    fake, _, g, _, _, voice = rig
    fake.scenes.append("Chat")
    await hear(g, "garbis, switch to the chat scene")
    await until(lambda: fake.current == "Chat")


async def test_only_me_and_only_with_his_name(rig):
    fake, _, g, app, _, voice = rig
    friend = "garbis, switch to BRB"
    g.voices.who[friend] = Who("christy", 0.8, 0.1, 3.0)
    await hear(g, friend)
    await idle(g)
    assert app.heard()[-1][1] == "refused"
    await hear(g, "garbis, switch to starting soon", source="desktop")      # the call, or a video
    await idle(g)
    await hear(g, "switch to starting soon")                                # not to him
    await idle(g)
    assert fake.current == "Just Chatting" and "SetCurrentProgramScene" not in fake.asked


async def test_obs_off_or_refusing_is_said(rig):
    fake, obs, g, _, _, voice = rig
    fake.refuse.add("SetCurrentProgramScene")
    await hear(g, "garbis, switch to BRB")
    await until(lambda: voice.spoken)
    await idle(g)
    assert voice.spoken == [config.OBS_FAILED_LINES["low"]]
    fake.server.close()
    await until(lambda: not obs.connected.is_set())
    await hear(g, "garbis, switch to BRB")
    await until(lambda: len(voice.spoken) == 2)
    assert voice.spoken[1] == config.OBS_OFFLINE_LINES["low"]


# ---- muted mic ----
async def test_muted_mic_warns_once_and_again_after_i_unmute_and_mute(rig):
    fake, obs, g, _, _, voice = rig
    guard = MicGuard(obs, g)
    await guard.spoke(20)
    assert voice.spoken == []                                   # not muted
    fake.muted["mic"] = True
    await guard.spoke(3)
    assert voice.spoken == []                                   # too little talking so far
    await guard.spoke(4)
    await guard.spoke(20)
    assert voice.spoken == [config.MUTED_MIC_LINES["low"]]
    fake.muted["mic"] = False
    await guard.spoke(1)
    fake.muted["mic"] = True
    await guard.spoke(7)
    assert len(voice.spoken) == 2


async def test_muted_mic_is_fine_offline_and_on_brb(rig):
    fake, obs, g, _, _, voice = rig
    guard = MicGuard(obs, g)
    fake.muted["mic"], fake.live = True, False
    await guard.spoke(20)
    fake.live, fake.current = True, "BRB 💤"
    await guard.spoke(20)
    assert voice.spoken == []


async def test_only_my_talk_that_is_not_for_him_counts(rig):
    _, _, g, _, _, _ = rig
    said = []

    async def spoke(seconds):
        said.append(seconds)
    g.on_mic_speech = spoke
    g.voices.who["yo what's up"] = Who("christy", 0.8, 0.1, 3.0)
    await hear(g, "garbis, what's up?")
    await idle(g)
    g.followup_until = 0.0
    await hear(g, "yo what's up")
    await hear(g, "he's on the roof", source="desktop")
    await asyncio.sleep(0.02)
    assert said == []
    await hear(g, "i'm pushing the left side")
    await until(lambda: len(said) == 1)


# ---- starting and ending the stream ----
@pytest.mark.parametrize("text, kind", [
    ("garbis, start the stream", "go_live"), ("hey garbis, can you start streaming please?", "go_live"),
    ("garbis, go live", "go_live"), ("garbis, go live on twitch", "go_live"), ("garbis, start my stream now", "go_live"),
    ("garbis, end the stream", "end_stream"), ("garbis, stop streaming", "end_stream"),
    ("garbis, stop the stream", "end_stream"), ("garbis, end stream for tonight", "end_stream"),
    ("garbis, turn the stream off", "end_stream"), ("garbis, shut down the livestream", "end_stream"),
    ("garbis, don't end the stream", None), ("garbis, should I end the stream?", None),
    ("garbis, when does the stream start?", None), ("garbis, start the stream title over", None),
    ("no, hey garbis, end the stream.", "end_stream"), ("hey garbis, end stream in 10 seconds.", "end_stream"),
    ("hey garbis and stream.", "end_stream"), ("garbis, end the stream in ten seconds", "end_stream"),   # the 12-29 logs
    ("no garbis, don't end the stream", None), ("garbis, chat and stream", None),
    ("garbis, live a little", None), ("garbis, how do I go live?", None), ("garbis, stop", None),
])
def test_parse_stream(text, kind):
    ask = parse(text, SCENES)
    assert (ask.kind if ask else None) == kind


async def say(g, text):
    await hear(g, text)
    await asyncio.sleep(0.05)
    await idle(g)


async def test_go_live_after_a_yes(rig):
    fake, obs, g, app, brain, voice = rig
    fake.live = False
    await say(g, "garbis, start the stream")
    assert voice.spoken == ["Ooh, go live on Starting Soon?"] and "StartStream" not in fake.asked
    await say(g, "yes")
    await until(lambda: len(voice.spoken) == 2)
    assert fake.live and voice.spoken[-1] == config.OBS_LIVE_LINES["low"] and brain.texts == []
    assert fake.current == "Starting Soon"
    assert fake.asked.index("SetCurrentProgramScene") < fake.asked.index("StartStream")
    await say(g, "garbis, go live")
    assert voice.spoken[-1] == config.OBS_ALREADY_LIVE_LINES["low"]


async def test_end_stream_only_on_a_real_yes(rig):
    fake, obs, g, app, brain, voice = rig
    await say(g, "garbis, stop the stream")
    assert voice.spoken == [config.OBS_END_LINES["low"]]
    for talk in ("okay", "yes but I still want to play one more game", "End the stream? Are you sure?"):
        assert g.obs.answer(talk) is None                       # talk, or his own question through my mic
    await say(g, "no, wait")
    assert voice.spoken[-1] == config.OBS_STREAM_NO_LINES["low"] and fake.live
    await say(g, "yes")                                         # too late: the question is gone
    assert "StopStream" not in fake.asked
    await say(g, "garbis, end the stream")
    await say(g, "yeah do it")
    await until(lambda: voice.spoken[-1] == config.OBS_ENDED_LINES["low"])
    assert not fake.live


async def test_a_yes_after_the_question_ran_out_does_nothing(rig, monkeypatch):
    fake, obs, g, *_ = rig
    monkeypatch.setattr(config, "OBS_ANSWER_S", 0)
    await say(g, "garbis, end the stream")
    await say(g, "yes")
    assert fake.live and "StopStream" not in fake.asked


async def test_stream_needs_surely_my_voice(rig):
    fake, obs, g, app, brain, voice = rig
    text = "garbis, end the stream"
    g.voices.who[text] = Who("", 0.0, 0.33, 1.2)                # maybe me: enough for a scene, not for this
    await say(g, text)
    assert voice.spoken == [config.PC_UNSURE_LINES["low"]] and not g.obs.awaiting()
    del g.voices.who[text]
    await say(g, text)
    g.voices.who["yes"] = Who("christy", 0.8, 0.1, 3.0)         # a friend answers for me
    await say(g, "yes")
    assert "StopStream" not in fake.asked
    await hear(g, text, "desktop")
    await idle(g)
    assert "StopStream" not in fake.asked


async def test_stop_the_stream_while_he_talks(rig):
    fake, obs, g, app, brain, voice = rig
    g._start_turn("tell me a story", "mic")
    await hear(g, "garbis, stop the stream")
    await until(lambda: g.obs.awaiting())
    await until(lambda: voice.spoken[-1] == config.OBS_END_LINES["low"])     # said just after he starts waiting


async def test_muted_mic_is_said_before_going_live_and_failures_are_said(rig):
    fake, obs, g, app, brain, voice = rig
    fake.live, fake.stuck, fake.muted = False, True, {"globalMIc": True, "mic": True}
    await say(g, "garbis, go live")
    assert voice.spoken[-1].startswith("Your mic's muted")
    await say(g, "yes")
    await until(lambda: voice.spoken[-1] == config.OBS_LIVE_FAILED_LINES["low"])
    fake.refuse = {"StartStream"}
    await say(g, "garbis, go live")
    await say(g, "yes")
    await until(lambda: voice.spoken[-1] == config.OBS_FAILED_LINES["low"])
    assert not fake.live


MINE = ["Scene", "brb", "wemcam", "stream over", "test", "screen-only", "stream starting"]       # the owner's real ones


async def test_my_scenes_for_starting_and_ending(rig, monkeypatch):
    fake, obs, g, app, brain, voice = rig
    fake.scenes, fake.current, fake.live = list(MINE), "Scene", False
    await say(g, "garbis, start the stream")
    assert voice.spoken[-1] == "Ooh, go live on stream starting?" and fake.current == "Scene"      # not before my yes
    await say(g, "yes")
    await until(lambda: fake.live)
    assert fake.current == "stream starting"
    fake.current = "wemcam"
    monkeypatch.setattr(config, "OBS_END_SCENE_S", 0.4)
    await say(g, "garbis, end the stream")
    await say(g, "yes")
    await until(lambda: g.obs.ending is not None)
    assert fake.current == "stream over" and fake.live
    assert g.obs.answer("no way, thanks for watching guys") is None                    # goodbyes don't call it off
    await say(g, "garbis, wait")
    await until(lambda: voice.spoken[-1] == config.OBS_STILL_LIVE_LINES["low"])
    assert fake.live and fake.current == "wemcam" and "StopStream" not in fake.asked
    monkeypatch.setattr(config, "OBS_END_SCENE_S", 0.05)
    await say(g, "garbis, end the stream")
    await say(g, "yes")
    await until(lambda: voice.spoken[-1] == config.OBS_ENDED_LINES["low"])
    assert not fake.live and fake.current == "stream over"


async def test_a_refused_scene_still_ends_the_stream(rig):
    fake, obs, g, app, brain, voice = rig
    fake.scenes, fake.refuse = list(MINE), {"SetCurrentProgramScene"}
    await say(g, "garbis, end the stream")
    await say(g, "yes")
    await until(lambda: voice.spoken[-1] == config.OBS_ENDED_LINES["low"])
    assert not fake.live


@pytest.mark.parametrize("said, reply, claims", [
    ("no hey garbis make the stream end", "Stream ended.", True), ("hey garbis, stop my whole stream thing", "Stream's over.", True),
    ("garbis, kill that stream for me ok", "I've ended the stream.", True),
    ("garbis, when did the last stream end?", "Your last stream ended at nine.", False),
    ("garbis, should i end the stream?", "End it when you're tired.", False),
    ("garbis, how was the stream?", "The stream is live and going well.", False),
    ("garbis, end the round", "Round over.", False),
])
def test_he_cant_claim_he_did_something_to_the_stream(said, reply, claims):
    assert claims_stream(said, reply) is claims


async def test_a_made_up_stream_ended_is_never_said(rig):
    fake, obs, g, app, brain, voice = rig
    brain.replies = ["Stream ended.", "That was it."]
    await say(g, "hey garbis, make the stream stop my whole stream thing")
    assert voice.spoken == [config.OBS_NOT_DONE_LINES["low"]] and "StopStream" not in fake.asked
