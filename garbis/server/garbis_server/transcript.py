"""
Daily conversation logs: what you said to Garbis and what he said back, one file per day in LOG_DIR.

    logs/2026-11-23.log
        14:02:11  ===== Garbis 0.1.4 started (low mode) =====
        14:03:05  You: garbis what's 5+5
        14:03:07  Garbis: Ten, beep boop.

The file is picked by the date of each line, so a stream that runs past midnight rolls over to the next
day's file by itself. Writing a line never raises: a full disk or a missing folder must not break Garbis.
"""
import logging
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

SPEAKERS = {"mic": "You", "desktop": "Desktop"}
PLAIN_ACTIONS = ("reply", "followup", "merged")      # normal turns; anything else gets a [tag]


class Transcript:
    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self._warned = False

    def path_for(self, when: datetime) -> Path:
        return self.folder / f"{when:%Y-%m-%d}.log"

    def write(self, body: str, when: datetime | None = None):
        when = when or datetime.now()
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            with open(self.path_for(when), "a", encoding="utf-8") as f:
                f.write(f"{when:%H:%M:%S}  {body}\n")
        except OSError as e:
            if not self._warned:                      # once, not on every line
                log.warning("couldn't write the conversation log in %s: %s", self.folder, e)
                self._warned = True

    # ---- what gets logged ----
    def started(self, version: str, mode: str):
        self.write(f"===== Garbis {version} started ({mode} mode) =====")

    def heard(self, source: str, text: str, action: str, speaker: str = ""):
        """`speaker`: someone other than me on my mic (voices.py), e.g. "Christy" or "someone else"."""
        tag = "" if action in PLAIN_ACTIONS else f"  [{action}]"
        who = (speaker[0].upper() + speaker[1:]) if speaker else SPEAKERS.get(source, source)
        self.write(f"{who}: {_one_line(text)}{tag}")

    def said(self, text: str, tag: str = ""):
        self.write(f"Garbis: {_one_line(text)}{f'  [{tag}]' if tag else ''}")


def _one_line(text: str) -> str:
    return " ".join(text.split())
