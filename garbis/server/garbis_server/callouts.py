"""
Danger callouts for constant watch (2026-12-10, BIG_UPDATE_PLAN.md §2.2-2.3, phase 5, server side).

The HUD reader (phase 3: pixel colours + OCR on small crops of the Fortnite HUD) turns each read into a `Hud`.
`Callouts.update()` compares it with what came before and returns **events**, not sentences:

    damage       big damage in ~2 s                           danger
    shield       shield just broke                            danger
    health       low (1) / critical (2)                       danger
    storm        storm closing while outside the zone (1) / in the storm (2)   danger
    no_heals     low (1) / critical (2) with no heals left    useful (but it outranks "health")
    ammo         low (1) / empty (2)                          useful
    mate:NAME    teammate low (1) / knocked (2)               useful
    infinites    the INFINITE INVASION banner                 just for fun ("oh no, the Infinites that we hate")

Severity keeps them from spamming: the same event at the same level is said once; a HIGHER level is always said,
even seconds later; it resets when the situation does (healed back up, left the storm). `best()` merges a burst
into the one that matters most. Lines are pre-written (config.CALLOUT_LINES), no LLM, so they play ~0.5 s after the
read. Fields the reader couldn't read are None and never fire anything.
"""
import random
import time
from dataclasses import dataclass, field
from typing import Optional

from . import config


@dataclass
class Hud:
    health: Optional[int] = None
    shield: Optional[int] = None
    heals: Optional[int] = None            # heal items in the inventory (meds, shields, food...)
    ammo: Optional[int] = None             # the weapon in hand
    storm_s: Optional[int] = None          # seconds until the storm moves / closes
    outside_zone: Optional[bool] = None    # outside the next safe zone
    in_storm: Optional[bool] = None        # standing in the storm now
    knocked: bool = False                  # I'm knocked: the health bar is knock health, no low-health callouts
    banner: Optional[str] = None           # a big top-centre banner on screen (hud.banner): "infinites"
    teammates: dict[str, tuple[Optional[int], bool]] = field(default_factory=dict)   # name -> (health, knocked)
    t: float = field(default_factory=time.monotonic)


@dataclass
class Event:
    key: str             # "damage", "health", "mate:Christy", ...
    level: int
    t: float

    @property
    def kind(self) -> str:
        return self.key.partition(":")[0]

    @property
    def name(self) -> str:
        return self.key.partition(":")[2]

    @property
    def rank(self) -> int:
        return config.CALLOUT_RANK.get((self.kind, self.level), 0)


class Callouts:
    def __init__(self):
        self.said: dict[str, int] = {}          # key -> highest level said since it last reset
        self.prev: Optional[Hud] = None
        self.totals: list[tuple[float, int]] = []   # (t, health + shield) for the damage window
        self.last_big_damage = -1e9
        self.banner_at: dict[str, float] = {}       # banner -> when it was last on screen
        # 2026-12-14: one stray read (scenery through an empty bar, a movie frame) mustn't be a callout
        self.levels: dict[str, list[int]] = {}      # "health" / "mate:NAME" -> its level in the last reads
        self.shield_before = 0                      # the last shield above 0 (a break needs CALLOUT_SHIELD_BREAK_FROM)
        self.shield_zeros = 0                       # reads in a row with shield 0

    def reset(self):
        """Back in the lobby / a new match: everything can be said again."""
        self.said.clear()
        self.prev, self.totals = None, []
        self.levels, self.shield_before, self.shield_zeros = {}, 0, 0

    def update(self, hud: Hud) -> list[Event]:
        """Events worth saying for this read (already filtered by severity), most important first."""
        c = config
        found: dict[str, int] = {}             # key -> level, this read
        resets: set[str] = set()

        # damage: health + shield down a lot within CALLOUT_DAMAGE_WINDOW_S
        if hud.health is not None and hud.shield is not None:
            total = hud.health + hud.shield
            self.totals = [(t, v) for t, v in self.totals if hud.t - t <= c.CALLOUT_DAMAGE_WINDOW_S] + [(hud.t, total)]
            hit = max(v for _, v in self.totals) - total >= c.CALLOUT_BIG_DAMAGE
            if self._confirmed("damage", int(hit)):           # still down on the next read: not one stray frame
                found["damage"] = 1
                self.last_big_damage = hud.t
            elif hud.t - self.last_big_damage > c.CALLOUT_DAMAGE_RESET_S:
                resets.add("damage")

        if hud.shield is not None:
            if hud.shield == 0:
                self.shield_zeros += 1
                if self.shield_zeros == c.CALLOUT_CONFIRM_READS and self.shield_before >= c.CALLOUT_SHIELD_BREAK_FROM:
                    found["shield"] = 1
            else:
                self.shield_before, self.shield_zeros = hud.shield, 0
                if hud.shield >= c.CALLOUT_SHIELD_RESET:
                    resets.add("shield")

        if hud.health is not None:
            level = 2 if hud.health <= c.CALLOUT_CRITICAL_HEALTH else 1 if hud.health <= c.CALLOUT_LOW_HEALTH else 0
            level = self._confirmed("health", level if hud.health > 0 else 0)
            if level:
                found["health"] = level
                if hud.heals == 0:
                    found["no_heals"] = level
            if hud.health >= c.CALLOUT_HEALTH_RESET:
                resets |= {"health", "no_heals"}
        else:
            self.levels.pop("health", None)         # knocked (no health bar): start counting again
        if hud.heals:
            resets.add("no_heals")

        if hud.in_storm:
            found["storm"] = 2
        elif hud.outside_zone and hud.storm_s is not None and hud.storm_s <= c.CALLOUT_STORM_S:
            found["storm"] = 1
        elif hud.in_storm is False and hud.outside_zone is False:
            resets.add("storm")

        if hud.ammo is not None:
            if hud.ammo == 0:
                found["ammo"] = 2
            elif hud.ammo <= c.CALLOUT_LOW_AMMO:
                found["ammo"] = 1
            elif hud.ammo >= 2 * c.CALLOUT_LOW_AMMO:
                resets.add("ammo")

        # a banner stays up a few seconds (several reads): said once, again only after it's been gone a while
        if hud.banner:
            found[hud.banner] = 1
            self.banner_at[hud.banner] = hud.t
        for name, seen in self.banner_at.items():
            if name != hud.banner and hud.t - seen > c.CALLOUT_BANNER_RESET_S:
                resets.add(name)

        for name, (hp, knocked) in hud.teammates.items():
            key = f"mate:{name}"
            level = 2 if knocked else 1 if hp is not None and 0 < hp <= c.CALLOUT_LOW_HEALTH else 0
            level = self._confirmed(key, level)
            if level:
                found[key] = level
            elif not knocked and hp is not None and hp >= c.CALLOUT_HEALTH_RESET:
                resets.add(key)
        for key in [k for k in self.levels if k.startswith("mate:") and k[5:] not in hud.teammates]:
            del self.levels[key]                    # no bar this read: start counting again

        for key in resets - set(found):
            self.said.pop(key, None)
        self.prev = hud
        events = [Event(k, lv, hud.t) for k, lv in found.items() if lv > self.said.get(k, 0)]
        return sorted(events, key=lambda e: e.rank, reverse=True)

    def _confirmed(self, key: str, level: int) -> int:
        """The level the last CALLOUT_CONFIRM_READS reads agree on (the lowest of them), 0 until there are that many."""
        last = self.levels[key] = (self.levels.get(key, []) + [level])[-config.CALLOUT_CONFIRM_READS:]
        return min(last) if len(last) >= config.CALLOUT_CONFIRM_READS else 0

    def mark_said(self, event: Event):
        self.said[event.key] = max(self.said.get(event.key, 0), event.level)
        if event.kind == "no_heals":             # "you're low and out of heals" covers "you're low" too
            self.said["health"] = max(self.said.get("health", 0), event.level)


def best(events: list[Event], now: float) -> Optional[Event]:
    """The one to say from a burst: fresh ones only (old news is worse than nothing), highest rank."""
    fresh = [e for e in events if now - e.t <= config.CALLOUT_STALE_S]
    return max(fresh, key=lambda e: (e.rank, e.t)) if fresh else None


def line_for(event: Event, mode: str, last: Optional[str] = None) -> str:
    """A pre-written line for the event, in the mode's voice, not the same one as `last` if there's a choice."""
    by_mode = config.CALLOUT_LINES[(event.kind, event.level)]
    options = by_mode.get(mode) or by_mode[config.DEFAULT_MODE]
    pick = [o for o in options if o != last] or options
    return random.choice(pick).format(name=event.name)
