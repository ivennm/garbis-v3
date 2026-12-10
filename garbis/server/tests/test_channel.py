"""Stream title and game by voice (conversation._channel, commands.channel_command, Twitch channel calls)."""
import pytest

from garbis_server import config
from garbis_server.commands import channel_command, match
from garbis_server.conversation import clean_title
from garbis_server.twitch import Twitch

from fakes import make_garbis
from test_conversation import hear, idle, until
from test_twitch import FakeHTTP, tokens  # noqa: F401  (fixture)


class Resp:
    def __init__(self, status=200, data=None):
        self.status_code, self._data, self.text = status, data, ""
        self.ok = status < 400

    def json(self):
        return self._data or {}


class FakeTwitch:
    def __init__(self, ready=True, ok=True, games=("Elden Ring",)):
        self._ready, self.ok, self.games = ready, ok, list(games)
        self.updates: list[dict] = []
        self.title, self.game = "old title", "Just Chatting"

    def ready(self, role):
        return self._ready

    def channel_info(self):
        return {"title": self.title, "game_name": self.game}

    def find_game(self, query):
        return next(({"id": "1", "name": g} for g in self.games if g.lower() == query.lower()), None)

    def update_channel(self, title=None, game_id=None):
        self.updates.append({k: v for k, v in (("title", title), ("game_id", game_id)) if v})
        return self.ok


def setup(**kw):
    g, app, brain, voice = make_garbis()
    g.cmds.twitch = FakeTwitch(**kw)
    return g, app, brain, voice, g.cmds.twitch


@pytest.mark.parametrize("text, out", [
    ("Garbis, change the title to Elden Ring blind run!", ("title_set", "Elden Ring blind run!")),
    ("garbis set my stream title to: first time playing.", ("title_set", "first time playing")),
    ("Hey Garbis, can you change the title to \"No deaths?\"", ("title_set", "No deaths?")),
    ("change the stream title to chill vibes garbis", ("title_set", "chill vibes")),
    ("garbis make the title something funny", ("title_write", "make the title something funny")),
    ("garbis change the title to a joke about this boss", ("title_write", "change the title to a joke about this boss")),
    ("Garbis, change the game to Elden Ring.", ("game_set", "Elden Ring")),
    ("garbis switch the category to just chatting", ("game_set", "just chatting")),
    ("garbis what's my title", ("channel_get", "")),
    ("garbis what is the stream title?", ("channel_get", "")),
    ("garbis make the game easier", None),            # never searches Twitch for "easier"
    ("garbis change the game", None),
    ("garbis this game has a cool title screen", None),
    ("garbis what's the title of this song", None),                  # a normal question
    ("Garbis, what's my title right now?", ("channel_get", "")),
])
def test_channel_phrases(text, out):
    assert channel_command(text) == out
    assert match(text) == (out[0] if out else match(text))


@pytest.mark.parametrize("raw, exact, out", [
    ('"Boss Rush: No Deaths"', False, "Boss Rush: No Deaths"),
    ("Title: Chill vibes #gaming #elden\nmore", False, "Chill vibes"),
    ("[changed the title] Old one", False, "Old one"),
    ("my title https://x.example/y here", True, "my title here"),
    ("x" * 200, True, "x" * 140),
    ("...", True, ""),
    ('Bosses Wait for You to Say "I Got This!"', False, 'Bosses Wait for You to Say "I Got This!"'),
])
def test_clean_title(raw, exact, out):
    assert clean_title(raw, exact) == out


async def test_title_exact_words_set_said_and_remembered():
    g, app, brain, voice, tw = setup()
    await hear(g, "Garbis, change the title to Elden Ring blind run!")
    await until(lambda: voice.spoken)
    await idle(g)
    assert tw.updates == [{"title": "Elden Ring blind run!"}]
    assert voice.spoken == ["Title changed to: Elden Ring blind run!"]
    assert brain.remembered[-1][2] == "[changed the title] Elden Ring blind run!"
    assert app.heard()[0][1] == "command"


async def test_title_written_by_garbis(monkeypatch):
    g, app, brain, voice, tw = setup()
    asked = []

    async def compose_title(text, game):
        asked.append(game)
        return '"Title: Me vs. Margit, Round 47"'
    brain.compose_title = compose_title
    await hear(g, "garbis make the title something funny")
    await until(lambda: voice.spoken)
    assert asked == ["Just Chatting"] and tw.updates == [{"title": "Me vs. Margit, Round 47"}]


async def test_title_word_filter():
    g, app, brain, voice, tw = setup()
    await hear(g, "garbis change the title to you're all retarded")
    await until(lambda: voice.spoken)
    assert tw.updates == [] and voice.spoken == [config.TITLE_REFUSED_LINE]


async def test_game_found_and_not_found():
    g, app, brain, voice, tw = setup()
    await hear(g, "garbis change the game to elden ring")
    await until(lambda: voice.spoken)
    await idle(g)
    assert tw.updates == [{"game_id": "1"}] and voice.spoken == ["Game changed to Elden Ring."]
    await hear(g, "garbis change the game to zzzz")
    await until(lambda: len(voice.spoken) == 2)
    assert voice.spoken[1] == "I couldn't find a game called zzzz on Twitch." and len(tw.updates) == 1


async def test_misheard_game_is_corrected_first():
    g, app, brain, voice, tw = setup()
    brain.game_names = {"eldon ring": "Elden Ring"}
    await hear(g, "garbis change the game to eldon ring")
    await until(lambda: voice.spoken)
    assert tw.updates == [{"game_id": "1"}] and voice.spoken == ["Game changed to Elden Ring."]


async def test_read_title():
    g, app, brain, voice, tw = setup()
    await hear(g, "garbis what's my title")
    await until(lambda: voice.spoken)
    assert voice.spoken == ["Your title is: old title. The game is Just Chatting."] and tw.updates == []


async def test_needs_login_garbis_and_the_mic():
    g, app, brain, voice, tw = setup(ready=False)
    await hear(g, "garbis change the title to hi")
    await until(lambda: voice.spoken)
    assert voice.spoken == [config.CHANNEL_OFFLINE_LINE]
    g2, app2, _, voice2, tw2 = setup()
    await hear(g2, "garbis change the title to hi", "desktop")           # a guest
    await hear(g2, "i should change the title to something better")     # no "garbis"
    await idle(g2)
    assert tw2.updates == []


async def test_twitch_failure_is_said():
    g, app, brain, voice, tw = setup(ok=False)
    await hear(g, "garbis change the title to hi")
    await until(lambda: voice.spoken)
    assert voice.spoken == [config.CHANNEL_FAILED_LINE] and brain.remembered == []


# ---- the Helix calls ----
def test_find_game_prefers_exact_name(tokens):  # noqa: F811
    http = FakeHTTP(Resp(data={"data": [{"id": "9", "name": "Elden Ring Nightreign"}, {"id": "5", "name": "ELDEN RING"}]}))
    assert Twitch(tokens, http).find_game("elden ring") == {"id": "5", "name": "ELDEN RING"}
    assert http.calls[0]["params"] == {"query": "elden ring", "first": 10} and http.calls[0]["auth"] == "Bearer me-tok"
    http = FakeHTTP(Resp(data={"data": [{"id": "9", "name": "Elden Ring Nightreign"}]}))
    assert Twitch(tokens, http).find_game("eldon ring")["id"] == "9"     # misheard: top search result
    assert Twitch(tokens, FakeHTTP(Resp(data={"data": []}))).find_game("zzzz") is None


def test_update_channel_patches_as_broadcaster(tokens):  # noqa: F811
    http = FakeHTTP(Resp(204))
    assert Twitch(tokens, http).update_channel(title="hi")
    call = http.calls[0]
    assert call["method"] == "PATCH" and call["url"].endswith("/channels")
    assert call["params"] == {"broadcaster_id": "111"} and call["json"] == {"title": "hi"}
    assert not Twitch(tokens, FakeHTTP(Resp(400))).update_channel(game_id="1")
