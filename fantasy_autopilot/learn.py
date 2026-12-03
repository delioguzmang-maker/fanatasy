"""What past weeks teach: the league's real scoring, and who keeps missing his projection.

* ``scoring_bonus``: Sleeper counts 4 points per passing touchdown and -1 per
  interception. Comparing Sleeper's stats with the points Yahoo gave the same
  players finds this league's rule (e.g. 6 and -2 -> {"pass_td": 2, "pass_int": -1}),
  so Sleeper-based projections are in the league's scoring.
* ``chronic_misses``: your players who scored below (or above) Yahoo's projection
  in most weeks. Information for you; the own projections (ownproj.py) already learn
  each player's misses with a brake, so one wild game barely moves them.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import product
from typing import Any, Callable, Iterable, Optional, Sequence

import numpy as np

from .history import PastRow
from .models import Player
from .nfl import eligible_slots
from .optimizer import assign
from .sources.sleeper import league_points

SLOTS = ["QB", "RB", "RB", "WR", "WR", "TE", "W/R/T", "K", "DEF"]
BONUS_GRID = {"pass_td": (0.0, 1.0, 2.0), "pass_int": (0.0, -1.0), "pass_yd": (0.0, 0.01)}


def scoring_bonus(pairs: Iterable[tuple[dict[str, Any], float]], reception_points: float = 0.5,
                  min_better: float = 0.2) -> dict[str, float]:
    """`pairs` = (Sleeper stats of a passer's game, points Yahoo gave him). Returns the extra
    points per stat that make Sleeper match the league ({} when Sleeper already matches)."""
    pairs = [(s, float(y)) for s, y in pairs if s and y is not None and (s.get("pass_att") or s.get("pass_td")
                                                                         or s.get("pass_yd"))]
    if len(pairs) < 2:
        return {}

    def mae(bonus: dict[str, float]) -> float:
        return float(np.mean([abs((league_points(s, reception_points, bonus) or 0.0) - y) for s, y in pairs]))

    base = mae({})
    best, best_err = {}, base
    for values in product(*BONUS_GRID.values()):
        bonus = {k: v for k, v in zip(BONUS_GRID, values) if v}
        err = mae(bonus)
        if err < best_err - 1e-9:
            best, best_err = bonus, err
    return best if base - best_err >= min_better else {}


def chronic_misses(rows: Iterable[PastRow], mine: Callable[[PastRow], bool], min_games: int = 4) -> list[str]:
    by = defaultdict(list)
    for r in rows:
        if mine(r) and r.usable:
            by[r.name].append(r.pts - r.proj)
    out = []
    for name, d in by.items():
        if len(d) < min_games:
            continue
        below, above = sum(1 for x in d if x < 0), sum(1 for x in d if x > 0)
        if below >= 0.8 * len(d) or above >= 0.8 * len(d):
            word = "por debajo" if below > above else "por encima"
            out.append(f"{name}: {max(below, above)} de {len(d)} semanas {word} de Yahoo, "
                       f"promedio {np.mean(d):+.1f} pts")
    return sorted(out)


def lineup_points(rows: Sequence[PastRow], value: Callable[[PastRow], Optional[float]],
                  slots: Sequence[str] = SLOTS) -> float:
    """Real points of the lineup a projection would have chosen from these players."""
    players = [Player(pid=str(i), name=r.name, position=r.pos, eligible=eligible_slots([r.pos], slots),
                      proj=value(r) or 0.0) for i, r in enumerate(rows)]
    chosen = assign(players, slots, lambda p, s: p.proj + 1e-9)
    return float(sum(rows[int(p.pid)].pts or 0.0 for p in chosen if p is not None))


@dataclass
class LineupComparison:
    by_team_week: dict[tuple[str, int], dict[str, float]] = field(default_factory=dict)
    diff: float = 0.0          # own minus Yahoo, real points, all team-weeks
    se: float = 0.0            # how much of that luck alone explains (standard error of the total)
    better: int = 0
    worse: int = 0

    @property
    def same(self) -> int:
        return len(self.by_team_week) - self.better - self.worse


def lineup_comparison(rows_with_own: Sequence[tuple[PastRow, float]], slots: Sequence[str],
                      team_of: Callable[[PastRow], str]) -> LineupComparison:
    """For every team and week: the real points of the lineup Yahoo's projection picks, the one the
    own projection picks and the best possible (knowing the results)."""
    groups: dict[tuple[str, int], list[tuple[PastRow, float]]] = defaultdict(list)
    for r, p in rows_with_own:
        groups[(team_of(r), r.week)].append((r, p))
    out = LineupComparison()
    diffs = []
    for key, g in sorted(groups.items()):
        players = [r for r, _ in g]
        own = {id(r): p for r, p in g}
        t = {"yahoo": lineup_points(players, lambda r: r.proj, slots),
             "own": lineup_points(players, lambda r: own[id(r)], slots),
             "best": lineup_points(players, lambda r: r.pts, slots)}
        out.by_team_week[key] = t
        d = t["own"] - t["yahoo"]
        diffs.append(d)
        out.better += d > 0.01
        out.worse += d < -0.01
    if diffs:
        out.diff = float(sum(diffs))
        out.se = float(np.std(diffs, ddof=1) * np.sqrt(len(diffs))) if len(diffs) > 1 else 0.0
    return out


# ---------------------------------------------------------------- win-probability calibration
@dataclass
class TeamWeek:
    proj: float        # Yahoo's projection of the lineup the team played (sum of its starters)
    real: float        # points it scored
    var: float         # the model's variance of that lineup (same position spreads as the forecast)


def team_weeks(rows: Iterable[PastRow], team_of: Callable[[PastRow], str]) -> dict[tuple[str, int], TeamWeek]:
    """Starters' projections and real points for every team and finished week."""
    from .matchup import CV

    out: dict[tuple[str, int], TeamWeek] = {}
    for r in rows:
        if r.slot in ("BN", "IR") or r.proj is None or r.pts is None:
            continue
        t = out.setdefault((team_of(r), r.week), TeamWeek(0.0, 0.0, 0.0))
        t.proj += r.proj
        t.real += r.pts
        t.var += (CV.get(r.pos, 0.6) * max(r.proj, 0.0)) ** 2
    return {k: t for k, t in out.items() if t.proj > 30 and t.var > 0}


def spread_scale(tw: dict[tuple[str, int], TeamWeek], strength: float = 30.0,
                 lo: float = 0.7, hi: float = 1.6) -> tuple[float, int, Optional[float]]:
    """How far the league's scores land from their projection, against what the model assumes.

    z = (real - projection) / the model's spread, for every team-week; the league-wide bias is
    removed (it moves both teams of a game the same way). raw = spread of z (1.0 = the model is
    right), pulled toward 1.0 with `strength` team-weeks. Returns (scale, n, raw)."""
    z = [(t.real - t.proj) / math.sqrt(t.var) for t in tw.values()]
    n = len(z)
    if n < 2:
        return 1.0, n, None
    raw = float(np.std(z, ddof=1))
    scale = math.sqrt((n * raw ** 2 + strength) / (n + strength))
    return min(hi, max(lo, scale)), n, raw


def win_calibration(results: dict[int, list[tuple[str, float, str, float]]],
                    tw: dict[tuple[str, int], TeamWeek], scale: float = 1.0) -> dict[str, Any]:
    """The win probability the model would have given before every past game, against who won.

    Brier score: mean of (probability - result)²; 0.25 is a coin flip, lower is better."""
    from .matchup import win_probability

    cases = []
    for week, games in results.items():
        for a, sa, b, sb in games:
            ta, tb = tw.get((str(a), int(week))), tw.get((str(b), int(week)))
            if ta is None or tb is None or sa == sb:
                continue
            p = win_probability(ta.proj, math.sqrt(ta.var) * scale, tb.proj, math.sqrt(tb.var) * scale)
            fav = max(p, 1 - p)
            cases.append((fav, (p >= 0.5) == (sa > sb), (p - (1.0 if sa > sb else 0.0)) ** 2))
    if not cases:
        return {"n": 0}
    buckets = []
    for lo_, hi_ in ((0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 1.01)):
        sel = [c for c in cases if lo_ <= c[0] < hi_]
        if sel:
            buckets.append({"rango": f"{lo_:.0%}–{min(hi_, 1.0):.0%}", "n": len(sel),
                            "predicho": float(np.mean([c[0] for c in sel])),
                            "real": float(np.mean([c[1] for c in sel]))})
    return {"n": len(cases), "brier": float(np.mean([c[2] for c in cases])),
            "favorito": sum(c[1] for c in cases), "buckets": buckets}
