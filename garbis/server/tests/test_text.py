"""Pure text helpers: speech cleanup, sentence splitting, wake-word fixes, stop phrases, commands."""
import pytest

from garbis_server import commands
from garbis_server.brain import tag
from garbis_server.conversation import is_stop
from garbis_server.speech import SentenceSplitter, speakable
from garbis_server.stt import clean_transcript, fix_garbis


@pytest.mark.parametrize("raw, spoken", [
    # equations the 4B wrote in the high-mode tests (PLAN.md §7)
    ("KDA = (kills + assists) / deaths", "KDA equals kills plus assists divided by deaths"),
    ("(3 + 12) / 7 ≈ 2.14", "3 plus 12 divided by 7 is about 2.14"),
    ("15 / 7 ≈ 2.14 beep.", "15 divided by 7 is about 2.14 beep."),
    ("So 2x + 1 = 1.10", "So 2x plus 1 equals 1.10"),
    ("Ball costs $0.05.", "Ball costs 5 cents."),
    ("The ball is $0.50.", "The ball is 50 cents."),
    ("Together $1.10 total", "Together 1 dollar 10 total"),
    ("It costs $5.", "It costs 5 dollars."),
    ("It costs $1", "It costs 1 dollar"),
    ("Bitcoin is at $60,624.91 now.", "Bitcoin is at 60,624 dollars 91 now."),   # search results (2026-11-26)
    ("A market cap of $1.22 trillion.", "A market cap of 1.22 trillion dollars."),
    ("about 50% of the time", "about 50 percent of the time"),
    ("3 × 4", "3 times 4"),
    ("10 - 4 = 6", "10 minus 4 equals 6"),
    # emoji, markdown, lists
    ("The capital of Australia is Canberra. Beep boop! 🚀", "The capital of Australia is Canberra. Beep boop!"),
    ("Your KDA is **2.14** 😊", "Your KDA is 2.14"),
    ("1. Assign clear roles.", "Assign clear roles."),
    ("- Stay together", "Stay together"),
    ("Let the ball cost *x*.", "Let the ball cost x."),
    # roleplay actions are dropped, not read out (llama3.2 writes these, 2026-11-20)
    ("Hello Supreme Master Leader Sama! *whirs and beeps* Ready to assist!", "Hello Supreme Master Leader Sama! Ready to assist!"),
    ("*whistles happily* Bleep blorp!", "Bleep blorp!"),
    # things that must stay as they are
    ("Pages 2-3 are good.", "Pages 2-3 are good."),
    ("Hello Supreme Master Leader Sama, beep.", "Hello Supreme Master Leader Sama, beep."),
])
def test_speakable(raw, spoken):
    assert speakable(raw) == spoken


def test_splitter_cuts_sentences_and_first_clause():
    s = SentenceSplitter()
    out = []
    # the comma cut only happens while the first sentence's end hasn't streamed in yet
    for token in ["Beep boop, that game is a total banger, ", "Supreme Master Leader Sama. ",
                  "I give it nine out of ten. ", "Beep!"]:
        out += s.push(token)
    out += s.flush()
    assert out == ["Beep boop, that game is a total banger,", "Supreme Master Leader Sama.",
                   "I give it nine out of ten.", "Beep!"]


def test_splitter_drops_symbol_only_chunks():
    s = SentenceSplitter()
    assert s.push("🚀🚀\n") == []
    assert s.flush() == []


@pytest.mark.parametrize("heard, fixed", [
    ("Garbies, what's up?", "garbis, what's up?"),
    ("Hey Garby's, stop.", "hey garbis, stop."),
    ("Jarvis what time is it", "garbis what time is it"),
    ("Garbis, think hard.", "garbis, think hard."),
    ("I like garbage collection", "i like garbis collection"),     # v2 behavior: known trade-off
    ("Hey Garber, say something funny.", "hey garbis, say something funny."),   # heard on the Mac
    ("hey garbers can you see my screen?", "hey garbis can you see my screen?"),
    ("Garbie!", "garbis!"),
])
def test_fix_garbis(heard, fixed):
    assert fix_garbis(heard).lower() == fixed


@pytest.mark.parametrize("junk", ["Thank you.", "you", " Bye! ", "Thanks for watching!"])
def test_junk_is_dropped(junk):
    assert clean_transcript(junk) == ""


@pytest.mark.parametrize("text, stop", [
    ("stop", True), ("stop.", True), ("garbis stop", True), ("shut up", True), ("okay, stop!", True),
    ("never mind", True), ("can you stop the music for me please", False), ("what's up", False),
])
def test_is_stop(text, stop):
    assert is_stop(text) is stop


@pytest.mark.parametrize("text, kind", [
    ("garbis clip that", "clip"),
    ("Garbis, lock in.", "mode_high"),
    ("garbis locked in", "mode_high"),
    ("Garbis, lock out!", "mode_low"),
    ("garbis regular mode", "mode_low"),
    ("garbis, luck out.", "mode_low"),
    ("Garbis, luck in.", "mode_high"),
    ("garbis how do i lock in on this boss", None),   # whole phrase must match
    ("lock in", None),                                # wake word required
    ("garbis think hard", None),                      # old phrase is gone
    # Twitch chat, not our conversation (2026-11-28)
    ("garbis what's the chat about", "chat"),
    ("garbis what does chat think of my outfit", "chat"),
    ("garbis how's chat doing", "chat"),
    ("garbis does chat like this song", "chat"),
    ("oh my god. garbis what is the chat saying?", "chat"),
    ("garbis let's chat about games", None),           # the verb
    ("garbis can you chat with me for a bit", None),
    ("garbis i want to chat about something", None),
    # the chat switch (2026-12-02)
    ("Garbis, turn off chat commands.", "chat_off"),
    ("garbis turn on chat commands", "chat_on"),
    ("Garbis, turn chat commands back on.", "chat_on"),
    ("garbis disable chat commands", "chat_off"),
    ("garbis chat commands off", "chat_off"),
    ("garbis enable chat command", "chat_on"),
    ("garbis what are the chat commands", None),       # no on/off
])
def test_command_match(text, kind):
    assert commands.match(text) == kind


def test_guest_tag():
    assert tag("garbis hi", "desktop") == "[guest] garbis hi"
    assert tag("garbis hi", "mic") == "garbis hi"


@pytest.mark.parametrize("text, out", [
    ("Clip failed, sorry beep boop.", "Clip failed, sorry."),
    ("Beep boop, almost got it...", "Almost got it..."),
    ("Chat's been quiet, nobody said anything in the last few minutes. Beep.",
     "Chat's been quiet, nobody said anything in the last few minutes."),
    ("Hello Supreme Master Leader Sama, beep boop, ready!", "Hello sir, ready!"),
    ("The answer is 4, beep beep boop!", "The answer is 4!"),
    ("Wow, beep-boop, that was close.", "Wow, that was close."),
    ("I like beeping noises", "I like beeping noises"),
    ("Beep!", ""),
])
def test_locked_in_mode_drops_beeps_and_says_sir(text, out):
    from garbis_server.speech import in_character
    assert in_character(text, "high") == out
    assert in_character(text, "low") == text


def test_bracket_notes_are_dropped_across_chunks():
    from garbis_server.speech import BracketDropper
    b = BracketDropper()
    parts = ["Aw thanks! [chat upd", 'ate: "NO WAY". lol] Beep.', "\nA [stray", "\nok"]
    assert "".join(b.push(p) for p in parts) == "Aw thanks!  Beep.\nA \nok"


# ---- 2026-12-19 stream: chat posting fixes ----
def test_say_bye_in_the_chat_posts_bye():
    assert commands.dictated_chat_message("hey garbis, say bye in the chat.") == "bye"
    assert commands.dictated_chat_message("garbis say hi to chat") is None      # still written by him


def test_why_would_you_say_that_isnt_a_chat_recap():
    assert commands.match("say bye chat. why would you say that?") is None
    assert commands.match("garbis whats chat saying") == "chat"
