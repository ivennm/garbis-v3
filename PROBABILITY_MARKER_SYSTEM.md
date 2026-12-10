# Garbis v3: Probability Marker System

How Garbis decides whether to **butt in** on something he overhears. This replaces the YES/NO "should I chime in?" model check.

Status: **proposed** (2026-12-01). Nothing is built yet. Once it's built, the relevant parts move into `ARCHITECTURE.md` §6 (conversation engine).

---

## 1. Why this change

Today, any "garbis" that isn't a wake phrase (e.g. "and then garbis said…", "garbis, you think…") goes to a one-word YES/NO model check. Its prompt says *"Usually NO… When unsure, NO."*, and the small models (llama3.2, qwen3:4b) end up answering NO nearly every time. Phrases about something you just talked about, but without his name, are dropped before any check.

The new system:
- uses a **dice roll** instead of the model check, so it's cheap and has no extra LLM latency;
- makes the chance **climb** each time he stays quiet;
- **adds up** bonuses for his name, a recent topic, and questions;
- **cools down** gradually after he butts in;
- gives a short **boost** right after a butt-in, so a back-and-forth can keep going.

---

## 2. Two separate systems: being addressed vs. butting in

These stay independent.

| | **Addressed** (already exists) | **Butt-in** (this doc) |
|---|---|---|
| Trigger | "hey garbis …", just "garbis", or a reply inside the follow-up window | His name mid- or edge-sentence, a recent topic, chatter during the boost |
| Does he answer? | Always | Only if the roll wins |
| What happens after he talks | **Follow-up window** (`FOLLOWUP_SECONDS`, 3 s): your next phrase is answered without his name | **Butt-in boost** (5 s): +15% on the next rolls. **No follow-up window.** |
| Effect on the markers | None | Starts the cooldown |

A turn started by "hey garbis" never touches the markers. A butt-in turn never opens the follow-up window.

---

## 3. The pieces

### 3.1 Base chance
`CHIME_BASE = 5%`. Every roll starts here.

### 3.2 Name marker
Tracks how often he's stayed quiet when his name came up.

- Starts at **0** pressure, so the marker reads 5% (the base).
- **+1%** each time a **name moment** (see §4) rolls and loses.
- Capped at **+35%** pressure, so the marker reads at most 40%.

### 3.3 Chatter marker
Tracks ordinary talk, for the case where you bring up a topic he'd want to jump into **without saying his name**.

- Starts at **0**.
- **+0.5%** for every ordinary mic phrase he hears while idle: no name, no recent topic, not a command, not in the follow-up window.
- **+1%** each time a **topic moment** (no name) rolls and loses.
- Capped at **+20%**.
- Ordinary chatter **never** counts as a miss on the name marker.

### 3.4 Cooldown (both markers)
When he butts in, **both** markers start cooling:

- They lose **5% every 10 s** of real time until they're back at 0 pressure.
- While a marker is cooling, nothing adds to it: no misses, and no +0.5% from chatter. Once it reaches 0, cooling ends and it can climb again.
- If he butts in again while they're cooling, they keep cooling from their current value. There is no jump back up.
- Cooling is computed lazily from timestamps: `pressure = max(0, start − 5% × floor(elapsed / 10 s))`. No timer task is needed.

Example: the name marker reaches 40% (35 pressure) and he butts in. The marker then reads 40 → 35 → 30 → … → 5% over about 70 s. After that, misses start adding +1% again.

### 3.5 Butt-in boost
- **+15%** on every roll for **5 s** after a butt-in turn **finishes speaking** (from `last_turn_end`).
- It only applies if he actually said something (`turn.spoken`).
- Another butt-in inside the window restarts the 5 s. The boost never stacks above +15%.
- **During the boost, ordinary chatter also gets a roll** (chatter marker + boost). Right after he chimes in you'll often answer with something like "lol yeah" that has no name and no topic; this gives that a real chance of continuing the exchange. A loss here counts as an ordinary chatter phrase (+0.5% on the chatter marker), not a miss.

### 3.6 Situational bonuses (they stack)
| Signal | Bonus |
|---|---|
| Name mid-sentence (`mentioned`) | +5% |
| Name at the start or end of the phrase, or in a short phrase (`named`) | +10% |
| Recent topic match (§5) | +15% |
| Question (§6), only when a name or topic is also present | +10% |
| Recent topic **and** question together | +15% extra |
| Butt-in boost active | +15% |

**The total is capped at 85%**, so a butt-in is never certain. Only "hey garbis" guarantees an answer.

---

## 4. When a roll happens

These checks run only while Garbis is **idle** (no turn in progress). While he's thinking or talking, nothing rolls and nothing counts. Commands are handled first, the same as today.

```
mic phrase, Garbis idle, not a command
│
├─ address == "direct"                 → answer (unchanged), markers untouched
├─ in follow-up window                 → answer (unchanged), markers untouched
├─ address in ("named","mentioned")    → NAME MOMENT
│      chance = base + name marker + name bonus + topic/question bonuses + boost
├─ recent topic match (no name)        → TOPIC MOMENT
│      chance = base + chatter marker + topic/question bonuses + boost
├─ boost active                        → BOOSTED CHATTER
│      chance = base + chatter marker + boost
└─ otherwise                           → ordinary chatter: chatter marker +0.5%, ignored

roll = random() < min(chance, 85%)
  win  → butt-in turn: markers start cooling; boost starts when he finishes speaking
  lose → +1% to that moment's marker (if it isn't cooling); ignored
```

**Desktop audio (guests):** a guest saying his name is a name moment and uses the same name marker. Desktop audio never makes a topic moment or feeds the chatter marker, because game and video audio would match topics constantly.

---

## 5. Recent topics

`RecentTopics` keeps keywords from the last ~10 minutes of conversation.

- **Fed by:** every finished turn where he actually spoke (addressed or butt-in). It takes both your phrase (`turn.text`) and what he said. Events, chat posts and canned lines are not included.
- **Keywords:** lowercase words, minus a stopword list, minus words under 4 letters, minus "garbis". Plurals are folded ("bosses" becomes "boss", "games" becomes "game").
- **Expiry:** each entry is timestamped and dropped after `TOPIC_WINDOW_SECONDS` (600 s).
- **Match:** the phrase shares **≥ 2 keywords** with the window, or **1 long keyword** (≥ 6 letters, such as "malenia" or "minecraft").
- In memory only. It starts empty on every restart.

---

## 6. Question detection

A phrase counts as a question if Whisper's text ends in `?`, or it starts with a question word: what, why, how, who, where, when, which, is, are, was, do, does, did, can, could, would, should, will, have, has.

The question bonus applies only together with a name or a topic, so a random "what?" during chatter isn't eligible on its own.

---

## 7. What happens when he wins

- The phrase goes through `_mic_turn` with label `"butt in"` as a normal turn. Exact screen and search phrases and smart routing all still work.
- The turn is marked `butt_in=True`, and the brain adds a short note to the last user message only: *"[You overheard this; nobody asked you directly. Butt in with a quick line.]"* The note is not saved to memory, because memory stores `turn.text` only.
- At the end of the turn: no follow-up window, the boost starts, and the topics get fed.
- The transcript tags his line `[butt in]`, so butt-ins are easy to find in the daily logs.

---

## 8. Worked example

| Time | You say | Moment | Chance | Result |
|---|---|---|---|---|
| 0:00 | "this boss is so annoying" | chatter | none | chatter +0.5 |
| 0:20 | "garbis would hate this boss" | name (mid) | 5 + 0 + 5 = 10% | quiet, name marker +1 |
| … | 19 more name misses, more chatter | | name marker reaches +20, chatter +3 | |
| 6:00 | "garbis, what do you think of Malenia?" | name (edge) + question | 5 + 20 + 10 + 10 = 45% | **butts in**; both markers start cooling |
| 6:08 | (he finishes) | | boost on until 6:13 | |
| 6:10 | "lol yeah" | boosted chatter | 5 + 0 (chatter cooled 3 → 0) + 15 = 20% | quiet |
| 6:40 | "why is Malenia's waterfowl so broken?" | topic + question | 5 + 0 + 15 + 10 + 15 = 45% | **butts in** (name marker has cooled 20 → 0) |
| 7:30 | "garbis is quiet now" | name (mid) | 5 + 0 + 5 = 10% | quiet; cooling is over, so name marker +1 |

---

## 9. Code layout

### New: `garbis/server/garbis_server/chime.py`
```python
class Marker:              # one pressure value with lazy cooldown
    def value(now) -> float
    def miss(step, now)    # no-op while cooling
    def cool(now)          # start/continue cooldown from current value

class RecentTopics:
    def add(text, now)
    def matches(text, now) -> bool

def is_question(text) -> bool

class Chime:               # owns both markers, the topics, and the boost window
    def __init__(rng=random.random, clock=time.monotonic)
    def consider(text, address, source) -> Decision   # kind, chance, parts, won
    def chatter()                                     # ordinary phrase: chatter +0.5
    def butted_in()                                   # cool both markers
    def turn_ended(spoken: bool, butt_in: bool)       # start the boost
    def feed(text, said)                              # topics
```
`Decision.parts` breaks the chance down (base, marker, name, topic, question, boost) for the log line. `rng` and `clock` can be injected so the tests are deterministic.

### `config.py`
```python
# ---- butting in (PROBABILITY_MARKER_SYSTEM.md) ----
CHIME_BASE = 0.05
CHIME_CAP = 0.85
NAME_MARKER_STEP, NAME_MARKER_MAX = 0.01, 0.35
CHATTER_MARKER_STEP, CHATTER_MISS_STEP, CHATTER_MARKER_MAX = 0.005, 0.01, 0.20
CHIME_COOL_STEP, CHIME_COOL_EVERY = 0.05, 10.0          # −5% every 10 s
BUTT_IN_BOOST, BUTT_IN_BOOST_SECONDS = 0.15, 5.0
BONUS_MENTIONED, BONUS_NAMED = 0.05, 0.10
BONUS_TOPIC, BONUS_QUESTION, BONUS_TOPIC_QUESTION = 0.15, 0.10, 0.15
TOPIC_WINDOW_SECONDS = 600
TOPIC_MIN_SHARED, TOPIC_LONG_WORD = 2, 6
TOPIC_STOPWORDS = frozenset({...})
QUESTION_WORDS = ("what", "why", "how", ...)
BUTT_IN_NOTE = "\n\n[You overheard this; nobody asked you directly. Butt in with a quick line.]"
```
Removed: `_DECIDE_RUBRIC`, `_DECIDE_STRICT`, and the `"decide"` key in `MODES`.

### `conversation.py`
- `Conversation.__init__`: `self.chime = Chime()`.
- Idle-mic branch: replace the `named`/`mentioned` → `optional=True` path with the flow in §4, and add the topic-moment and boosted-chatter branches before the final `ignored`.
- Desktop branch: name moments roll the same way. Topic moments and chatter don't apply.
- Turn end (`finally` block): if `turn.butt_in`, call `chime.turn_ended(...)` and **skip** setting `followup_until`; otherwise keep today's follow-up logic. Call `chime.feed(...)` whenever he spoke.
- Remove `Turn.optional`, `_chime_in()`, and the `optional` plumbing in `_mic_turn` / `_start_turn` / `_route`.
- Log every roll in one line:
  `chime NAME 45% = base 5 + marker 20 + named 10 + q 10 | rolled 0.31 -> BUTT IN`
  `chime TOPIC 23.5% = base 5 + chatter 3.5 + topic 15 | rolled 0.77 -> quiet`

### `brain.py`
- Remove `should_chime_in()`.
- `stream_sentences(..., butt_in=False)` appends `BUTT_IN_NOTE` to the final user message when set.

### `transcript.py`
- `"butt in"` is logged as a tag (it isn't in `PLAIN_ACTIONS`). Nothing else changes.

### App
No changes are needed. The `heard` message already carries the action label, so it shows "butt in" / "ignored".

---

## 10. Tests

**New: `tests/test_chime.py`** (fake clock + fixed rng)
- The name marker climbs +1% per miss and stops at the cap.
- Chatter adds +0.5% to the chatter marker and never touches the name marker.
- Cooldown: −5% per 10 s, never below 0; misses during cooling don't add; a second butt-in keeps cooling from the current value.
- The boost applies only within 5 s of the end of a spoken butt-in, and a new butt-in restarts the window.
- Bonuses stack correctly, and the total is capped at 85%.
- Topics: a 2-keyword match, a long-word match, expiry after 10 min, and "garbis" or stopwords alone don't match.
- Question detection: a `?` ending and a leading question word.

**Updated: `tests/test_conversation.py`**
- A name mention with a forced win starts a turn with no model check; a forced loss doesn't start one.
- A topic-only phrase rolls; ordinary chatter doesn't roll outside the boost.
- After a butt-in turn there's no follow-up window, but the boost is active.
- After a "hey garbis" turn the follow-up window is unchanged and the markers are untouched.
- Remove the old `should_chime_in` tests and fakes.

---

## 11. Tuning

Every number lives in the `config.py` block above. The roll log lines show exactly why he did or didn't butt in. Things to watch on the first streams:
- **Too chatty:** lower `BONUS_TOPIC` or `CHATTER_MARKER_MAX` first. The topic matcher is the loosest piece.
- **Still too quiet:** raise `NAME_MARKER_STEP` (e.g. to 2%) before raising the base.
- **Topic false positives:** raise `TOPIC_LONG_WORD` or `TOPIC_MIN_SHARED`, or add the offending words to `TOPIC_STOPWORDS`.
