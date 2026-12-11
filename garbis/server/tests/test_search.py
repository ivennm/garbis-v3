"""Internet search (2026-11-26): phrases, SearXNG parsing, search turns, and guests asking first."""
import asyncio
import datetime

import httpx
import pytest

from garbis_server import config, search
from garbis_server.search import Result, SearchError, Searcher

from fakes import FakeBrain, FakeSearcher, make_garbis
from test_conversation import hear, idle, until


# ---- deciding and cleaning ----

@pytest.mark.parametrize("text, expected", [
    ("garbis who won the super bowl", True),
    ("garbis can you look up the lakers score", True),
    ("garbis what's the price of bitcoin", True),
    ("garbis what's the weather like", True),
    ("garbis when does elden ring come out", True),
    ("garbis tell me a joke", False),
    ("garbis what's the capital of france", False),
    ("garbis look at my screen", False),                # "look at" is the screen, not "look up"
    ("garbis this is the latestest thing", False),      # word boundaries
    ("hey garbis, any recent updates on the drama?", True),     # 2026-12-10: he made up a whole story
    ("garbis any updates", True),
])
def test_wants_search(text, expected):
    assert search.wants_search(text) is expected


@pytest.mark.parametrize("text, expected", [
    ("Hey Garbis, can you look up the Lakers score for me?", "Lakers score"),
    ("Garbis, who won the Super Bowl?", "who won the Super Bowl"),
    ("Google how tall Mount Everest is, Garbis.", "how tall Mount Everest is"),
    ("garbis what's the price of bitcoin right now", "what's the price of bitcoin"),
    ("Garbis, look it up.", "Garbis, look it up."),     # nothing left: sent as said
    ("garbis who won the super bowl this year", "who won the super bowl 2026"),
])
def test_search_query(text, expected):
    assert search.search_query(text, today=datetime.date(2026, 11, 26)) == expected


def test_parse_keeps_answers_first_and_drops_rude_and_duplicate_results():
    data = {
        "answers": [{"answer": "29-13"}],
        "results": [
            {"title": "Super Bowl LX", "content": "Seattle <b>beat</b> New England.", "url": "https://a"},
            {"title": "Copy", "content": "Seattle beat New England.", "url": "https://b"},
            {"title": "Spam", "content": "", "url": "https://c"},
            {"title": "ESPN", "content": "See https://espn.com for more " + "x" * 400, "url": "https://d"},
        ],
    }
    results = search.parse(data)
    assert [r.title for r in results] == ["Answer", "Super Bowl LX", "ESPN"]
    assert results[1].snippet == "Seattle beat New England."
    assert "https" not in results[2].snippet and len(results[2].snippet) <= config.SEARCH_SNIPPET_CHARS + 3


def test_parse_drops_results_that_fail_the_word_filter(monkeypatch):
    monkeypatch.setattr(search, "is_clean", lambda t: "badword" not in t)
    data = {"results": [{"title": "ok", "content": "fine text"}, {"title": "x", "content": "a badword here"}]}
    assert [r.snippet for r in search.parse(data)] == ["fine text"]


def test_context_has_date_results_and_question_slot():
    ctx = search.context([Result("T", "Snippet.")], today=datetime.date(2026, 11, 26))
    assert "Thursday, November 26, 2026" in ctx and "- T: Snippet." in ctx and "{question}" in ctx


async def test_searcher_talks_to_searxng_json():
    seen = {}

    def handler(request: httpx.Request):
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"results": [{"title": "A", "content": "B", "url": "u"}]})

    s = Searcher("http://searx", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert await s.search("who won") == [Result("A", "B", "u")]
    assert seen["params"] == {"q": "who won", "format": "json"}


async def test_searcher_errors_become_search_error():
    s = Searcher("http://searx", client=httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(500))))
    with pytest.raises(SearchError):
        await s.search("x")


# ---- search turns (mic) ----

async def test_search_phrase_searches_and_answers_from_results():
    searcher = FakeSearcher()
    g, app, brain, voice = make_garbis(FakeBrain(replies=["Seattle won."]), searcher=searcher)
    await hear(g, "hey garbis who won the super bowl")
    await idle(g)

    assert app.heard() == [("hey garbis who won the super bowl", "search")]
    assert searcher.queries == ["who won the super bowl"]
    assert voice.spoken[0] in config.SEARCH_LINES["low"] and voice.spoken[1:] == ["Seattle won."]
    assert "Seattle beat New England 29-13." in brain.contexts[0] and "{question}" in brain.contexts[0]
    assert brain.remembered[0][0] == "hey garbis who won the super bowl"     # memory keeps the question, not results


@pytest.mark.parametrize("fail, line", [(True, config.SEARCH_FAILED_LINE), (False, config.SEARCH_NOTHING_LINE)])
async def test_search_failed_or_empty_says_so_without_asking_the_brain(fail, line):
    searcher = FakeSearcher(results=[])
    searcher.fail = fail
    g, app, brain, voice = make_garbis(searcher=searcher)
    await hear(g, "hey garbis look up the lakers score")
    await idle(g)
    assert voice.spoken[-1] == line and brain.contexts == []


async def test_no_searcher_answers_normally():
    g, app, brain, _ = make_garbis()
    await hear(g, "hey garbis who won the super bowl")
    await idle(g)
    assert app.heard() == [("hey garbis who won the super bowl", "reply")] and brain.contexts == [""]


async def test_search_turned_off_answers_normally(monkeypatch):
    monkeypatch.setattr(config, "SEARCH_ENABLED", False)
    searcher = FakeSearcher()
    g, app, _, _ = make_garbis(searcher=searcher)
    await hear(g, "hey garbis who won the super bowl")
    await idle(g)
    assert searcher.queries == []


@pytest.mark.parametrize("answer, searched", [(True, True), (False, False)])
async def test_locked_in_question_lets_him_decide_to_search(answer, searched):
    brain = FakeBrain(replies=["Yes."])
    brain.search_answer = answer
    searcher = FakeSearcher()
    g, app, _, _ = make_garbis(brain, searcher=searcher)
    await hear(g, "hey garbis is he still the ceo of tesla")
    await idle(g)
    assert brain.routed == ["hey garbis is he still the ceo of tesla"]
    assert bool(searcher.queries) is searched
    assert app.heard()[0][1] == ("search" if searched else "reply")


async def test_regular_mode_skips_the_decide_check():
    brain = FakeBrain()
    brain.spec = {"route": False}
    brain.search_answer = True
    searcher = FakeSearcher()
    g, app, _, _ = make_garbis(brain, searcher=searcher)
    await hear(g, "hey garbis is he still the ceo of tesla")
    await idle(g)
    assert brain.routed == [] and searcher.queries == []


async def test_decided_search_without_a_searcher_just_answers():
    brain = FakeBrain(replies=["Probably."])
    brain.search_answer = True
    g, app, _, voice = make_garbis(brain)                 # no SearXNG
    await hear(g, "hey garbis is he still the ceo of tesla")
    await idle(g)
    assert app.heard()[0][1] == "reply" and voice.spoken == ["Probably."]


# ---- guests ask first ----

async def guest_asks(g, text="hey garbis who won the super bowl"):
    await hear(g, text, "desktop")
    await until(lambda: g._guest_search_awaiting() and g.turn is None)


async def test_guest_search_waits_for_my_yes():
    searcher = FakeSearcher()
    g, app, brain, voice = make_garbis(FakeBrain(replies=["Seattle won."]), searcher=searcher)
    await guest_asks(g)
    assert searcher.queries == [] and voice.spoken == [config.SEARCH_ASK_LINES["low"]]

    await hear(g, "yeah go ahead")                       # no "garbis" needed
    await until(lambda: searcher.queries)
    await idle(g)
    assert searcher.queries == ["who won the super bowl"]
    assert voice.spoken[-1] == "Seattle won."
    assert brain.remembered[-1][:2] == ("hey garbis who won the super bowl", "desktop")   # answered as the guest's


async def test_guest_search_no_means_no_answer_at_all():
    searcher = FakeSearcher()
    g, app, brain, voice = make_garbis(searcher=searcher)
    await guest_asks(g)
    await hear(g, "no")
    await idle(g)
    await until(lambda: not g.player.active)
    assert searcher.queries == [] and brain.contexts == []        # didn't answer from what he knows either
    assert voice.spoken[-1] == config.SEARCH_DECLINED_LINE
    assert brain.remembered == []


async def test_guest_search_times_out(monkeypatch):
    monkeypatch.setattr(config, "SEARCH_ANSWER_S", 0.05)
    searcher = FakeSearcher()
    g, app, brain, _ = make_garbis(searcher=searcher)
    await guest_asks(g)
    await asyncio.sleep(0.1)
    await hear(g, "yes")
    await idle(g)
    assert searcher.queries == [] and not g._guest_search_awaiting()


async def test_guest_without_search_phrase_answers_normally():
    g, app, brain, _ = make_garbis(searcher=FakeSearcher())
    await hear(g, "hey garbis tell me a joke", "desktop")
    await idle(g)
    assert app.heard() == [("hey garbis tell me a joke", "reply")] and g.guest_search is None


@pytest.mark.parametrize("query, want", [
    ("what's controversial about him", True), ("is that true", True), ("who won the super bowl", False),
    ("ethan klein controversy", False), ("theater times", False),
])
def test_needs_context(query, want):
    assert search.needs_context(query) is want


@pytest.mark.parametrize("query, want", [
    ("any recent updates on the drama", True), ("what's controversial about him", True),
    ("who won the super bowl", False), ("theater times", False),
])
def test_is_vague(query, want):
    assert search.is_vague(query) is want


async def test_updates_on_the_drama_search_for_what_we_were_talking_about():
    # 2026-12-10 logs: no search at all, and a made-up story; "drama" may stay in the rewrite
    searcher = FakeSearcher()
    brain = FakeBrain(replies=["Okay."])
    brain.rewrite_answer = "Ethan Klein drama latest updates"
    g, *_ = make_garbis(brain, searcher=searcher)
    await hear(g, "hey garbis, any recent updates on the drama?")
    await idle(g)
    assert searcher.queries == ["Ethan Klein drama latest updates"]


async def test_a_search_about_him_uses_who_we_were_talking_about():
    # 2026-12-10 logs: "what's controversial about him, garbis?" (after asking about Ethan Klein) searched
    # "what's a controversial about him" and answered about Macklemore
    searcher = FakeSearcher()
    brain = FakeBrain(replies=["Okay."])
    brain.rewrite_answer = "Ethan Klein controversy"
    g, *_ = make_garbis(brain, searcher=searcher)
    await hear(g, "hey garbis look up what's controversial about him")
    await idle(g)
    assert searcher.queries == ["Ethan Klein controversy"]


async def test_a_bad_rewrite_keeps_the_question():
    searcher = FakeSearcher()
    brain = FakeBrain(replies=["Okay."])
    brain.rewrite_answer = "what about him"                 # still vague: not used
    g, *_ = make_garbis(brain, searcher=searcher)
    await hear(g, "hey garbis look up what's controversial about him")
    await idle(g)
    assert searcher.queries == ["what's controversial about him"]


async def test_a_plain_search_is_not_rewritten():
    searcher = FakeSearcher()
    brain = FakeBrain(replies=["Okay."])
    g, *_ = make_garbis(brain, searcher=searcher)
    await hear(g, "hey garbis who won the super bowl")
    await idle(g)
    assert brain.rewrites == []


def test_search_answers_about_people_stay_on_the_results():
    assert config.SEARCH_PEOPLE_RULE in config.SEARCH_CONTEXT
    assert config.SEARCH_PEOPLE_RULE in config.HEARD_SEARCH_CONTEXT
