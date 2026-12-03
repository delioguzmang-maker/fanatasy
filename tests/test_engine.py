"""The whole autopilot against the local Yahoo mock, with fake Sleeper/ESPN data."""

from datetime import datetime, timezone

import pytest

from fantasy_autopilot.config import Config
from fantasy_autopilot.engine import Autopilot
from fantasy_autopilot.models import Game
from fantasy_autopilot.notify import Notifier
from fantasy_autopilot.yahoo.web import YahooWeb
from mock_yahoo import LEAGUE, TEAM, MockYahoo

COOKIES = [{"name": "T", "value": "session", "domain": "127.0.0.1", "path": "/"}]
FRIDAY = datetime(2026, 9, 25, 20, 0, tzinfo=timezone.utc)
SUNDAY_1145_ET = datetime(2026, 9, 27, 15, 45, tzinfo=timezone.utc)

ONE_PM = datetime(2026, 9, 27, 17, 0, tzinfo=timezone.utc)
FOUR_25 = datetime(2026, 9, 27, 20, 25, tzinfo=timezone.utc)
SNF = datetime(2026, 9, 28, 0, 20, tzinfo=timezone.utc)
GAMES = [
    Game("LAC", "KC", FOUR_25), Game("SF", "ARI", FOUR_25), Game("BAL", "CLE", FOUR_25),
    Game("NYG", "TEN", ONE_PM), Game("CIN", "PIT", ONE_PM), Game("DET", "CHI", ONE_PM),
    Game("JAX", "NE", ONE_PM), Game("IND", "BUF", ONE_PM), Game("HOU", "TB", ONE_PM),
    Game("ATL", "CAR", ONE_PM), Game("SEA", "DAL", FOUR_25), Game("LAR", "DEN", SNF),
]


class FakeSleeper:
    def __init__(self, statuses=None):
        self.statuses = statuses or {}

    def state(self):
        return {"week": 3, "season": "2026"}

    def match(self, yahoo_id="", name="", team="", position=""):
        info = self.statuses.get(yahoo_id)
        if info is None:
            return None
        return {"player_id": f"s{yahoo_id}", "injury_status": info.get("status"),
                "practice_participation": info.get("practice"), "news_updated": info.get("news")}

    def players(self):
        return {}

    def trending_adds(self, *a, **k):
        return []

    def projections(self, *a, **k):
        return {}


def pilot(mock, tmp_path, now=FRIDAY, sleeper=None, **cfg):
    config = Config(league_id=LEAGUE, team_id=TEAM, week=3, season=2026, state_dir=str(tmp_path),
                    use_trending=False, save_evidence=False, **cfg)
    web = YahooWeb(LEAGUE, TEAM, COOKIES, base_url=mock.base_url, delay=0)
    return Autopilot(config, cookies=COOKIES, web=web, sleeper=sleeper or FakeSleeper(),
                     notifier=Notifier(echo=False), games_fetcher=lambda season, week: GAMES,
                     now_fn=lambda: now)


def moves_of(result):
    return {(m.player.name, m.from_slot, m.to_slot) for m in result.data["moves"]}


def test_weekly_lineup_suggest_mode(tmp_path):
    with MockYahoo() as mock:
        res = pilot(mock, tmp_path, mode="sugerir").lineup()
        assert res.changed
        assert moves_of(res) == {
            ("Rashod Bateman", "WR", "BN"),
            ("Malik Nabers", "W/R/T", "WR"),
            ("Bhayshul Tuten", "BN", "W/R/T"),
        }
        assert "103.41 → 104.66" in res.text
        assert not mock.posts                      # suggest mode never writes


def test_weekly_lineup_automatic_mode_saves(tmp_path):
    with MockYahoo() as mock:
        res = pilot(mock, tmp_path, mode="automatico").lineup()
        assert res.writes and res.writes[0].ok, res.text
        assert mock.slots["41100"] == "W/R/T" and mock.slots["31883"] == "BN"


def test_gameday_does_nothing_far_from_kickoff(tmp_path):
    with MockYahoo() as mock:
        res = pilot(mock, tmp_path, mode="automatico").gameday()
        assert not res.notify and "Sin partidos" in res.title
        assert not any(g.startswith(f"/f1/{LEAGUE}/{TEAM}") for g in mock.gets)


def test_gameday_swaps_an_inactive_starter(tmp_path):
    with MockYahoo() as mock:
        mock.set_status("33423", "O")              # Warren ruled out at 11:30
        res = pilot(mock, tmp_path, now=SUNDAY_1145_ET, mode="automatico").gameday()
        assert res.changed and res.writes[0].ok, res.text
        assert mock.slots["33423"] == "BN"         # Warren benched
        assert mock.slots["41100"] == "RB"         # Tuten into his RB slot
        assert "Alineación ajustada" in res.title


def test_sleeper_news_escalates_status(tmp_path):
    fresh = FRIDAY.timestamp() - 3600
    sleeper = FakeSleeper({"33536": {"status": "Out", "news": fresh}, "33423": {"status": "Questionable", "practice": "Limited"}})
    with MockYahoo() as mock:
        res = pilot(mock, tmp_path, sleeper=sleeper).lineup()
        roster = {p.name: p for p in res.data["roster"].players}
        assert roster["Puka Nacua"].status == "O" and roster["Puka Nacua"].prob == 0.0
        assert roster["Jaylen Warren"].practice == "Limited" and roster["Jaylen Warren"].prob == pytest.approx(0.75)


def test_waivers_no_bid_when_nobody_helps(tmp_path):
    with MockYahoo() as mock:
        mock.free_agents["30150"] = ("Michael Pittman Jr.", "WR", "Waivers (Sep 30)", {w: 7.9 for w in range(1, 18)})
        res = pilot(mock, tmp_path).waivers()
        assert res.data["claims"] == []
        assert "No pujes" in res.text
        assert "Saldo FAAB: $83" in res.text and "$100" in res.text


def test_waivers_bid_for_a_real_upgrade(tmp_path):
    with MockYahoo() as mock:
        mock.free_agents["30150"] = ("Michael Pittman Jr.", "WR", "Waivers (Sep 30)", {w: 14.0 for w in range(1, 18)})
        res = pilot(mock, tmp_path).waivers()
        claims = res.data["claims"]
        assert claims and claims[0].add.name == "Michael Pittman Jr."
        assert claims[0].on_waivers and claims[0].drop is None   # there is an empty bench spot
        assert 25 <= claims[0].bid <= 41                           # value-based, capped at 50% of $83
        assert "saldo $83" in claims[0].bid_reason
        assert not mock.claims                                     # suggest mode: nothing submitted


def test_matchup_finds_opponent_mistakes(tmp_path):
    with MockYahoo() as mock:
        res = pilot(mock, tmp_path).matchup()
        audit = res.data["audit"]
        assert any("A.J. Brown (IR) está de titular" in x for x in audit.issues)
        assert any("Patrick Mahomes (23.91) está en la banca" in x for x in audit.issues)
        assert audit.optimal > audit.current
        assert 0.0 < res.data["win_probability"] < 1.0


def test_expired_session_becomes_urgent_notification(tmp_path):
    with MockYahoo() as mock:
        p = pilot(mock, tmp_path)
        p.web.session.cookies.clear()
        res = p.run("lineup")
        assert res.urgent and "Sesión de Yahoo vencida" in res.title


# ------------------------------------------------------------------ after the first real run

MONDAY_NIGHT = datetime(2026, 9, 29, 0, 25, tzinfo=timezone.utc)   # Mon 8:25 pm ET, week 3 over


def finished(games):
    return [Game(g.home, g.away, g.kickoff, "post") for g in games]


def test_waivers_ignore_points_already_scored(tmp_path):
    """Monday run: week 3 shows real points (20.0 for a TE who got lucky); only weeks 4+ count."""
    with MockYahoo() as mock:
        mock.first_projected = 4
        mock.free_agents["30150"] = ("Michael Pittman Jr.", "WR", "Waivers (Sep 30)", {**{w: 7.0 for w in range(1, 18)}, 3: 40.0})
        res = pilot(mock, tmp_path, now=MONDAY_NIGHT).waivers()
        assert res.data["claims"] == []                      # 7 pts/week never beats the starters
        assert "semana 4" in res.title
        pitt = next(c for c in res.data["candidates"] if c.pid == "30150")
        assert 3 not in pitt.weekly and pitt.owner == "W (Sep 30)"


def test_matchup_uses_real_points_once_games_are_over(tmp_path):
    with MockYahoo() as mock:
        p = pilot(mock, tmp_path, now=MONDAY_NIGHT)
        p.games_fetcher = lambda season, week: finished(GAMES)
        res = p.matchup()
        assert "Puntos ya anotados: 103.41 vs 99.42" in res.text
        assert "GANASTE" in res.text and res.data["win_probability"] == 1.0
        assert "Errores" not in res.text                      # nothing left to fix


def test_lineup_after_the_week_is_closed(tmp_path):
    with MockYahoo() as mock:
        p = pilot(mock, tmp_path, now=MONDAY_NIGHT)
        p.games_fetcher = lambda season, week: finished(GAMES)
        res = p.lineup()
        assert res.title == "Semana 3 cerrada" and not res.changed


def test_trade_for_a_free_agent_says_use_waivers(tmp_path):
    with MockYahoo() as mock:
        res = pilot(mock, tmp_path).trade(give=["Rashod Bateman"], get=["Michael Pittman Jr."])
        assert "no tiene dueño" in res.text and "waivers" in res.text
        assert "Veredicto" in res.text


def test_preview_next_opponent(tmp_path):
    with MockYahoo() as mock:
        res = pilot(mock, tmp_path).preview()
        pv = res.data
        assert pv["opp_name"] == "Rival FC" and pv["week"] == 3
        assert len(pv["slots"]) == 9
        assert "Posición por posición" in res.text and "Estrategia" in res.text
        assert 0 < pv["win_probability"] < 1


# ------------------------------------------------- win the week, byes, own projections
def _no_sf(week_with_bye=None):
    from fantasy_autopilot.models import Game as G
    no_sf = [g for g in GAMES if "SF" not in (g.home, g.away)] + [G("LV", "ARI", FOUR_25)]
    return lambda season, week: no_sf if week_with_bye in (None, week) else GAMES


def test_win_week_streams_a_qb_when_the_starter_is_on_bye(tmp_path):
    with MockYahoo() as mock:
        ap = pilot(mock, tmp_path)
        ap.games_fetcher = _no_sf()                       # Purdy (SF) on bye, Brissett (ARI) plays
        res = ap.win_week(week=3)
        best = res.data["options"][0]
        assert [a.name for a in best["adds"]] == ["Jacoby Brissett"]
        assert best["drops"] == []                                     # there is an open bench spot
        assert best["wp"] > res.data["wp"]
        assert "Brock Purdy (QB)" in res.text and "agrégalo YA" in res.text and "sin soltar a nadie" in res.text
        assert not mock.posts and not mock.claims                     # it only suggests


def test_win_week_drops_a_dead_roster_spot_before_a_useful_player(tmp_path):
    """The Malik Washington case: an injured player stuck on the bench (IR slot full) goes first,
    and this week's starter is never called a dead spot."""
    with MockYahoo() as mock:
        ap = pilot(mock, tmp_path)
        ap.games_fetcher = _no_sf(week_with_bye=3)                    # Purdy off this week: Jones starts
        load = ap.load_roster

        def full_roster(week, team_id=None):
            r = load(week, team_id=team_id)
            if team_id is None:
                for p in r.players:
                    if p.name == "Alec Pierce":
                        p.slot = "BN"                                  # injured, on the bench
                r.ir_size = 0                                          # no IR slot to put him in
            return r

        ap.load_roster = full_roster
        res = ap.win_week(week=3)
        best = res.data["options"][0]
        assert [a.name for a in best["adds"]] == ["Jacoby Brissett"]
        assert [d.name for d in best["drops"]] == ["Alec Pierce"]
        dead = [p.name for p, _ in res.data["dead"]]
        assert "Alec Pierce" in dead
        assert "Daniel Jones" not in dead                                # he starts this week
        assert "suelta a Alec Pierce (lugar muerto)" in res.text
        assert "la misma lista en las celdas 5d y 6" in res.text


def test_dead_spots_are_the_same_in_cells_5d_and_6(tmp_path):
    with MockYahoo() as mock:
        ap = pilot(mock, tmp_path)
        five_d = {p.name for p, _ in ap.win_week(week=3).data["dead"]}
        six = {p.name for p, _ in ap.waivers(week=3).data["dead_spots"]}
        assert five_d == six == {"Daniel Jones"}                         # backup QB with no bye to cover


def test_win_week_ignores_a_free_agent_whose_team_is_on_bye(tmp_path):
    with MockYahoo() as mock:
        ap = pilot(mock, tmp_path)
        ap.games_fetcher = lambda season, week: [g for g in GAMES if "SF" not in (g.home, g.away)]  # ARI too
        res = ap.win_week(week=3)
        assert all("Jacoby Brissett" not in [a.name for a in o["adds"]] for o in res.data["options"])


def test_bye_radar_flags_the_week_a_starter_is_off(tmp_path):
    with MockYahoo() as mock:
        ap = pilot(mock, tmp_path)
        ap.games_fetcher = _no_sf(week_with_bye=4)
        res = ap.bye_radar(weeks_ahead=3, week=3)
        weeks = {r["week"]: r for r in res.data["weeks"]}
        assert [p.name for p in weeks[4]["off"]] == ["Brock Purdy"]
        assert weeks[4]["total"] < weeks[5]["total"]
        assert "Semana 4" in res.text and "Titulares que no juegan: Brock Purdy (QB, SF)" in res.text
        assert "Daniel Jones" not in res.text                     # a bench player's bye costs nothing


def test_bye_radar_by_default_starts_after_the_week_cell_5d_covers(tmp_path):
    with MockYahoo() as mock:
        ap = pilot(mock, tmp_path)
        res = ap.bye_radar(weeks_ahead=2)
        assert [r["week"] for r in res.data["weeks"]] == [4, 5]
        assert "la semana 3 está en la 5d" in res.text


def test_own_projections_replace_yahoo_for_skill_players(tmp_path):
    from synth import SynthSleeper

    with MockYahoo() as mock:
        ap = pilot(mock, tmp_path, sleeper=SynthSleeper(), sleeper_bonus={}, projections="propia")
        ap.lines_fetcher = lambda: ""
        roster = ap.load_roster(3)
        ap.enrich(roster.players, 3)
        by = {p.name: p for p in roster.players}
        assert by["Brock Purdy"].yahoo_proj == 23.66 and by["Brock Purdy"].proj != 23.66
        assert by["Daniel Jones"].yahoo_proj is not None
        assert by["Cameron Dicker"].yahoo_proj is None              # kickers keep Yahoo's number
        own = ap.own_projections(3)
        assert by["Brock Purdy"].proj == own[("QB", "brock purdy")]


def test_own_projections_fall_back_to_yahoo_without_sleeper_rows(tmp_path):
    with MockYahoo() as mock:
        ap = pilot(mock, tmp_path)                      # FakeSleeper: no weekly rows
        roster = ap.load_roster(3)
        ap.enrich(roster.players, 3)
        assert all(p.yahoo_proj is None for p in roster.players)


def test_past_weeks_read_matchup_pages_and_the_exam_uses_them(tmp_path):
    from pathlib import Path

    from synth import SynthSleeper

    page = (Path(__file__).parent / "fixtures" / "matchup_page.html").read_text()
    with MockYahoo() as mock:
        mock.pages[f"/f1/{LEAGUE}/matchup"] = page
        ap = pilot(mock, tmp_path, sleeper=SynthSleeper(), sleeper_bonus={})
        ap.lines_fetcher = lambda: ""
        rows = ap.past_weeks()
        assert {r.week for r in rows} == {1, 2}
        assert all(r.team_id for r in rows)
        assert any(g.startswith(f"/f1/{LEAGUE}/matchup?") for g in mock.gets)
        assert (tmp_path / "historial_matchups.json").exists()
        res = ap.projection_exam(rows=rows)
        assert "EXAMEN de la proyección propia" in res.text
        assert res.data["exam"].weeks and res.data["exam"].yahoo is not None
        assert ap.state.data["own_projection_ok"] is res.data["use"]
        if not res.data["use"]:
            assert ap.own_projections(3) == {}          # lost the exam: Yahoo until it wins again


def test_projection_exam_prefers_cell_7d_history(tmp_path):
    import csv

    from synth import SynthSleeper

    sleeper = SynthSleeper()
    with open(tmp_path / "historial_proyecciones.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, ["semana", "team_id", "jugador", "pos", "puesto", "proy", "real", "nfl", "estado"])
        w.writeheader()
        for week in (1, 2, 3):
            for first, last, pos, team in sleeper.players[:10]:
                real = next(r for r in sleeper.rows("stats", 2026, week)
                            if r["player"]["last_name"] == last)["stats"]["pts_ppr"]
                w.writerow({"semana": week, "team_id": TEAM, "jugador": f"{first} {last}", "pos": pos, "puesto": pos,
                            "proy": 12.0, "real": real, "nfl": team, "estado": ""})
    with MockYahoo() as mock:
        ap = pilot(mock, tmp_path, sleeper=sleeper, sleeper_bonus={})
        ap.lines_fetcher = lambda: ""
        res = ap.projection_exam()
        assert not any("/matchup" in g for g in mock.gets)       # no pages needed
        assert res.data["rows"] == 30 and res.data["exam"].yahoo is not None



def test_auto_uses_yahoo_until_the_own_projection_passes_the_exam(tmp_path):
    from synth import SynthSleeper

    with MockYahoo() as mock:
        ap = pilot(mock, tmp_path, sleeper=SynthSleeper(), sleeper_bonus={})      # projections="auto"
        ap.lines_fetcher = lambda: ""
        assert ap.cfg.projections == "auto" and ap.own_projections(3) == {}
        roster = ap.load_roster(3)
        ap.enrich(roster.players, 3)
        assert all(p.yahoo_proj is None for p in roster.players)
        ap.state.data["own_projection_ok"] = True                                # cell 7e: it won
        assert ap.own_projections(3)


def test_scorecard_reads_the_logs_and_the_history(tmp_path):
    import csv
    import json

    with open(tmp_path / "historial_proyecciones.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, ["semana", "team_id", "jugador", "pos", "puesto", "proy", "real", "nfl", "estado"])
        w.writeheader()
        for name, pos, slot, real in (("Brock Purdy", "QB", "QB", 14.0), ("Daniel Jones", "QB", "BN", 20.0),
                                      ("Jacoby Brissett", "QB", "QB", 9.0)):
            w.writerow({"semana": 2, "team_id": TEAM, "jugador": name, "pos": pos, "puesto": slot, "proy": 15,
                        "real": real, "nfl": "SF", "estado": ""})
    (tmp_path / "decisiones_log.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"week": 2, "yahoo_now": {"Brock Purdy": "QB", "Daniel Jones": "BN"},
         "recomendado": {"Daniel Jones": "QB", "Brock Purdy": "BN"}},
        {"week": 2, "tipo": "waivers", "sugerencias": [{"add": "Jacoby Brissett", "add_pos": "QB",
                                                        "drop": "Daniel Jones", "drop_pos": "QB", "bid": 3}]},
    ]))
    with MockYahoo() as mock:
        ap = pilot(mock, tmp_path)
        res = ap.scorecard()
        [lw] = res.data["lineups"]
        assert (lw.played, lw.recommended, lw.best) == (14.0, 20.0, 20.0)
        assert res.data["suggestions"][0].net == -11.0
        assert "seguir la recomendación habría dado +6.0" in res.text
        assert "+6.0" in res.title


def test_waivers_log_their_suggestions(tmp_path):
    import json

    with MockYahoo() as mock:
        mock.free_agents["30150"] = ("Michael Pittman Jr.", "WR", "Waivers (Sep 30)", {w: 14.0 for w in range(1, 18)})
        res = pilot(mock, tmp_path).waivers()
        logged = [json.loads(x) for x in (tmp_path / "decisiones_log.jsonl").read_text().splitlines()]
        sug = [r for r in logged if r.get("tipo") == "waivers"]
        assert res.data["claims"] and sug
        assert sug[-1]["sugerencias"][0]["add"] == res.data["claims"][0].add.name



def test_standings_come_from_the_real_scores(tmp_path):
    from pathlib import Path

    html = (Path(__file__).parent / "fixtures" / "league_home.html").read_text()
    for score in ("110.50", "98.20", "120.00", "90.00"):          # Mi Equipo, Rival FC, Team A, Team B
        html = html.replace('Fz-lg">0.00<', f'Fz-lg">{score}<', 1)
    with MockYahoo() as mock:
        mock.pages[f"/f1/{LEAGUE}"] = html                          # the same final scores in weeks 1 and 2
        ap = pilot(mock, tmp_path)
        table = ap.standings(2)
        assert [(r["team_id"], r["w"], r["l"]) for r in table] == [("1", 2, 0), ("7", 2, 0), ("4", 0, 2), ("2", 0, 2)]
        assert table[1]["rank"] == 2 and table[1]["pf"] == 221.0       # ties on record go by points for
        assert ap.state.data["resultados"]["1"]                       # saved: finished weeks are read once
        gets = len(mock.gets)
        ap.standings(2)
        assert len(mock.gets) - gets <= 2                             # only the last week is read again


def test_every_cell_prints_the_same_game_numbers(tmp_path):
    with MockYahoo() as mock:
        mock.set_status("32671", "Q")                               # a doubtful starter changes the expected
        ap = pilot(mock, tmp_path)
        texts = {"4": ap.lineup().text, "5": ap.matchup().text, "5b": ap.preview().text, "5d": ap.win_week().text}
        fc = ap.forecast(3)
        lines = [f"  Tú:    suma simple {fc.my_simple:.2f} · esperado {fc.my_ev:.2f} ± {fc.my_sd:.0f}",
                 f"  Probabilidad de ganar: {fc.win_prob * 100:.0f}%"]
        for cell, text in texts.items():
            for line in lines:
                assert line in text, (cell, line)
        assert fc.my_simple > fc.my_ev                               # the doubtful QB is discounted
        assert "Método:" in texts["5d"] and "mismo cálculo en las celdas 4, 5, 5b y 5d" in texts["5b"]


def test_rival_fixes_use_the_same_discount_for_doubtful_players(tmp_path):
    from fantasy_autopilot.matchup import audit_lineup
    from fantasy_autopilot.models import Player

    starter = Player("1", "Jadarian Price", "RB", eligible=["W/R/T"], slot="W/R/T", proj=8.55)
    bench = Player("2", "Chimere Dike", "WR", eligible=["W/R/T"], slot="BN", proj=8.85, status="Q", p_play=0.75)
    audit = audit_lineup([starter, bench], ["W/R/T"])
    assert audit.issues == [] and audit.fixable == 0                  # 8.85 × 0.75 = 6.64 < 8.55: not a fix
