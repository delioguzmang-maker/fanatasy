"""Learning from past weeks (December 3): the Questionable discount, the score spread, the win-probability
check against real results, and the role false alarm of week 13."""

import csv
import math
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fantasy_autopilot import learn, role
from fantasy_autopilot.learn import TeamWeek
from fantasy_autopilot.models import Player
from mock_yahoo import MockYahoo
from test_engine import pilot

TZ = ZoneInfo("America/New_York")
SUNDAY = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)
SLOTS = ["QB", "RB", "RB", "WR", "WR", "TE", "W/R/T", "K", "DEF"]
POS = ["QB", "RB", "RB", "WR", "WR", "TE", "RB", "K", "DEF"]


def starter(pid="1", name="Bucky Irving", proj=18.7):
    return Player(pid=pid, name=name, position="RB", slot="RB", proj=proj, eligible=["RB", "W/R/T"])


# ------------------------------------------------------------------ role false alarm
def test_a_single_fumble_is_not_a_lost_job():
    alerts, _, _ = role.check_roster([starter()], lambda pid: "He also committed a fumble that stayed with Tampa Bay.",
                                     SUNDAY, TZ)
    assert alerts == []


def test_undated_role_news_after_a_normal_game_is_not_an_alert():
    news = "He was demoted to a backup role."
    quiet: list = []
    alerts, _, _ = role.check_roster([starter()], lambda pid: news, SUNDAY, TZ, usage={"1": (17.0, 16.0)}, quiet=quiet)
    assert alerts == [] and "17 toques" in quiet[0] and "no es alerta" in quiet[0]
    # the same news after a game where his touches fell is still an alert
    alerts, _, _ = role.check_roster([starter()], lambda pid: news, SUNDAY, TZ, usage={"1": (3.0, 16.0)})
    assert alerts and alerts[0].undated


# ------------------------------------------------------------ spread and calibration
def test_spread_scale_measures_how_far_scores_land_from_the_projection():
    sd = math.sqrt(400.0)
    tw = {(str(t), 1): TeamWeek(100.0, 100.0 + (1.5 if t % 2 else -1.5) * sd, 400.0) for t in range(60)}
    scale, n, raw = learn.spread_scale(tw)
    assert n == 60 and abs(raw - 1.5 * math.sqrt(60 / 59)) < 1e-6
    assert 1.0 < scale < raw                                   # pulled toward 1 with few team-weeks
    assert learn.spread_scale({})[0] == 1.0


def test_win_calibration_checks_the_favorite_against_who_won():
    tw = {("a", 1): TeamWeek(120.0, 130.0, 400.0), ("b", 1): TeamWeek(100.0, 90.0, 400.0),
          ("c", 1): TeamWeek(110.0, 95.0, 400.0), ("d", 1): TeamWeek(105.0, 99.0, 400.0)}
    results = {1: [("a", 130.0, "b", 90.0), ("c", 95.0, "d", 99.0)]}
    cal = learn.win_calibration(results, tw)
    assert cal["n"] == 2 and cal["favorito"] == 1                # a won as favorite; c was favorite and lost
    assert 0.0 < cal["brier"] < 0.5 and sum(b["n"] for b in cal["buckets"]) == 2


# ------------------------------------------------------------- the whole loop, engine
def _write_history(tmp_path):
    """12 teams x weeks 1-2 of cell 7d's file; team 'q' players were Questionable before kickoff."""
    rows, log = [], []
    for w in (1, 2):
        for t in range(1, 13):
            for i, pos in enumerate(POS):
                name = f"P{t}_{i}"
                proj = 10.0
                real = 10.0 + (4.0 if (t + i + w) % 2 else -4.0)
                status = ""
                if i in (1, 2, 3) and t <= 4:          # 12 Questionable starters a week who score half
                    status, real = "Q", 5.0
                rows.append({"semana": w, "team_id": str(t), "equipo": f"T{t}", "pid": f"{t}{i}", "jugador": name,
                             "pos": pos, "puesto": SLOTS[i], "proy": proj, "real": real, "nfl": "KC", "estado": ""})
                log.append({"time": f"2026-09-{10 + w}T12:00", "week": w, "pid": f"{t}{i}", "name": name, "pos": pos,
                            "team": "KC", "status": status, "practice": "", "proj": proj, "p_play": 1.0,
                            "slot": SLOTS[i], "sleeper_id": ""})
    for fname, data in (("historial_proyecciones.csv", rows), ("estado_log.csv", log)):
        with open(tmp_path / fname, "w", newline="") as fh:
            wr = csv.DictWriter(fh, fieldnames=list(data[0]))
            wr.writeheader()
            wr.writerows(data)


def test_learn_from_past_is_saved_and_used_by_the_forecast(tmp_path):
    _write_history(tmp_path)
    with MockYahoo() as mock:
        ap = pilot(mock, tmp_path)
        ap.state.data["resultados"] = {"1": [["1", 120.0, "2", 100.0], ["3", 90.0, "4", 101.0]]}
        res = ap.learn_from_past()
        q = res.data["q"]
        assert q["n"] == 24 and abs(q["raw"] - 0.5) < 1e-9
        learned = ap.learned_probs()["Q"]
        assert abs(learned - (24 * 0.5 + 30 * 0.75) / 54) < 1e-3      # measured, with the brake toward 0.75
        assert res.data["team_weeks"] == 24 and res.data["used"]
        assert res.data["after"]["n"] == 2
        assert "LO QUE APRENDÍ" in res.text and "un Q cuenta" in res.text
        # every cell uses it from now on: Jaylen Warren (Q) counts the learned discount
        fc = ap.forecast(3)
        warren = next(p for p in fc.roster.players if p.name == "Jaylen Warren")
        assert abs(warren.prob - learned) < 1e-3
        assert fc.q_learned and f"un Q cuenta {learned:.2f}, medido en tu liga" in "\n".join(
            __import__("fantasy_autopilot.report", fromlist=["x"]).forecast_lines(fc))
        assert abs(fc.sd_scale - ap.state.data["sd_scale"]) < 1e-9
