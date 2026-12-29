"""
Internet search (v3, 2026-11-26) through SearXNG on mc-server (server/searxng/, 127.0.0.1 only).

    "garbis, who won the super bowl" -> query "who won the super bowl" -> top few results (title + snippet,
    word-filtered) -> config.SEARCH_CONTEXT around the question for that one turn.

Deciding *when* to search lives in conversation.py (wants_search, or the brain's decide check); this file only asks.
"""
import datetime
import logging
import re
from dataclasses import dataclass

import httpx

from . import config
from .wordfilter import is_clean

log = logging.getLogger(__name__)

_TAIL = ("look it up", "look that up", "for me", "please", "real quick", "quickly", "right now")


class SearchError(Exception):
    """SearXNG didn't answer (down, timed out, bad reply)."""


@dataclass
class Result:
    title: str
    snippet: str
    url: str = ""


def _phrase(text: str) -> str:
    return " " + " ".join(re.findall(r"[a-z0-9']+", text.lower())) + " "


def _has(text: str, phrases) -> bool:
    t = _phrase(text)
    return any(f" {p} " in t for p in phrases)


def wants_search(text: str) -> bool:
    """A clear "this needs the internet" phrase (config.SEARCH_PHRASES on word boundaries)."""
    return config.SEARCH_ENABLED and _has(text, config.SEARCH_PHRASES)


def search_query(text: str, today: datetime.date | None = None) -> str:
    """ "hey garbis can you look up the lakers score for me" -> "lakers score". Falls back to the whole phrase."""
    words = re.findall(r"[A-Za-z0-9'$%.+-]+", text)
    words = [w for w in words if w.lower().strip("'.") != config.WAKE_WORD]
    while words and words[0].lower().strip(".") in config.SEARCH_QUERY_FILLER:
        words.pop(0)
    query = " ".join(words).strip(" .")
    changed = True
    while changed:
        changed = False
        for tail in _TAIL:
            if query.lower().endswith(" " + tail):
                query, changed = query[: -len(tail) - 1].rstrip(" ,."), True
    query = query.strip(" ,.?!") or text.strip()       # all filler ("garbis, look it up"): send it as said
    year = (today or datetime.date.today()).year         # the engines don't know what "this year" means
    query = re.sub(r"(?i)\bthis year\b", str(year), query)
    return re.sub(r"(?i)\blast year\b", str(year - 1), query)


def needs_context(query: str) -> bool:
    """ "what's controversial about him" means nothing to a search engine on its own (config.SEARCH_REWRITE_WORDS)."""
    return any(w in config.SEARCH_REWRITE_WORDS for w in re.findall(r"[a-z']+", query.lower()))


def is_vague(query: str) -> bool:
    """ "any recent updates on the drama" (config.SEARCH_VAGUE_WORDS): worth a rewrite from the conversation too.
    The rewrite is only checked with needs_context, so "ethan klein drama updates" is kept."""
    return needs_context(query) or any(w in config.SEARCH_VAGUE_WORDS for w in re.findall(r"[a-z']+", query.lower()))


def _clean(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s or "")
    s = re.sub(r"(?i)\b(?:https?://|www\.)\S+", "", s)
    return " ".join(s.split())


def _cut(s: str, n: int) -> str:
    if len(s) <= n:
        return s
    return s[:n].rsplit(" ", 1)[0].rstrip(",;:-") + "..."


def parse(data: dict, limit: int = config.SEARCH_MAX_RESULTS) -> list[Result]:
    """SearXNG's JSON -> up to `limit` results, answers/infobox first, rude or empty ones left out."""
    out: list[Result] = []
    seen: set[str] = set()

    def add(title: str, snippet: str, url: str = ""):
        title, snippet = _clean(title), _cut(_clean(snippet), config.SEARCH_SNIPPET_CHARS)
        if not snippet or snippet.lower() in seen:
            return
        if not is_clean(title) or not is_clean(snippet):
            return                                        # it may be read out on stream
        seen.add(snippet.lower())
        out.append(Result(title, snippet, url))

    for a in data.get("answers") or []:
        add("Answer", a.get("answer", "") if isinstance(a, dict) else str(a))
    for box in data.get("infoboxes") or []:
        add(box.get("infobox", ""), box.get("content", ""), box.get("id", ""))
    for r in data.get("results") or []:
        if len(out) >= limit:
            break
        add(r.get("title", ""), r.get("content", ""), r.get("url", ""))
    return out[:limit]


def context(results: list[Result], today: datetime.date | None = None, template: str = config.SEARCH_CONTEXT) -> str:
    """config.SEARCH_CONTEXT (or another template, e.g. HEARD_SEARCH_CONTEXT) filled in; brain.messages() puts the
    question at {question}."""
    today = today or datetime.date.today()
    lines = "\n".join(f"- {_cut(r.title, 50)}: {r.snippet}" for r in results)
    date = f"{today:%A}, {today:%B} {today.day}, {today.year}"
    return template.replace("{date}", date).replace("{results}", lines)


class Searcher:
    def __init__(self, url: str = config.SEARXNG_URL, client: httpx.AsyncClient | None = None):
        self.url = url.rstrip("/")
        self.client = client or httpx.AsyncClient(timeout=config.SEARCH_TIMEOUT_S)

    async def search(self, query: str) -> list[Result]:
        try:
            r = await self.client.get(f"{self.url}/search", params={"q": query, "format": "json"},
                                      timeout=config.SEARCH_TIMEOUT_S)
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            raise SearchError(f"{type(e).__name__}: {e}") from e
        results = parse(data)
        log.info("search: %r -> %d result(s)", query, len(results))
        return results

    async def close(self):
        await self.client.aclose()

    async def videos(self, query: str) -> list[Result]:
        """YouTube results in its own order (pc.py). Here `snippet` is the channel; titles aren't filtered."""
        try:
            r = await self.client.get(f"{self.url}/search", params={"q": query, "format": "json", "engines": "youtube"},
                                      timeout=config.SEARCH_TIMEOUT_S)
            r.raise_for_status()
            found = r.json().get("results") or []
        except (httpx.HTTPError, ValueError) as e:
            raise SearchError(f"{type(e).__name__}: {e}") from e
        log.info("search: youtube %r -> %d video(s)", query, len(found))
        return [Result(str(v.get("title") or ""), str(v.get("author") or ""), str(v.get("url") or "")) for v in found]
