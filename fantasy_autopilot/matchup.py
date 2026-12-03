"""Matchup view: win probability and mistakes in the opponent's lineup."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional, Sequence

from .models import Player
from .optimizer import best_total
from .status import is_out

# Weekly scoring volatility as a fraction of the projection (coefficient of
# variation). Rough public estimates; used only for the win-probability number.
CV = {"QB": 0.40, "RB": 0.55, "WR": 0.60, "TE": 0.65, "K": 0.45, "DEF": 0.70}


def lineup_sd(players: Iterable[Player]) -> float:
    return math.sqrt(sum((CV.get(p.position, 0.6) * max(p.proj, 0.0)) ** 2 for p in players))


def team_sd(starters: Iterable[Player], scale: float = 1.0,
            sd_of: Callable[[Player], Optional[float]] = lambda p: None) -> float:
    """Spread of a lineup's final score, the same way for both teams: each starter's weekly variation and
    the chance he does not play; a game in progress counts half, a finished one nothing. `scale` is the
    correction learned from this league's past weeks (1.0 until there is enough history)."""
    var = 0.0
    for p in starters:
        if p.game_state == "post":
            continue
        if p.game_state == "in":
            var += (CV.get(p.position, 0.6) * max(p.proj, 0.0) * 0.5) ** 2
        else:
            var += player_var(p, sd_of(p))
    return math.sqrt(var) * scale


@dataclass
class Forecast:
    """The week's game, computed once and printed the same way by every cell."""
    week: int
    my_name: str
    opp_name: str
    opp_team_id: str
    my_simple: float           # plain sum of Yahoo's projections of the recommended starters
    my_ev: float               # expected: × chance of playing, plus the backup if one is ruled out
    my_sd: float
    my_now_ev: float           # the lineup as it is in Yahoo right now, same method
    opp_simple: float
    opp_ev: float              # the rival's best lineup, same method
    opp_sd: float
    opp_now_ev: float          # the rival's lineup as he has it right now
    win_prob: float            # against his best lineup
    win_prob_now: float        # if he leaves his lineup as it is
    live: bool                 # some games already started (actual points counted)
    source: str                # "Yahoo" or "propia"
    sd_scale: float = 1.0
    my_scored: float = 0.0
    opp_scored: float = 0.0
    my_pending: int = 0
    opp_pending: int = 0
    plan: object = None        # LineupPlan (mine)
    opp_plan: object = None    # LineupPlan (rival's best)
    roster: object = None
    opp_roster: object = None
    computed_at: float = 0.0
    q_factor: float = 0.75     # how much a Questionable player counts (measured in your league once 7f ran)
    q_learned: bool = False


def win_probability(my_mean: float, my_sd: float, opp_mean: float, opp_sd: float) -> float:
    sd = math.sqrt(my_sd ** 2 + opp_sd ** 2)
    if sd < 1e-9:  # every game is over: the score decides
        return 1.0 if my_mean > opp_mean else 0.0 if my_mean < opp_mean else 0.5
    z = (my_mean - opp_mean) / sd
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


@dataclass
class TeamOutlook:
    mean: float        # expected final score (points already scored + what is still to come)
    sd: float          # uncertainty of what is still to come
    scored: float      # points already on the board
    pending: int       # starters whose game has not finished


def team_outlook(starters: Iterable[Player]) -> TeamOutlook:
    mean = var = scored = 0.0
    pending = 0
    for p in starters:
        m, still_open = p.outlook()
        mean += m
        var += (CV.get(p.position, 0.6) * max(p.proj, 0.0) * still_open) ** 2
        if p.game_state in ("in", "post") and p.actual is not None:
            scored += p.actual
        if p.game_state != "post":
            pending += 1
    return TeamOutlook(mean, math.sqrt(var), scored, pending)


def started(p: Player) -> bool:
    return p.game_state in ("in", "post")


def movable_part(players: Sequence[Player], slots: Sequence[str]) -> tuple[list[Player], list[str]]:
    """Players whose games have not started, and the slots they can still fill."""
    free = list(slots)
    for p in players:
        if p.is_starter and started(p) and p.slot in free:
            free.remove(p.slot)
    return [p for p in players if p.slot != "IR" and not started(p)], free


@dataclass
class LineupAudit:
    current: float                   # what the lineup projects as set now
    optimal: float                   # best lineup available from the same roster
    issues: list[str] = field(default_factory=list)
    starters: list[Player] = field(default_factory=list)

    @property
    def fixable(self) -> float:
        return self.optimal - self.current


def _points(p: Player) -> float:
    """Expected points, the same discount used everywhere (a Questionable player counts × his chance of playing)."""
    return 0.0 if (p.on_bye or is_out(p.status)) else max(p.proj, 0.0) * p.prob


def audit_lineup(players: Sequence[Player], slots: Sequence[str]) -> LineupAudit:
    """How much a (usually the opponent's) lineup leaves on the bench."""
    active = [p for p in players if p.slot != "IR"]
    starters = [p for p in active if p.is_starter]
    current = sum(_points(p) for p in starters)
    optimal = best_total(active, slots, _points)
    issues = []
    bench = sorted((p for p in active if not p.is_starter), key=lambda p: -_points(p))
    flagged: set[str] = set()
    for p in starters:
        if _points(p) == 0.0:
            why = "bye" if p.on_bye else (p.status or "0 pts")
            sub = next((b for b in bench if b.can_fill(p.slot) and _points(b) > 0 and b.pid not in flagged), None)
            tail = f"; podría poner a {sub.name} ({_points(sub):.2f})" if sub else ""
            issues.append(f"{p.name} ({why}) está de titular con 0.00{tail}")
            if sub:
                flagged.add(sub.pid)
    for b in bench:
        if b.pid in flagged:
            continue
        worse = [s for s in starters if b.can_fill(s.slot) and 0 < _points(s) < _points(b) - 0.01]
        if worse and _points(b) > 0:
            w = min(worse, key=_points)
            issues.append(f"{b.name} ({_points(b):.2f}) está en la banca y {w.name} ({_points(w):.2f}) juega")
    return LineupAudit(current=current, optimal=optimal, issues=issues, starters=starters)


# --------------------------------------------------------------------------
# win probability, not only points
# --------------------------------------------------------------------------

def player_var(p: Player, sd_override: Optional[float] = None) -> float:
    """Variance of a player's weekly points, counting the chance he does not play."""
    sd = sd_override if sd_override is not None else CV.get(p.position, 0.6) * max(p.proj, 0.0)
    q = p.prob
    # mixture: plays (mean proj, var sd²) with prob q, else 0
    return q * (sd ** 2 + p.proj ** 2) - (q * p.proj) ** 2


@dataclass
class WinSwap:
    out_name: str
    in_name: str
    slot: str
    out_pid: str
    in_pid: str
    points_cost: float     # expected points given up (positive = fewer points)
    wp_before: float
    wp_after: float

    def describe(self) -> str:
        return (f"Pon a {self.in_name} en {self.slot} en lugar de {self.out_name}: pierdes "
                f"{self.points_cost:.2f} pts esperados pero tu probabilidad de ganar pasa de "
                f"{self.wp_before * 100:.0f}% a {self.wp_after * 100:.0f}% "
                f"({(self.wp_after - self.wp_before) * 100:+.1f} puntos).")


def win_prob_swap(
    assignments: Sequence,            # LineupPlan.assignments (slot, player)
    bench: Sequence[Player],
    my_mean: float,
    opp_mean: float,
    opp_sd: float,
    sd_of: Callable[[Player], Optional[float]] = lambda p: None,
    max_sacrifice: float = 1.5,
    min_gain: float = 0.01,
    sd_scale: float = 1.0,
) -> Optional[WinSwap]:
    """Best single starter/bench swap by win probability.

    Behind: a boom-or-bust player with a similar projection helps (more spread).
    Ahead: a steady one helps (less spread). Only swaps that give up at most
    `max_sacrifice` expected points are tried."""
    starters = [a.player for a in assignments if a.player is not None]
    var = sum(player_var(p, sd_of(p)) for p in starters)
    base = win_probability(my_mean, math.sqrt(max(var, 0.0)) * sd_scale, opp_mean, opp_sd)
    best: Optional[WinSwap] = None
    for a in assignments:
        p = a.player
        if p is None or p.locked:
            continue
        for b in bench:
            if b.locked or not b.can_fill(a.slot) or b.prob == 0 or b.on_bye:
                continue
            cost = p.expected - b.expected
            if cost > max_sacrifice:
                continue
            v = var - player_var(p, sd_of(p)) + player_var(b, sd_of(b))
            wp = win_probability(my_mean - cost, math.sqrt(max(v, 0.0)) * sd_scale, opp_mean, opp_sd)
            if wp - base >= min_gain and (best is None or wp > best.wp_after):
                best = WinSwap(p.name, b.name, a.slot, p.pid, b.pid, cost, base, wp)
    return best
