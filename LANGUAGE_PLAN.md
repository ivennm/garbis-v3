# Japanese tutor mode: plan

Started 2026-12-02. Background research: `language-ai.md`.

## Goal

Talk to Garbis in Japanese and he answers in Japanese. When you're stuck, he explains in English. He keeps track
of every word: which ones you know, which you're working on, and which you haven't learned yet. Every session is
logged. The word list is the 5,000 most common everyday Japanese words. You start as a beginner on the first 1,000.

## Decisions so far

| Decision | Why |
|---|---|
| A third Garbis mode, `tutor`, next to Regular and Locked in | Reuses the mode switch (model swap, own prompt, own voice), the app and the transcript. No new app. |
| Japanese by default, English only when you're stuck | Your choice (2026-12-02). "Stuck" is defined in [Phase 2](#phase-2-tutor-mode-talking-only). |
| Start with `qwen3:4b-instruct` (already installed) | Replies stay quick. The 35B model from `language-ai.md` would take seconds per reply on DDR3. Revisit in [Phase 6](#phase-6-better-model-later). |
| Code decides which words you know, not the AI | A 4B model will invent vocabulary records. A Japanese word splitter plus fixed rules gives the same answer every time. |
| Tutor has its own memory, separate from Garbis's | Japanese practice shouldn't fill his English memory or break that mode's prompt cache. |
| Tutor mode is used **on stream** (2026-12-02) | Viewers watch and hear the lessons. Stream thank-yous and moderation keep running. Chat commands stay under your control (button or "garbis, turn off chat commands"); the mode doesn't force them off. |
| **Male** Japanese voice: `ja-JP-KeigoNeural` | Your choice (2026-12-02). |
| Your level: **about JLPT N5**, reads all kana, few kanji | Your answer (2026-12-02). Sets the prompt, the placement check and the subtitles. |
| **Japanese subtitles with furigana** come early (Phase 2), not last | You read kana but few kanji, so seeing his words with readings is how you'll follow along. Viewers see them too. |

## What has to change (and what doesn't)

| Part | Today | In tutor mode |
|---|---|---|
| Hearing you | whisper `base.en`: **English only, can't hear Japanese** | A multilingual model (Kotoba-Whisper bilingual or whisper `small`), loaded when you enter tutor mode |
| Thinking | `MODES` in `config.py` | New `tutor` entry: model, prompt, settings |
| Speaking | edge-tts, English voices | edge-tts `ja-JP-KeigoNeural` (male) for Japanese sentences, an English voice for English ones |
| Subtitles | Transcript panel, plain text | Japanese with furigana over every kanji, in the app and as an OBS overlay |
| Wake word | Needs "garbis" for commands | Everything you say is for the tutor; "garbis" is only needed for commands like leaving the mode |
| Memory | `data/memory.json` | `data/tutor/memory.json` |
| Word tracking | none | `data/tutor/vocab.json` + word splitter |
| Log | `logs/` transcript | Also `logs/tutor/YYYY-MM-DD.md` |

## Phases

Each phase ends with something you can use, and each is tested before the next starts.

### Phase 1: Can the server hear Japanese? (measure first)

The GPU (GTX 1650, 4 GB) already holds whisper and the AI model. Before building anything, measure:

- [ ] Kotoba-Whisper bilingual vs whisper `small` (int8, faster-whisper): accuracy on 20 Japanese phrases of yours,
      mixed Japanese/English phrases, and the English mode-switch commands. Speed per phrase.
- [ ] Video memory used by each together with `qwen3:4b-instruct`. If they don't fit, the same numbers on the CPU.
- [ ] How long swapping `base.en` for the multilingual model takes on a mode switch.
- [ ] Add `bench/japanese_stt_bench.py` with recorded samples in `bench/samples/ja/`.

**Done when:** we've picked a speech model and know where it runs, with the numbers written down here.

### Phase 2: Tutor mode, talking only

- [ ] `tutor` in `MODES`: `qwen3:4b-instruct`, its own system prompt (below), lower temperature for correct Japanese.
- [ ] Switching: "garbis, Japanese mode" / 「ガービス、日本語モード」 to enter. "garbis, lock out" or
      "garbis, regular mode" to leave. Tray and badge show `TUTOR`.
- [ ] Speech recognition swaps to the Phase 1 model on entry and back to `base.en` on exit.
- [ ] Voice: each sentence is checked for kana/kanji. Japanese → the Japanese voice, English → an English voice.
      This needs `Voice.synthesize` to take a voice per sentence, not per mode.
- [ ] Separate memory file. Chat commands stay as you set them (on stream, viewers may want to join in).
- [ ] **Subtitles with furigana:** every sentence he says (and what you said) is shown in Japanese with the
      reading over each kanji, e.g. <ruby>食<rt>た</rt></ruby>べます. The readings come from the word splitter
      (Phase 3's `fugashi` + UniDic, pulled forward to here). Kana-only words get nothing extra.
  - In the app: the transcript panel shows them as each sentence plays.
  - On stream: a page the server serves (e.g. `/subtitles`) that OBS adds as a browser source, showing the current
    sentence large at the bottom of the screen. Optional English line under it, off by default.
  - Splitter readings can be wrong for some kanji (names, words with several readings). Spot-check 50 of his real
    sentences before relying on it.
- [ ] **When he switches to English ("stuck"):**
  - you speak English, or mostly English
  - you say わからない / 分からない / "I don't understand" / "what does X mean" / 「Xってどういう意味？」
  - you say "in English" / 英語で
  - He gives the explanation in English, then goes back to Japanese with a short, simpler version of the same thing.
- [ ] Corrections are gentle: he says the correct version back to you naturally, and adds one short English note only
      if the mistake changes the meaning.

**Tutor prompt (draft):**
> You are Garbis, a friendly Japanese conversation partner for a learner at about JLPT N5 level. Speak natural,
> simple, polite Japanese (です/ます), mostly N5 grammar and words. Keep replies to 1–2 short sentences and use
> common everyday words. Write common N5 kanji normally (the learner sees furigana); write harder words in kana. Ask a question back so the
> conversation keeps going. If the learner makes a mistake, repeat what they said the correct way, naturally,
> without lecturing. Only use English when the learner is stuck (see the note on each turn), then explain briefly
> in English and continue in easy Japanese. No romaji.

The prompt stays the same every turn so Ollama keeps it cached. Per-turn notes (stuck or not, practice words) go in
the reminder at the end, like Locked in's `reminder`.

The prompt is written in English for now. A 4B model may follow a Japanese prompt better for Japanese output;
try both during Phase 2.

**Done when:** you can hold a simple conversation in Japanese, hear him in a Japanese voice, read along with
furigana subtitles in the app and on stream, and get English help by saying you're stuck.

### Phase 3: Word list

- [ ] Pick the source frequency list. Leading option: the BCCWJ frequency list (NINJAL's corpus of modern
      Japanese). Its words are UniDic dictionary forms, the same ones the word splitter outputs. **To check:** its
      license, and whether a spoken/subtitle-based list fits "daily language" better. Compare the top 1,000 of both.
- [ ] Word splitter: `fugashi` + UniDic, already added in Phase 2 for furigana. Here it's also used to turn
      食べました into 食べる, so all forms count as one word.
- [ ] Tag each word with its JLPT level (N5–N1) where one exists. Needed for the placement check and the prompt.
- [ ] Build `data/tutor/words.json` once with a script, `tools/build_wordlist.py`. Each entry has rank, dictionary
      form, reading, part of speech and a short English meaning (from JMdict).
- [ ] Leave out of tracking: particles and grammar endings (は, が, です, ます), numbers, names. They're too
      common to be "learned" and would fill the list. Grammar can be tracked separately later.
- [ ] Levels: words 1–1000 = beginner (active now), 1001–2500, 2501–5000. A level unlocks when ~80% of the one
      before is `known`.

**Done when:** `words.json` has 5,000 clean entries, and the splitter maps your sentences onto them correctly in tests.

### Phase 4: Word tracking and log

Each word in `data/tutor/vocab.json` has a state, counts and dates:

| State | Meaning |
|---|---|
| `unknown` | Not learned yet (the default) |
| `learning` | You're working on it |
| `known` | You can use it |

**Rules (code, not the AI):**
- You ask what a word means, or say you don't know it → `learning`
- He uses a word you don't know yet and it comes up in an English explanation → `learning`
- You use a `learning` word yourself and he doesn't correct it → +1 use. After 3 uses in different sessions, on
  at least 2 different days → `known`
- A `known` word you ask about again → back to `learning`
- Voice: "I know X" / 「Xは知ってる」 → `known`; "I don't know X" → `learning`
- Every word he says counts as "seen". This is shown, but it doesn't change the state on its own.

**Steering his Japanese:** sending all your known words with every reply would be about 2–3k tokens, roughly 15 s of
extra waiting on the 1650. Instead:
- Each turn's reminder lists 5–10 `learning` words he should work in, plus your level ("beginner, about N known words").
- After each reply, the code counts words outside `known`/`learning`. Too many in a row → the next reminder tells him
  to keep it simpler. If that's not enough, we try regenerating the reply.

**Log**, in `logs/tutor/YYYY-MM-DD.md`, readable as is:
- what you said and what he said
- his corrections
- new words seen, words that changed state

At the end there's a summary: N words practiced, N moved to `known`, N new `learning`.

**Voice commands in the mode:**
- 「どうだった？」 / "how am I doing": spoken progress
- "what are my words": the current `learning` list
- "practice my words": he steers the conversation toward them

**Done when:** after a session, `vocab.json` and the log show the right states. The rules have unit tests.

### Phase 5: Starting point and app

- [ ] Placement check, built around N5: he goes through N5 words from the top 1,000 in groups of ~10 ("do you
      know these?", shown with furigana). Most should come out `known`. Then a few groups of N4 words to see where
      your level actually is. Unsure answers → `learning`. Can be repeated.
- [ ] App: a Words panel (counts per state, the `learning` list, today's log), next to the transcript.
- [ ] Stream overlay: an optional "word of the moment" box showing a new `learning` word with reading and meaning,
      so viewers learn along.

### Phase 6: Better model (later)

Only if Phase 2–4 show the 4B model getting Japanese or explanations wrong. Option: keep `qwen3:4b` for conversation
and use a bigger model (Qwen 35B-A3B from RAM, or your main PC over the network) only for English grammar
explanations, where correctness matters more than speed.

## Open questions

1. **Word list source:** BCCWJ or a subtitle list (Phase 3)? I'll compare both and bring you a recommendation.
2. **Viewers in Japanese:** on stream, should viewers' `@garbis` messages get Japanese answers too (practice for
   them), or English as usual?

Answered 2026-12-02: on stream, male voice (Keigo), level about N5 with all kana and few kanji.
