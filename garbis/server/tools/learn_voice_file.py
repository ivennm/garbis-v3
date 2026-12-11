"""
Learn a voice from a recording (2026-12-10): stream footage, a podcast, any mp3/mp4/wav/m4a with lots of talking.

    cd garbis/server
    .venv/bin/python tools/learn_voice_file.py ~/my_footage.mp3              # my voice
    .venv/bin/python tools/learn_voice_file.py clip.mp4 --name Christy      # a friend
    sudo systemctl restart garbis                                          # he loads voices.json at startup

What it does: decodes the file to 16 kHz mono (ffmpeg, the first --minutes), cuts it into phrases with Silero VAD
(the one whisper uses), and turns each phrase into a voiceprint (TitaNet, like voices.py). Footage has other
people, game sound and music in it, so only phrases that sound like the person are kept:
  - if voices.json already has that person (say "garbis, learn my voice" first: best), phrases that match them;
  - otherwise the phrases that agree with the main voice in the file (an average, tightened a few times).
Then it adds up to --prints voiceprints (from different parts of the file, so different days / moods count) to
voices.json. Nothing else is saved; the audio isn't kept.

Restart Garbis right after: a running server saves its own copy of voices.json when it learns a voice, which would
drop what this added.
"""
import argparse
import subprocess
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from garbis_server import config  # noqa: E402
from garbis_server.voices import RATE, Voices  # noqa: E402

MIN_S, MAX_S = 1.5, 15.0          # phrases shorter than this say little; longer ones are cut


def decode(path: Path, minutes: float) -> np.ndarray:
    cmd = ["ffmpeg", "-v", "error", "-i", str(path), "-t", str(int(minutes * 60)), "-ac", "1", "-ar", str(RATE),
           "-f", "f32le", "-"]
    raw = subprocess.run(cmd, check=True, capture_output=True).stdout
    return np.frombuffer(raw, dtype=np.float32)


def phrases(audio: np.ndarray) -> list[np.ndarray]:
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    out = []
    for ts in get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=400)):
        seg = audio[ts["start"]:ts["end"]]
        for i in range(0, len(seg), int(MAX_S * RATE)):
            piece = seg[i:i + int(MAX_S * RATE)]
            if len(piece) >= MIN_S * RATE:
                out.append(piece)
    return out


def unit(v: np.ndarray) -> np.ndarray:
    return v / (np.linalg.norm(v) or 1.0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file", type=Path)
    ap.add_argument("--name", default="", help="a friend's name; leave out for your own voice")
    ap.add_argument("--minutes", type=float, default=60.0, help="use at most this much of the file")
    ap.add_argument("--prints", type=int, default=3, help="voiceprints to add, from different parts of the file")
    ap.add_argument("--dry-run", action="store_true", help="show what would be kept, change nothing")
    a = ap.parse_args()

    voices = Voices()
    voices.load()
    if not voices.ready:
        sys.exit("The voice model isn't there: run tools/get_voice_model.sh first.")
    key = config.OWNER if not a.name else a.name.lower()
    who = "your voice" if not a.name else f"{a.name}'s voice"

    print(f"decoding {a.file} (up to {a.minutes:g} min)...")
    audio = decode(a.file, a.minutes)
    segs = phrases(audio)
    talk = sum(len(s) for s in segs) / RATE
    print(f"{len(audio) / RATE / 60:.1f} min of audio, {len(segs)} phrases, {talk / 60:.1f} min of talking")
    if not segs:
        sys.exit("No talking found.")
    embs = np.stack([voices.embed(s) for s in segs])

    known = voices.people.get(key, {}).get("prints")
    if known:
        ref = np.stack([np.asarray(p, dtype=np.float32) for p in known])
        score = (embs @ ref.T).max(axis=1)
        keep = score >= config.VOICE_MATCH
        how = f"matching {who} as already learned (score >= {config.VOICE_MATCH})"
    else:
        keep = np.ones(len(segs), bool)
        for limit in (0.35, 0.45, 0.5):            # the main voice: closer and closer to the average of what's left
            centre = unit(embs[keep].mean(axis=0))
            keep = embs @ centre >= limit
            if keep.sum() < 5:
                break
        how = "agreeing with the main voice in the file (learn it live first for a better filter)"
    others = [(k, p) for k, p in voices.people.items() if k != key]
    for k, person in others:                        # never anyone he already knows as someone else
        ref = np.stack([np.asarray(p, dtype=np.float32) for p in person["prints"]])
        keep &= (embs @ ref.T).max(axis=1) < config.VOICE_MATCH

    kept_s = sum(len(s) for s, k in zip(segs, keep) if k) / RATE
    print(f"kept {keep.sum()} of {len(segs)} phrases ({kept_s / 60:.1f} min), {how}")
    if kept_s < config.VOICE_LEARN_S:
        sys.exit(f"Not enough of {who} ({kept_s:.0f} s, need {config.VOICE_LEARN_S:.0f} s). Nothing changed.")

    idx = np.flatnonzero(keep)
    parts = [p for p in np.array_split(idx, min(a.prints, max(1, int(kept_s // config.VOICE_LEARN_S)))) if len(p)]
    prints = [unit(embs[p].mean(axis=0)) for p in parts]
    agree = float(np.mean(np.concatenate([embs[p] @ pr for p, pr in zip(parts, prints)])))
    print(f"{len(prints)} voiceprint(s), phrases agree with their print at {agree:.2f} on average")
    if a.dry_run:
        print("dry run: nothing saved")
        return
    person = voices.people.setdefault(key, {"name": a.name.capitalize() if a.name else config.OWNER, "prints": []})
    person["prints"].extend([round(float(x), 5) for x in pr] for pr in prints)
    voices.save()
    print(f"saved: {who} now has {len(person['prints'])} voiceprint(s) in {voices.path}")
    print("restart Garbis now so he loads it: sudo systemctl restart garbis")


if __name__ == "__main__":
    main()
