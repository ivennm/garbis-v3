"""
Conversation memory as chat messages, saved to disk (ARCHITECTURE.md §7).

Append-only between evictions so Ollama can reuse its prompt cache. When it grows past
MEMORY_SIZE exchanges, the oldest half goes in one cut (one cache miss, then cheap again). Past MEMORY_MAX_CHARS
(a few long stories), the oldest go until it's down to MEMORY_KEEP_CHARS, also in one cut.
"""
import logging
from pathlib import Path

from . import store

log = logging.getLogger(__name__)
_VERSION = 1


class Memory:
    def __init__(self, path: Path, max_exchanges: int, max_chars: int = 0, keep_chars: int = 0):
        self.path = path
        self.max_exchanges = max_exchanges
        self.max_chars = max_chars          # 0: no size limit, only max_exchanges
        self.keep_chars = keep_chars or max_chars // 2
        self.messages: list[dict] = []      # [{"role": "user"|"assistant", "content": str}, ...] in pairs

    @property
    def exchanges(self) -> int:
        return len(self.messages) // 2

    @property
    def chars(self) -> int:
        return sum(len(m["content"]) for m in self.messages)

    def add(self, user: str, assistant: str) -> bool:
        """Remember one exchange. Returns True if old memory was dropped (the prompt cache must be re-primed)."""
        self.messages += [{"role": "user", "content": user}, {"role": "assistant", "content": assistant}]
        if self.exchanges > self.max_exchanges:
            drop = max(1, self.max_exchanges // 2)
            del self.messages[: drop * 2]
            log.info("memory full: dropped the %d oldest exchanges", drop)
            self._trim_chars()
            return True
        return self._trim_chars()

    def _trim_chars(self) -> bool:
        """Too long for the context window: drop the oldest exchanges (never the newest) down to keep_chars."""
        if not self.max_chars or self.chars <= self.max_chars:
            return False
        dropped = 0
        while self.exchanges > 1 and self.chars > self.keep_chars:
            del self.messages[:2]
            dropped += 1
        log.info("memory too long: dropped the %d oldest exchanges", dropped)
        return dropped > 0

    def load(self):
        data = store.read_json(self.path, {})
        msgs = data.get("messages", []) if isinstance(data, dict) else []
        ok = (
            len(msgs) % 2 == 0
            and all(isinstance(m, dict) and isinstance(m.get("content"), str) for m in msgs)
            and all(m.get("role") == ("user" if i % 2 == 0 else "assistant") for i, m in enumerate(msgs))
        )
        if not ok:
            if msgs:
                log.warning("ignoring malformed memory in %s", self.path)
            msgs = []
        self.messages = [{"role": m["role"], "content": m["content"]} for m in msgs]
        if self.exchanges > self.max_exchanges:
            del self.messages[: (self.exchanges - self.max_exchanges) * 2]
        self._trim_chars()
        log.info("memory: %d exchanges loaded", self.exchanges)

    def snapshot(self) -> dict:
        return {"version": _VERSION, "messages": [dict(m) for m in self.messages]}

    def save(self, snapshot: dict | None = None):
        """Blocking file write; call through asyncio.to_thread with a snapshot taken on the loop."""
        store.write_json(self.path, snapshot if snapshot is not None else self.snapshot())
