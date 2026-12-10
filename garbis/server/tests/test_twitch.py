import asyncio
import json
import time

import pytest

from garbis_server import twitch_tokens as tt
from garbis_server.commands import Commands
from garbis_server.twitch import ChatReader, Twitch


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, json.dumps(body)
        self.ok = status < 400

    def json(self):
        return self._body


class FakeHTTP:
    """Stands in for `requests`: replies from a list, records every call."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def request(self, method, url, headers, timeout, **kw):
        self.calls.append({"method": method, "url": url, "auth": headers["Authorization"], **kw})
        return self.replies.pop(0)


@pytest.fixture
def tokens(tmp_path, monkeypatch):
    path = tmp_path / "twitch_tokens.json"
    later = time.time() + 3600
    tt.save({
        "bot": {"access_token": "bot-tok", "refresh_token": "rb", "expires_at": later, "user_id": "222", "login": "garbisbot"},
        "broadcaster": {"access_token": "me-tok", "refresh_token": "rm", "expires_at": later, "user_id": "111",
                        "login": "iveann"},
    }, path)
    monkeypatch.setattr("garbis_server.config.TWITCH_CLIENT_ID", "cid")
    return path


def test_send_chat_goes_out_as_the_bot(tokens):
    http = FakeHTTP(_Resp(200, {"data": [{"message_id": "m1", "is_sent": True}]}))
    assert Twitch(tokens, http).send_chat("  hello\n  chat  ")
    call = http.calls[0]
    assert call["url"].endswith("/chat/messages") and call["auth"] == "Bearer bot-tok"
    assert call["json"] == {"broadcaster_id": "111", "sender_id": "222", "message": "hello chat"}


def test_send_chat_threaded_reply(tokens):
    http = FakeHTTP(_Resp(200, {"data": [{"message_id": "m2", "is_sent": True}]}))
    assert Twitch(tokens, http).send_chat("ha", reply_to="abc")
    assert http.calls[0]["json"]["reply_parent_message_id"] == "abc"


def test_send_chat_reports_dropped_messages(tokens):
    http = FakeHTTP(_Resp(200, {"data": [{"is_sent": False, "drop_reason": {"message": "automod"}}]}))
    assert not Twitch(tokens, http).send_chat("hi")


def test_clip_uses_the_broadcaster(tokens):
    http = FakeHTTP(_Resp(202, {"data": [{"id": "FunnyClip", "edit_url": "x"}]}))
    assert Twitch(tokens, http).create_clip() == "FunnyClip"
    assert http.calls[0]["auth"] == "Bearer me-tok" and http.calls[0]["params"] == {"broadcaster_id": "111"}


def test_401_renews_the_token_and_retries(tokens, monkeypatch):
    monkeypatch.setattr(tt.requests, "post", lambda *a, **k: _Resp(200, {
        "access_token": "bot-tok-2", "refresh_token": "rb2", "expires_in": 14000}))
    http = FakeHTTP(_Resp(401, {"message": "Invalid OAuth token"}),
                    _Resp(200, {"data": [{"is_sent": True}]}))
    assert Twitch(tokens, http).send_chat("hi")
    assert [c["auth"] for c in http.calls] == ["Bearer bot-tok", "Bearer bot-tok-2"]
    assert tt.load(tokens)["bot"]["refresh_token"] == "rb2"


def test_not_ready_without_tokens(tmp_path, monkeypatch):
    monkeypatch.setattr("garbis_server.config.TWITCH_CLIENT_ID", "cid")
    assert not Twitch(tmp_path / "none.json").ready("bot")


def test_chat_reader_keeps_messages_and_skips_its_own_and_duplicates(tokens):
    got = []
    reader = ChatReader(Twitch(tokens, FakeHTTP()), on_message=got.append)
    ev = {"chatter_user_id": "9", "chatter_user_login": "viewer", "chatter_user_name": "Viewer",
          "message": {"text": "pog"}}
    reader.handle(ev, "id1")
    reader.handle(ev, "id1")                                         # redelivered
    reader.handle({**ev, "chatter_user_id": "222", "message": {"text": "Clipped!"}}, "id2")   # Garbis
    assert [m.text for m in reader.recent] == ["pog"] and got[0].name == "Viewer"
    assert len(reader.since(60)) == 1


class FakeWS:
    def __init__(self, *msgs):
        self.msgs = [json.dumps(m) for m in msgs]

    async def recv(self):
        if not self.msgs:
            await asyncio.sleep(3600)
        return self.msgs.pop(0)


async def test_chat_session_subscribes_then_reads(tokens):
    http = FakeHTTP(*[_Resp(202, {"data": [{"id": "sub"}]})] * 3)
    reader = ChatReader(Twitch(tokens, http))
    ws = FakeWS(
        {"metadata": {"message_type": "session_welcome"},
         "payload": {"session": {"id": "sess1", "keepalive_timeout_seconds": 10}}},
        {"metadata": {"message_type": "session_keepalive"}, "payload": {}},
        {"metadata": {"message_type": "notification", "message_id": "n1"},
         "payload": {"event": {"chatter_user_id": "9", "chatter_user_name": "Viewer", "message": {"text": "hi"}}}},
        {"metadata": {"message_type": "session_reconnect"},
         "payload": {"session": {"reconnect_url": "wss://elsewhere"}}},
    )
    assert await reader._session(ws, subscribe=True) == ("wss://elsewhere", False)
    sub = http.calls[0]["json"]
    assert sub["type"] == "channel.chat.message" and sub["transport"]["session_id"] == "sess1"
    assert sub["condition"] == {"broadcaster_user_id": "111", "user_id": "222"}
    assert http.calls[0]["auth"] == "Bearer bot-tok"
    assert reader.connected and [m.text for m in reader.recent] == ["hi"]
    assert [c["json"]["type"] for c in http.calls] == ["channel.chat.message", "channel.chat.notification",
                                                       "channel.follow"]
    assert http.calls[2]["json"]["condition"] == {"broadcaster_user_id": "111", "moderator_user_id": "222"}


async def test_clip_command_links_the_clip_in_chat(tokens):
    http = FakeHTTP(
        _Resp(202, {"data": [{"id": "FunnyClip"}]}),            # create
        _Resp(200, {"data": []}),                               # not processed yet
        _Resp(200, {"data": [{"id": "FunnyClip"}]}),            # there now
        _Resp(200, {"data": [{"is_sent": True}]}),              # chat
    )
    cmds = Commands(Twitch(tokens, http))
    said = []

    async def say(lines):
        said.extend(lines)

    await cmds.run("clip", "clip that", say)
    assert said == ["Clipping!", "Clip made!"]
    task = next(iter(cmds._tasks))
    task.cancel()                                    # run it again without the real waits
    await cmds._post_clip_link("FunnyClip", waits=(0, 0))
    assert http.calls[-1]["json"]["message"] == "Clipped! https://clips.twitch.tv/FunnyClip"


async def test_clip_without_tokens_says_it_failed(tmp_path):
    said = []

    async def say(lines):
        said.extend(lines)

    await Commands(Twitch(tmp_path / "none.json", FakeHTTP())).run("clip", "clip that", say)
    assert said == ["Clipping!", "Clip failed, sorry beep boop."]


@pytest.mark.parametrize("text, kind", [
    ("Garbis, what's chat saying?", "chat"),
    ("garbis whats the chat saying", "chat"),
    ("hey garbis, catch me up on chat", "chat"),
    ("garbis say hi to chat", "chat_post"),
    ("I already read chatgpt's answer", None),
    ("garbis can you give me a summary of the chat?", "chat"),
    ("garbis, can you read me the twitch chat?", "chat"),
    ("garbis what is the chat saying?", "chat"),
    ("garbis what is the chassis?", None),
    ("garbis tell chat i said hi", "chat_post"),
    ("garbis type something funny in the chat", "chat_post"),
    ("garbis typing the chat test", "chat_post"),
    ("garbis ask chat what game i should play next", "chat_post"),
    ("garbis tell me what chat said", "chat"),
    ("garbis what are people saying in chat", "chat"),
    ("garbis what did chat say", "chat"),
    ("garbis did anyone say anything", "chat"),
    ("garbis what are the viewers up to", "chat"),
    ("garbis record that", "clip"),
    ("garbis save that moment", "clip"),
])
def test_chat_phrases(text, kind):
    from garbis_server.commands import match
    assert match(text) == kind


@pytest.mark.parametrize("text, words", [
    ("garbis type test in the chat.", "test"),
    ("garbis, type in the chat test", "test"),
    ("garbis type in chat gg everyone", "gg everyone"),
    ("garbis typing the chat test", "test"),                     # whisper's "type in"
    ("Garbis, can you type hello everyone in the chat please?", "hello everyone"),
    ("garbis post the word lol in chat", "lol"),
    ("can you type gg in chat garbis", "gg"),
    ("garbis type something funny in the chat", None),           # a description: Garbis writes it
    ("garbis write a joke in chat", None),
    ("garbis type a message in chat", None),
    ("garbis say hi to chat", None),                             # say / tell / ask: Garbis writes it
    ("garbis tell chat i will be right back", None),
    ("garbis type in the chat that i'm taking a break", None),   # reported speech
])
def test_dictated_chat_message(text, words):
    from garbis_server.commands import dictated_chat_message
    assert dictated_chat_message(text) == words
