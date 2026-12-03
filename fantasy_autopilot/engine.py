"""The autopilot: reads Yahoo + free sources, decides with numbers, writes, notifies.

Tasks (all return a ``RunResult`` with a Spanish report):

* ``lineup()``   weekly lineup optimization (like FantasyPros Auto-Pilot's daily set)
* ``gameday()``  near kickoff: swap out starters ruled Out/inactive (runs every few minutes)
* ``waivers()``  add/drop + FAAB bid suggestions, optional automatic claims
* ``matchup()``  win probability and the opponent's lineup mistakes
* ``trade()``    trade evaluator
"""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import math
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import combinations
from pathlib import Path
from typing import Any, Callable, Optional, Sequence
from zoneinfo import ZoneInfo

from . import calibration
from . import history as hist_mod
from . import learn
from . import scorecard as score
from . import ownproj
from . import report as rpt
from . import role as role_mod
from .config import Config
from .matchup import (
    Forecast,
    audit_lineup,
    movable_part,
    started,
    team_outlook,
    team_sd,
    win_prob_swap,
    win_probability,
)
from .models import Game, Player, Roster, WriteResult
from .nfl import ALL_TEAMS, eligible_slots, norm_name, norm_team
from .notify import Notifier
from .optimizer import (
    OptimizerSettings,
    assign,
    best_total,
    current_plan,
    optimize_lineup,
    plan_moves,
    plan_objective,
)
from .sources import espn, schedule
from .sources.sleeper import Sleeper, injury_fields, league_points, row_key
from .status import DEFAULT_PROBS, SEVERITY, apply_status_model, is_out, norm_status
from .trade import evaluate_trade
from .waivers import (
    WaiverSettings,
    bench_upgrades,
    dead_spots,
    drop_costs,
    horizon,
    lineup_value,
    plan_claims,
    replacement_players,
    suggest_bid,
)
from .yahoo import parse
from .yahoo.cookies import CookieSource
from .yahoo.web import YahooSessionExpired, YahooWeb

OUT_TYPES = {"O", "NA", "IR", "PUP", "NFI", "SUSP", "COVID"}
FRESH_NEWS_HOURS = 72


@dataclass
class RunResult:
    task: str
    title: str
    text: str
    changed: bool = False
    urgent: bool = False
    notify: bool = True
    writes: list[WriteResult] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return f"{self.title}\n{self.text}"


class State:
    """Tiny JSON memory between runs: sent notifications, submitted claims."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data = json.loads(path.read_text())
        except (OSError, ValueError):
            self.data = {}

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.data, indent=1))
        except OSError:
            pass

    def seen(self, key: str, text: str) -> bool:
        digest = hashlib.sha256(text.encode()).hexdigest()[:16]
        if self.data.get("sent", {}).get(key) == digest:
            return True
        self.data.setdefault("sent", {})[key] = digest
        self.save()
        return False

    def should_send(self, key: str, text: str, urgent: bool, now: float,
                    resend_minutes: int = 30, max_resends: int = 4) -> tuple[bool, int]:
        """(send?, how many times it was already sent). New text: send. Same urgent text
        nobody acted on: send again every `resend_minutes`, at most `max_resends` times."""
        digest = hashlib.sha256(text.encode()).hexdigest()[:16]
        rec = self.data.setdefault("alerts", {}).get(key)
        if not rec or rec.get("digest") != digest:
            self.data["alerts"][key] = {"digest": digest, "t": now, "n": 1, "urgent": urgent}
            self.save()
            return True, 0
        if urgent and rec.get("n", 1) <= max_resends and now - rec.get("t", 0) >= resend_minutes * 60:
            rec["t"], rec["n"] = now, rec.get("n", 1) + 1
            self.save()
            return True, rec["n"] - 1
        return False, rec.get("n", 1)

    def resolve(self, key: str) -> bool:
        """True once when the last alert for `key` was urgent and is now resolved."""
        rec = self.data.get("alerts", {}).get(key)
        if rec and rec.get("urgent"):
            rec["urgent"] = False
            rec["digest"] = ""
            self.save()
            return True
        return False

    def log_decision(self, path: Path, record: dict) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass

    def cached_note(self, pid: str, now: float, ttl: float = 600) -> Optional[str]:
        rec = self.data.get("notes", {}).get(pid)
        return rec[1] if rec and now - rec[0] < ttl else None

    def put_note(self, pid: str, text: str, now: float) -> None:
        notes = self.data.setdefault("notes", {})
        notes[pid] = [now, text[:4000]]
        for k in [k for k, v in notes.items() if now - v[0] > 86400]:
            notes.pop(k, None)
        self.save()

    def claimed(self, week: int) -> set[str]:
        return set(self.data.get("claims", {}).get(str(week), []))

    def add_claim(self, week: int, pid: str) -> None:
        self.data.setdefault("claims", {}).setdefault(str(week), []).append(pid)
        self.save()


class Autopilot:
    def __init__(
        self,
        config: Config,
        cookies: CookieSource = "",
        web: Optional[YahooWeb] = None,
        sleeper: Optional[Sleeper] = None,
        notifier: Optional[Notifier] = None,
        browser: Any = None,
        games_fetcher: Optional[Callable[[int, int], list[Game]]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
        schedule_fetcher: Optional[Callable[[int, int], list[Game]]] = schedule.week_games,
        lines_fetcher: Optional[Callable[[], str]] = schedule.games_csv,
    ):
        self.cfg = config
        self.cookies = cookies
        self.web = web or YahooWeb(config.league_id, config.team_id, cookies,
                                   base_url=config.yahoo_base_url, delay=config.request_delay)
        if sleeper is None and config.use_sleeper:
            sleeper = Sleeper(cache_dir=config.state_path / "cache")
        self.sleeper = sleeper
        self.notifier = notifier or Notifier(
            ntfy_topic=config.ntfy_topic, ntfy_server=config.ntfy_server,
            telegram_token=config.telegram_token, telegram_chat_id=config.telegram_chat_id,
            email_to=config.email_to, smtp_user=config.smtp_user, smtp_password=config.smtp_password,
            echo=not config.quiet,
        )
        self._browser = browser
        self.games_fetcher = games_fetcher or espn.week_games
        self.schedule_fetcher = schedule_fetcher
        self.lines_fetcher = lines_fetcher   # nflverse schedule with betting lines (own projections)
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self.tz = ZoneInfo(config.timezone)
        self.state = State(config.state_path / "state.json")
        self.warnings: list[str] = []
        self._home: Optional[str] = None
        self._settings: Optional[parse.LeagueSettings] = None
        self._games: dict[int, dict[str, Game]] = {}
        self._own: dict[int, dict[tuple[str, str], float]] = {}
        self._own_at: dict[int, float] = {}
        self._forecasts: dict[int, Forecast] = {}
        self.role_quiet: list[str] = []      # role news left out because his last game was normal
        self._bonus: Optional[dict[str, float]] = None
        self._implied: Optional[dict[tuple[int, int, str], float]] = None

    # ------------------------------------------------------------ helpers
    @property
    def team_url(self) -> str:
        return f"{self.web.base_url}/f1/{self.cfg.league_id}/{self.cfg.team_id}"

    def opt_settings(self) -> OptimizerSettings:
        hedge = self.cfg.hedge_reliability
        if self.cfg.mode == "sugerir":
            hedge = min(hedge, self.cfg.hedge_reliability_sugerir)  # a person must make the swap in time
        return OptimizerSettings(
            hedge_reliability=hedge,
            uncertain_penalty=self.cfg.uncertain_penalty,
            assume_autoswap=self.cfg.assume_autoswap,
        )

    def waiver_settings(self) -> WaiverSettings:
        return WaiverSettings(
            discount=self.cfg.discount, last_week=self.cfg.last_week,
            full_budget_ppw=self.cfg.full_budget_ppw, max_pct=self.cfg.max_bid_pct,
            min_bid=self.cfg.min_bid, max_claims=self.cfg.max_claims,
            min_gain=self.cfg.min_claim_gain, never_drop=set(self.cfg.never_drop),
            max_bid_kdef=self.cfg.max_bid_kdef,
        )

    def browser(self) -> Any:
        if self._browser is None:
            if importlib.util.find_spec("playwright") is None:
                return None
            from .yahoo.browser import YahooBrowser

            evidence = self.cfg.state_path / "evidencia" if self.cfg.save_evidence else None
            self._browser = YahooBrowser(
                self.cfg.league_id, self.cfg.team_id, self.cookies, base_url=self.web.base_url,
                headless=self.cfg.headless, evidence_dir=evidence,
                executable_path=self.cfg.chromium_path or None,
            )
        return self._browser

    def league_home(self) -> str:
        if self._home is None:
            self._home = self.web.league_home().html
        return self._home

    def week(self) -> int:
        if self.cfg.week:
            return int(self.cfg.week)
        try:
            week = parse.parse_current_week(self.league_home())
            if week:
                return week
        except YahooSessionExpired:
            raise
        except Exception as exc:  # noqa: BLE001
            self.warnings.append(f"no pude leer la semana en Yahoo: {exc}")
        if self.sleeper:
            return int(self.sleeper.state()["week"])
        raise RuntimeError("No se pudo determinar la semana; ponla en la configuración (week).")

    def season(self) -> int:
        if self.cfg.season:
            return int(self.cfg.season)
        if self.sleeper:
            try:
                return int(self.sleeper.state()["season"])
            except Exception:  # noqa: BLE001
                pass
        now = self.now_fn()
        return now.year if now.month >= 3 else now.year - 1

    def league_settings(self) -> parse.LeagueSettings:
        if self._settings is None:
            try:
                self._settings = self.web.settings()
            except YahooSessionExpired:
                raise
            except Exception as exc:  # noqa: BLE001
                self.warnings.append(f"no pude leer la configuración de la liga: {exc}")
                self._settings = parse.LeagueSettings()
        return self._settings

    def games(self, week: int) -> dict[str, Game]:
        """Kickoff times: ESPN first, then the public nflverse schedule (ESPN blocks Colab)."""
        if week not in self._games:
            self._games[week] = {}
            if self.cfg.use_espn:
                errors = []
                for name, fetch in (("ESPN", self.games_fetcher), ("nflverse", self.schedule_fetcher)):
                    if fetch is None:
                        continue
                    try:
                        found = fetch(self.season(), week)
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"{name}: {exc}")
                        continue
                    if found:
                        self._games[week] = espn.games_by_team(found)
                        break
                    errors.append(f"{name}: sin partidos de la semana {week}")
                if not self._games[week]:
                    self.warnings.append("sin calendario de partidos (" + "; ".join(errors) + ")")
        return self._games[week]

    def resolve(self, names: Sequence[str], players: Sequence[Player]) -> set[str]:
        keys = {norm_name(n) for n in names} | set(names)
        return {p.pid for p in players if p.pid in keys or norm_name(p.name) in keys}

    # ---------------------------------------------------------- loading
    def load_roster(self, week: int, team_id: Optional[str] = None) -> Roster:
        page, tp = self.web.team_page(team_id=team_id, week=week)
        if not tp.rows:
            raise RuntimeError(
                "No se leyó ningún jugador en la página del equipo. Puede que Yahoo haya cambiado la "
                f"página; revisa {page.url}"
            )
        mine = team_id is None or str(team_id) == self.cfg.team_id
        if mine and not tp.has_selects:
            self.warnings.append("La página no muestra los menús de posición; no se podrá guardar la alineación.")
        slots = tp.starting_slots or self.league_settings().starting_slots
        if not slots:
            raise RuntimeError("No se pudieron leer las posiciones de la alineación de tu liga.")
        players = []
        for r in tp.rows:
            positions = r.positions or [s for s in r.eligible if s in ("QB", "RB", "WR", "TE", "K", "DEF")][:1]
            players.append(Player(
                pid=r.pid,
                name=r.name,
                position=positions[0] if positions else "",
                team=r.team,
                eligible=r.eligible or eligible_slots(positions, slots),
                slot=r.slot,
                proj=r.proj or 0.0,
                status=r.status,
                locked=bool(mine and tp.has_selects and r.editable is not True),
                ir_eligible=r.ir_eligible,
                on_bye=r.on_bye,
                game_text=r.game_text,
                raw_text=r.raw_text,
            ))
        if mine:
            bad_ir = [p.name for p in players if p.slot == "IR"
                      and p.status not in ("IR", "O", "PUP", "NFI", "SUSP", "D", "NA", "COVID")]
            if bad_ir:
                self.warnings.append("URGENTE: en IR está alguien que ya no califica (" + ", ".join(bad_ir)
                                     + "). Yahoo bloquea tus altas y bajas hasta que lo saques del IR.")
        return Roster(
            league_id=self.cfg.league_id, team_id=str(team_id or self.cfg.team_id), week=week, slots=slots,
            players=players, bench_size=tp.bench_size, ir_size=tp.ir_size, team_name=tp.team_name,
            faab_balance=tp.faab_balance, fetched_at=self.now_fn(),
        )

    def enrich(self, players: Sequence[Player], week: int) -> None:
        """Kickoff times (ESPN), injury news (Sleeper), probabilities of playing."""
        now = self.now_fn()
        games = self.games(week)
        from_text = 0
        for p in players:
            g = games.get(p.team)
            if g is not None:
                p.kickoff = g.kickoff
                p.game_state = g.state if g.state in ("pre", "in", "post") else ""
                if g.state in ("in", "post") or g.kickoff <= now:
                    p.locked = True
                    p.game_state = p.game_state if p.game_state != "pre" else "in"
            elif len(games) >= 10 and p.team:
                p.on_bye = True  # full slate known and his team is not in it
            else:
                # no schedule at all: use Yahoo's own "Sun 1:00 pm" text (configured time zone)
                p.kickoff = kickoff_from_text(p.game_text, now, self.tz)
                if p.kickoff is not None:
                    from_text += 1
                    if p.kickoff <= now:
                        p.locked = True
                        p.game_state = "in"
            if re.search(r"\bFinal\b", p.game_text):
                p.locked, p.game_state = True, "post"
        if from_text:
            self.warnings.append(f"horarios tomados del texto de Yahoo ({from_text} jugadores), hora de {self.cfg.timezone}")
        missing_time = [p for p in players if p.kickoff is None and not p.on_bye and p.slot != "IR"
                        and p.game_state != "post"]
        if missing_time:
            sample = missing_time[0]
            self.warnings.append(
                "sin hora de partido para: " + ", ".join(p.name for p in missing_time[:6])
                + " (sin hora no se planean cambios de último minuto). Texto de Yahoo para "
                + f"{sample.name}: «{sample.raw_text[:120]}»"
            )
        if self.sleeper:
            if now.astimezone(self.tz).weekday() in (0, 3, 6) and hasattr(self.sleeper, "max_age_hours"):
                self.sleeper.max_age_hours = 0.33   # Monday, Thursday, Sunday: injuries change by the hour
            try:
                self._merge_sleeper(players, now)
            except Exception as exc:  # noqa: BLE001
                self.warnings.append(f"Sleeper no respondió (sin noticias de lesiones extra): {exc}")
        missing = any(p.proj == 0 and not p.on_bye and not is_out(p.status) and p.slot != "IR" for p in players)
        if self.cfg.projections in ("sleeper", "blend") or missing:
            self._sleeper_projections(players, week)
        if self.cfg.projections in ("propia", "auto"):
            self.apply_own(players, week)
        probs = self.status_probs()
        apply_status_model(players, self.cfg.p_play_overrides, probs)
        lead = timedelta(minutes=self.cfg.inactives_posted_minutes)
        for p in players:
            if (p.status in ("Q", "D") and p.kickoff is not None and not p.locked
                    and now < p.kickoff <= now + lead and p.prob < self.cfg.active_q_factor):
                p.p_play = self.cfg.active_q_factor  # inactive lists are out (~90 min before) and he is not on it
                p.notes.append("activo: la lista de inactivos ya salió y no está en ella")

    def _merge_sleeper(self, players: Sequence[Player], now: datetime) -> None:
        rank = {code: i for i, code in enumerate(SEVERITY)}
        for p in players:
            sp = self.sleeper.match(p.pid, p.name, p.team, p.position)
            if not sp:
                continue
            info = injury_fields(sp)
            p.sleeper_id = info["sleeper_id"]
            p.practice = info["practice"] or p.practice
            s_status = norm_status(info["injury_status"])
            if not s_status or rank.get(s_status, 99) >= rank.get(p.status, 99):
                continue
            fresh = info["news_updated"] and now.timestamp() - info["news_updated"] < FRESH_NEWS_HOURS * 3600
            agree_injured = p.status in ("Q", "D") and s_status in OUT_TYPES
            if fresh or agree_injured:
                p.notes.append(f"Sleeper: {info['injury_status']} (Yahoo: {p.status or 'sano'})")
                p.status = s_status

    def _sleeper_projections(self, players: Sequence[Player], week: int) -> None:
        if not self.sleeper:
            return
        try:
            rec = self.league_settings().reception_points
            proj = self.sleeper.projections(self.season(), week, 1.0 if rec is None else rec)
        except Exception as exc:  # noqa: BLE001
            self.warnings.append(f"sin proyecciones de Sleeper: {exc}")
            return
        w = self.cfg.blend_weight
        for p in players:
            s = proj.get(p.sleeper_id or "")
            if s is None:
                continue
            if self.cfg.projections == "sleeper" or (p.proj == 0 and not p.on_bye and not is_out(p.status)):
                p.proj = s
            elif self.cfg.projections == "blend":
                wp = self.cfg.blend_weight_pos.get(p.position, 0.0) if self.cfg.blend_weight_pos else w
                scale = self.cfg.blend_scale_pos.get(p.position, 1.0)
                p.proj = round((1 - wp) * p.proj + wp * s * scale, 2)

    # ---------------------------------------------------- own projections
    def reception_points(self) -> float:
        rec = self.league_settings().reception_points
        return 1.0 if rec is None else rec

    def scoring_bonus(self) -> dict[str, float]:
        """Extra points per Sleeper stat that put Sleeper in this league's scoring (6-point passing
        touchdowns...). Learned once from your team's finished weeks unless set in the config."""
        if self.cfg.sleeper_bonus is not None:
            return dict(self.cfg.sleeper_bonus)
        if self._bonus is None:
            saved = self.state.data.get("sleeper_bonus")
            self._bonus = dict(saved) if isinstance(saved, dict) else self._learn_bonus()
        return self._bonus

    def _learn_bonus(self) -> dict[str, float]:
        pairs = []
        try:
            current = self.week()
            for w in range(current - 1, max(0, current - 4), -1):
                page = self.web.get(f"/{self.cfg.team_id}", {"week": str(w)})
                stats = {row_key(r): r.get("stats") or {} for r in self.sleeper.rows("stats", self.season(), w, final=True)}
                for r in parse.parse_team_page(page.html).rows:
                    pos = (r.positions or [""])[0]
                    if pos == "QB" and r.proj is not None:
                        st = stats.get(ownproj.player_key(pos, r.name, r.team))
                        if st:
                            pairs.append((st, r.proj))
        except YahooSessionExpired:
            raise
        except Exception as exc:  # noqa: BLE001
            self.warnings.append(f"no pude comprobar la puntuación de QB de tu liga: {exc}")
            return {}
        bonus = learn.scoring_bonus(pairs, self.reception_points())
        if len(pairs) >= 2:
            self.state.data["sleeper_bonus"] = bonus
            self.state.save()
        return bonus

    def implied(self) -> dict[tuple[int, int, str], float]:
        if self._implied is None:
            try:
                season = self.season()
                text = self.lines_fetcher() if self.lines_fetcher else ""
                self._implied = schedule.implied_totals(text, range(season - self.cfg.own_past_seasons, season + 1))
            except Exception as exc:  # noqa: BLE001
                self.warnings.append(f"sin líneas de apuestas (nflverse): {exc}")
                self._implied = {}
        return self._implied

    def own_model(self) -> ownproj.OwnProjections:
        return ownproj.OwnProjections(self.sleeper, self.season(), self.reception_points(), self.scoring_bonus(),
                                      self.implied(), past_seasons=self.cfg.own_past_seasons,
                                      positions=self.cfg.own_positions)

    def own_projections(self, week: int) -> dict[tuple[str, str], float]:
        """{(pos, name key): own projection} for `week` ({} when Sleeper is off or fails)."""
        if self.cfg.projections not in ("propia", "auto") or not self.sleeper or not hasattr(self.sleeper, "rows"):
            return {}
        if self.cfg.projections == "auto" and self.state.data.get("own_projection_ok") is not True:
            return {}   # it has not beaten Yahoo in this league's exam (cell 7e): Yahoo
        if week not in self._own or time.time() - self._own_at.get(week, 0) > 1800:   # Sunday loop: refresh
            self._own[week] = {}
            self._own_at[week] = time.time()
            try:
                model = self.own_model()
                last = self.games(week - 1) if week > 1 else {}
                final = {g.home for g in last.values() if g.state == "post"} | {
                    g.away for g in last.values() if g.state == "post"}
                model.load(week, final_teams={week - 1: final} if last and len(final) < len(last) else None)
                self._own[week] = model.project(week)
            except YahooSessionExpired:
                raise
            except Exception as exc:  # noqa: BLE001
                self.warnings.append(f"proyección propia no disponible, uso la de Yahoo: {exc}")
        return self._own[week]

    def apply_own(self, players: Sequence[Player], week: int) -> int:
        """Replace Yahoo's projection of `week` with the own one (Yahoo's stays in yahoo_proj)."""
        own = self.own_projections(week)
        n = 0
        for p in players:
            if p.position not in self.cfg.own_positions:
                continue
            v = own.get(ownproj.player_key(p.position, p.name, p.team))
            if v is None or p.on_bye:
                continue
            if p.yahoo_proj is None:
                p.yahoo_proj = p.proj
            p.proj = v
            if week in p.weekly:
                p.weekly[week] = v
            n += 1
        return n

    # ------------------------------------------------------------ writes
    def write_lineup(self, target: dict[str, str], week: int) -> Optional[WriteResult]:
        """Save slot changes (None in "sugerir" mode, where nothing is written)."""
        if self.cfg.mode == "sugerir":
            return None
        dry = self.cfg.mode == "simulacro"
        result: Optional[WriteResult] = None
        if self.cfg.writer in ("auto", "http"):
            try:
                result = self.web.set_lineup(target, week, dry_run=dry)
            except YahooSessionExpired:
                raise
            except Exception as exc:  # noqa: BLE001
                result = WriteResult(False, "lineup", f"guardado por HTTP falló: {exc}")
            if result.ok or self.cfg.writer == "http":
                return result
            self.warnings.append(f"{result.detail}; intento con el navegador")
        browser = self.browser()
        if browser is None:
            return result or WriteResult(False, "lineup", "Playwright no está instalado (pip install playwright)")
        return browser.set_lineup(target, week, dry_run=dry)

    # ------------------------------------------------------------- tasks
    def lineup(self, gameday: bool = False, week: Optional[int] = None) -> RunResult:
        self.warnings = []
        week = week or self.week()
        roster = self.load_roster(week)
        self.enrich(roster.players, week)
        active = [p for p in roster.players if p.slot != "IR"]
        if active and all(p.locked for p in active):
            self.attach_actuals(roster)
            scored = sum(p.actual or 0.0 for p in roster.players if p.is_starter)
            text = (f"Todos tus partidos de la semana {week} ya empezaron o terminaron: no se puede cambiar nada."
                    + (f"\nPuntos de tus titulares: {scored:.2f}." if scored else "")
                    + f"\nPara preparar la semana {week + 1} usa «Próximo rival» y «Waivers».")
            return RunResult("gameday" if gameday else "lineup", f"Semana {week} cerrada", text,
                             notify=not gameday, data={"week": week, "roster": roster, "moves": []})
        if self.cfg.log_status:
            try:
                calibration.log_statuses(self.cfg.state_path / "estado_log.csv", week, roster.players, self.now_fn())
            except OSError as exc:
                self.warnings.append(f"no pude guardar estado_log.csv: {exc}")
        role_alerts: list[role_mod.RoleAlert] = []
        role_good: list[str] = []
        role_applied = False
        if self.cfg.role_check:
            role_alerts, role_good = self.role_alerts(roster)
            if role_alerts and self.cfg.role_auto_swap and self.cfg.writes_enabled:
                by_pid = roster.by_pid()
                for a in role_alerts:
                    by_pid[a.player_pid].proj = round(by_pid[a.player_pid].proj * a.factor, 2)
                role_applied = True
        opt = self.opt_settings()
        before = current_plan(roster.players, roster.slots, opt)
        plan = optimize_lineup(
            roster.players, roster.slots, opt,
            pins_start=self.resolve(self.cfg.pins_start, roster.players),
            pins_bench=self.resolve(self.cfg.pins_bench, roster.players),
        )
        role_line, role_gain, role_out = "", 0.0, ""
        if role_alerts and not role_applied:
            role_line, role_gain, role_out = self._role_replan(roster, plan, role_alerts, opt)
        moves = plan_moves(roster.players, plan)
        obj_before, _ = plan_objective(before, opt)
        obj_after, _ = plan_objective(plan, opt)
        gain = obj_after - obj_before
        forced = [a.player for a in before.assignments
                  if a.player and not a.player.locked and a.player.prob == 0.0]
        empty = [a.slot for a in before.assignments if a.player is None]
        threshold = self.cfg.gameday_min_gain if gameday else self.cfg.min_gain
        decided = bool(moves) and (gain >= threshold or ((forced or empty) and gain > 0.01))
        writes = []
        if decided:
            written = self.write_lineup({m.player.pid: m.to_slot for m in moves}, week)
            if written is not None:
                writes.append(written)
        stuck = [p for p in forced if p.pid in {x.pid for x in plan.starters()}]
        text = rpt.lineup_report(
            week, self.cfg.mode, roster.players, before, plan, moves, obj_before, obj_after,
            decided, threshold, writes, opt, self.tz, self.warnings, self.team_url,
        )
        extra: list[str] = []
        if role_alerts:
            extra.append("ALERTA DE ROL (titular activo que puede no jugar mucho):")
            extra += [f"  ⚠ {a.describe(with_swap=False)}" for a in role_alerts]
            if role_line:
                extra.append(f"  → {role_line}")
            if role_applied:
                extra.append("  (modo automático con role_auto_swap: la alineación de arriba ya lo cuenta)")
            else:
                extra.append("  Las palabras clave pueden dar falsas alarmas: lee la noticia y cambia tú en Yahoo.")
        if role_good:
            extra += ["  ✓ " + g for g in role_good]
        holes = [a.slot for a in plan.assignments if a.player is None or (a.player.prob == 0 and not a.player.locked)]
        rescue: list[str] = []
        if holes and self.cfg.fa_rescue:
            rescue = self.fa_rescue(week, roster, holes)
            if rescue:
                extra.append("PUESTO SIN REEMPLAZO EN TU BANCA: agente libre que juega más tarde:")
                extra += [f"  → {r}" for r in rescue]
        wswap, fc = None, None
        if not gameday:
            try:
                fc = self.forecast(week, roster=roster, plan=plan)
            except YahooSessionExpired:
                raise
            except Exception as exc:  # noqa: BLE001
                self.warnings.append(f"sin rival para la probabilidad de ganar: {exc}")
        if fc is not None:
            extra += rpt.forecast_lines(fc)
            if self.cfg.win_prob_lineup:
                wswap = self.win_prob_advice(roster, plan, fc)
                if wswap is not None:
                    extra.append("PARA GANAR, NO SOLO SUMAR PUNTOS:")
                    extra.append(f"  → {wswap.describe()}")
        now = self.now_fn()
        if decided and self.cfg.mode == "sugerir":
            kicks = [m.player.kickoff for m in moves if m.player.kickoff is not None and m.player.kickoff > now]
            if kicks:
                first = min(kicks)
                extra.append(f"PLAZO: haz estos cambios en Yahoo antes de las {rpt.when(first, self.tz)} "
                             "(empieza el primer partido de los jugadores que se mueven). Esta alerta se repite "
                             "hasta que Yahoo muestre la alineación nueva.")
        pending = [p for p in roster.players if p.slot != "IR" and not p.locked and p.kickoff is not None
                   and p.kickoff > now and (p.is_starter or 0 < p.prob < 1)]
        if pending:
            nxt = min(pending, key=lambda p: p.kickoff)
            check = nxt.kickoff - timedelta(minutes=85)
            if check > now:
                extra.append(f"PRÓXIMO CONTROL: {rpt.when(check, self.tz)}, cuando salen los inactivos del partido de "
                             f"{nxt.name} ({rpt.when(nxt.kickoff, self.tz)}). Revisa ahí también la alerta de rol.")
        if extra:
            text += "\n" + "\n".join(extra)
        self.state.log_decision(self.cfg.state_path / "decisiones_log.jsonl", {
            "time": now.isoformat(timespec="minutes"), "week": week, "gameday": gameday, "mode": self.cfg.mode,
            "yahoo_now": {p.name: p.slot for p in roster.players},
            "recomendado": {next((x.name for x in roster.players if x.pid == pid), pid): s
                            for pid, s in plan.target_slots().items()},
            "estados": {p.name: [p.status, round(p.proj, 2), round(p.prob, 2)] for p in roster.players},
            "alertas_rol": [[a.name, a.factor, a.sentences, a.usage_note] for a in role_alerts],
            "cambios": [m.describe() for m in moves], "decidido": decided,
            "escrito": [w.detail for w in writes],
        })
        failed = any(not w.ok for w in writes)
        role_urgent = role_gain > 0.01 and not role_applied
        urgent = (failed or bool(stuck) or (gameday and decided and self.cfg.mode == "sugerir")
                  or role_urgent or bool(rescue))
        if gameday:
            title = ("⚠ Cambia tu alineación YA" if decided and self.cfg.mode == "sugerir"
                     else "Alineación ajustada antes del partido" if decided else "Alineación: sin cambios")
        else:
            title = f"Alineación semana {week}: " + (f"{len(moves)} cambio(s) {plan.naive - before.naive:+.2f}" if decided else "sin cambios")
        if role_urgent:
            title = f"⚠ Alerta de rol: saca a {role_out} ({role_gain:+.2f})"
        if stuck:
            title = "⚠ Titular fuera y sin reemplazo disponible"
        if rescue:
            title = "⚠ Puesto vacío: agrega un agente libre"
        notify = (not gameday) or decided or bool(stuck) or failed or role_urgent or bool(rescue)
        return RunResult("gameday" if gameday else "lineup", title, text, changed=decided, urgent=urgent,
                         notify=notify, writes=writes,
                         data={"week": week, "roster": roster, "plan": plan, "before": before, "moves": moves,
                               "role_alerts": role_alerts, "rescue": rescue, "win_swap": wswap})

    # ------------------------------------------------------- lineup helpers
    def note_text(self, pid: str) -> str:
        now = time.time()
        cached = self.state.cached_note(pid, now)
        if cached is not None:
            return cached
        page = self.web.get("/playernote", {"pid": pid})
        text = role_mod.note_text(page.html)
        self.state.put_note(pid, text, now)
        return text

    def role_alerts(self, roster: Roster) -> tuple[list[role_mod.RoleAlert], list[str]]:
        """Role-loss news for your starters. Undated news about a player whose last game was normal
        is left out of the alerts and listed in `self.role_quiet` (the Bucky Irving false alarm)."""
        self.role_quiet = []
        try:
            alerts, good, failures = role_mod.check_roster(
                roster.players, self.note_text, self.now_fn(), self.tz,
                penalty=self.cfg.role_penalty, penalty_undated=self.cfg.role_penalty_undated,
                max_age_hours=self.cfg.role_news_hours, with_swap=False,
                usage=self.usage(roster.players, roster.week), penalty_confirmed=self.cfg.role_penalty_confirmed,
                quiet=self.role_quiet,
            )
        except YahooSessionExpired:
            raise
        except Exception as exc:  # noqa: BLE001
            self.warnings.append(f"alerta de rol no se pudo revisar: {exc}")
            return [], []
        if failures:
            self.warnings.append("sin noticias (alerta de rol) de: " + ", ".join(failures[:5]))
        by_pid = roster.by_pid()
        for a in alerts:
            if a.factor >= 1.0:
                continue
            try:  # did Yahoo already lower this week's projection for the same news?
                future = [v for w, v in sorted(projected_weekly(self.web.playernote(a.player_pid), roster.week).items())
                          if w > roster.week and v > 0][:3]
            except YahooSessionExpired:
                raise
            except Exception:  # noqa: BLE001
                future = []
            now_proj = by_pid[a.player_pid].proj
            if future and now_proj <= 0.7 * (sum(future) / len(future)):
                avg = sum(future) / len(future)
                a.factor = 1.0
                a.usage_note = ((a.usage_note + "; ") if a.usage_note else "") + (
                    f"Yahoo ya bajó su proyección ({now_proj:.2f} esta semana contra {avg:.2f} en las próximas): "
                    "no se descuenta otra vez")
        return alerts, good

    def usage(self, players: Sequence[Player], week: int) -> dict[str, tuple[float, Optional[float]]]:
        """Touches (carries + targets) in the last played game against the games before it."""
        if not self.sleeper or week <= 2 or not hasattr(self.sleeper, "weekly_stats"):
            return {}
        stats = {}
        for w in range(max(1, week - 4), week):
            try:
                stats[w] = self.sleeper.weekly_stats(self.season(), w)
            except Exception as exc:  # noqa: BLE001
                self.warnings.append(f"sin estadísticas de uso de la semana {w} (Sleeper): {str(exc)[:60]}")
                return {}
        out = {}
        for p in players:
            if p.position not in ("RB", "WR", "TE") or not p.sleeper_id:
                continue
            games = [float(s.get("rush_att", 0) or 0) + float(s.get("rec_tgt", 0) or 0)
                     for w in sorted(stats) for s in [stats[w].get(str(p.sleeper_id))]
                     if s and (s.get("off_snp") or s.get("gp") or s.get("rush_att") or s.get("rec_tgt"))]
            if len(games) >= 2:
                out[p.pid] = (games[-1], sum(games[:-1]) / len(games[:-1]))
        return out

    def _role_replan(self, roster: Roster, plan: Any, alerts: Sequence[role_mod.RoleAlert],
                     opt: OptimizerSettings) -> tuple[str, float, str]:
        """Best lineup if the alerted starters are counted with their penalty, compared
        with the normal plan (both valued with the penalty). Projections are restored."""
        by_pid = roster.by_pid()
        saved = {}
        for a in alerts:
            p = by_pid[a.player_pid]
            saved[p.pid] = p.proj
            p.proj = round(p.proj * a.factor, 2)
        try:
            alt = optimize_lineup(
                roster.players, roster.slots, opt,
                pins_start=self.resolve(self.cfg.pins_start, roster.players),
                pins_bench=self.resolve(self.cfg.pins_bench, roster.players),
            )
            obj_alt, _ = plan_objective(alt, opt)
            obj_plan, _ = plan_objective(plan, opt)
        finally:
            for pid, proj in saved.items():
                by_pid[pid].proj = proj
        now_t, alt_t = plan.target_slots(), alt.target_slots()
        changes = [(by_pid[pid].name, now_t.get(pid, "BN"), slot) for pid, slot in alt_t.items()
                   if now_t.get(pid, "BN") != slot and pid in by_pid]
        gain = obj_alt - obj_plan
        if not changes or gain <= 0.01:
            return "Aun contándolo con el castigo, sigue en tu mejor alineación: déjalo.", 0.0, ""
        benched = [n for n, a, b in changes if b == "BN"]
        moves = ", ".join(f"{n} {a}→{b}" for n, a, b in sorted(changes, key=lambda c: c[2] != "BN"))
        line = (f"Contando la alerta, la mejor alineación cambia: {moves}. "
                f"{obj_alt:.2f} - {obj_plan:.2f} = {gain:+.2f} (con el castigo de rol).")
        return line, gain, ", ".join(benched) or changes[0][0]

    def _sd_of(self, p: Player) -> Optional[float]:
        sd = self.cfg.player_sd
        val = sd.get(p.pid, sd.get(norm_name(p.name)))
        return float(val) if val is not None else None

    def win_prob_advice(self, roster: Roster, plan: Any, fc: Forecast) -> Any:
        """A swap that raises the chance to win against the same rival numbers as every other cell."""
        bench = [p for p in roster.players if p.slot != "IR" and p.pid not in {x.pid for x in plan.starters()}]
        return win_prob_swap(plan.assignments, bench, fc.my_ev, fc.opp_ev, fc.opp_sd, sd_of=self._sd_of,
                             max_sacrifice=self.cfg.max_sacrifice, sd_scale=fc.sd_scale)

    def fa_rescue(self, week: int, roster: Roster, holes: Sequence[str]) -> list[str]:
        """A starter is out and nobody on the bench can replace him: best free agent
        (no waiver wait) whose game has not started, and who to drop."""
        now = self.now_fn()
        games = self.games(week)
        out, used = [], set()
        bench = [p for p in roster.players if p.slot == "BN" and not p.locked
                 and not role_mod_protected(p, self.cfg.never_drop)]
        open_spot = roster.open_bench_spots() > 0
        drop_value: dict[str, float] = {}
        for slot in dict.fromkeys(holes):
            positions = [pos for pos in ("QB", "RB", "WR", "TE", "K", "DEF") if slot in eligible_slots([pos], roster.slots)]
            best = None
            for pos in positions:
                try:
                    rows = self.web.players(pos, status="A")
                except YahooSessionExpired:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self.warnings.append(f"no pude leer libres {pos}: {exc}")
                    continue
                for r in rows[:6]:
                    if r.positions and pos not in r.positions:
                        continue
                    if r.pid in used or not r.availability.upper().startswith("FA") or is_out(r.status) or r.status == "D":
                        continue
                    g = games.get(norm_team(r.team))
                    if g is None or g.kickoff <= now:
                        continue  # bye, unknown, or already started
                    try:
                        note = self.web.playernote(r.pid)
                    except YahooSessionExpired:
                        raise
                    except Exception:  # noqa: BLE001
                        continue
                    proj = projected_weekly(note, week).get(week, 0.0)
                    if best is None or proj > best[1]:
                        best = (r, proj, pos)
            if best is None:
                out.append(f"{slot}: no encontré un agente libre que juegue más tarde. Revisa Yahoo > Players.")
                continue
            r, proj, pos = best
            used.add(r.pid)
            if open_spot:
                drop_txt = "tienes espacio libre en la banca, no sueltas a nadie"
                open_spot = False
            else:
                for b in bench:
                    if b.pid not in drop_value:
                        try:
                            weekly = projected_weekly(self.web.playernote(b.pid), week)
                        except YahooSessionExpired:
                            raise
                        except Exception:  # noqa: BLE001
                            weekly = {}
                        drop_value[b.pid] = sum(weekly.values()) if weekly else b.proj
                choices = [b for b in bench if b.pid not in used]
                victim = min(choices, key=lambda b: drop_value.get(b.pid, 0.0), default=None)
                if victim is None:
                    drop_txt = "no hay a quién soltar sin perder un titular: decide tú"
                else:
                    used.add(victim.pid)
                    drop_txt = (f"suelta a {victim.name} (le quedan {drop_value.get(victim.pid, 0.0):.1f} pts "
                                "proyectados en toda la temporada, el menor de tu banca)")
            out.append(f"{slot}: agrega a {r.name} ({pos}, {r.team}, agente libre, sin espera) que proyecta "
                       f"{proj:.2f}: {proj:.2f} - 0.00 = +{proj:.2f}; {drop_txt}. "
                       "Verifica en Yahoo > Players que siga libre.")
        return out

    def gameday(self, window_minutes: int = 120, force: bool = False) -> RunResult:
        """Cheap check first (ESPN only): is any game starting soon? Then the full lineup pass."""
        self.warnings = []
        now = self.now_fn()
        if not force and self.cfg.use_espn:
            week = self.cfg.week
            if not week and self.sleeper:
                try:
                    week = int(self.sleeper.state()["week"])
                except Exception:  # noqa: BLE001 - fall through to the full check
                    week = None
            if week:
                upcoming = [g for g in {id(g): g for g in self.games(week).values()}.values()
                            if now <= g.kickoff <= now + timedelta(minutes=window_minutes)]
                if self.games(week) and not upcoming:
                    return RunResult("gameday", "Sin partidos próximos", "No empieza ningún partido en las "
                                     f"próximas {window_minutes // 60} horas.", notify=False)
        return self.lineup(gameday=True)

    def _candidates(self, week: int, roster: Roster, slots: Sequence[str]) -> list[Player]:
        listed: dict[str, parse.ListedPlayer] = {}
        positions = [p for p in ("QB", "RB", "WR", "TE", "K", "DEF") if eligible_slots([p], slots)]
        for pos in positions:
            try:
                rows = self.web.players(pos, status="A")
            except YahooSessionExpired:
                raise
            except Exception as exc:  # noqa: BLE001
                self.warnings.append(f"no pude leer agentes libres {pos}: {exc}")
                continue
            limit = self.cfg.candidates_kdef if pos in ("K", "DEF") else self.cfg.candidates_per_position
            for r in rows[:limit]:
                listed.setdefault(r.pid, r)
        mine = {p.pid for p in roster.players}
        if self.sleeper and self.cfg.use_trending:
            try:
                db = self.sleeper.players()
                for t in self.sleeper.trending_adds():
                    sp = db.get(str(t.get("player_id")), {})
                    yid = str(sp.get("yahoo_id") or "")
                    if yid and yid not in mine and yid not in listed and sp.get("position") in positions:
                        listed[yid] = parse.ListedPlayer(pid=yid, name=sp.get("full_name", ""), team=sp.get("team") or "",
                                                         positions=[sp["position"]], availability="?")
            except Exception as exc:  # noqa: BLE001
                self.warnings.append(f"sin tendencias de Sleeper: {exc}")
        out = []
        for pid, row in listed.items():
            if pid in mine:
                continue
            try:
                note = self.web.playernote(pid)
            except YahooSessionExpired:
                raise
            except Exception:  # noqa: BLE001
                continue
            owner = note.owner.lower()
            if note.owner_team_id or not (owner.startswith("free") or owner.startswith("waiver") or owner == "fa"
                                          or row.availability in ("FA",) or row.availability.startswith("W")):
                continue  # already on someone's roster
            if not (row.team or note.positions):
                continue  # no NFL team: retired / unsigned
            on_waivers = owner.startswith("waiver") or row.availability.startswith("W")
            positions_ = row.positions or note.positions
            pos = positions_[0] if positions_ else ""
            weekly = projected_weekly(note, week)
            pos0 = (row.positions or note.positions or [""])[0]
            own = self.own_projections(week).get(ownproj.player_key(pos0, row.name or note.name, row.team))
            if own is not None and week in weekly and pos0 in self.cfg.own_positions:
                weekly[week] = own
            date = re.search(r"\(([^)]*)\)", note.owner or row.availability)
            out.append(Player(
                pid=pid, name=row.name or note.name, position=pos, team=row.team,
                eligible=eligible_slots(positions_, slots), proj=weekly.get(week, 0.0),
                status=row.status or note.status, weekly=weekly,
                owner=(f"W ({date.group(1).strip()})" if date else "W") if on_waivers else "FA",
                percent_owned=note.percent_owned,
            ))
            out[-1].notes.append(row.add_url)
        byes = self._bye_teams(week)
        for c in out:   # Yahoo's note may still show a projection for a team that does not play
            if byes is not None and c.team in byes:
                c.on_bye = True
                c.weekly[week] = 0.0
        # free agents get the same injury discount as your own players (Out = 0 this week, etc.)
        probs = self.status_probs()
        apply_status_model(out, self.cfg.p_play_overrides, probs)
        for c in out:
            apply_injury_outlook(c, week, status_is_for_this_game=True)
            c.proj = c.weekly.get(week, 0.0)
            c.p_play = None  # the discount is already inside weekly/proj: never count it twice
        return out

    _CANDIDATES_INJURY = True  # notebook cell 3b checks this to avoid a second discount

    def _weekly_for_roster(self, players: Sequence[Player], week: int) -> int:
        """Future-week projections for the roster. Returns the first week still to be played
        (the current week once most of its games are over counts as played)."""
        open_now = 0
        for p in players:
            try:
                note = self.web.playernote(p.pid)
                p.weekly = projected_weekly(note, week)
                open_now += week in note.projected_weeks
            except YahooSessionExpired:
                raise
            except Exception:  # noqa: BLE001
                p.weekly = {}
        start = week if open_now * 2 >= max(1, len(players)) else week + 1
        own = self.own_projections(start)
        for p in players:
            p.weekly = {w: v for w, v in p.weekly.items() if w >= start}
            if not p.weekly:  # fall back to this week's projection, flat
                p.weekly = {w: p.proj for w in horizon(start, self.waiver_settings())}
            v = own.get(ownproj.player_key(p.position, p.name, p.team))
            if v is not None and start in p.weekly and p.weekly[start] > 0 and p.position in self.cfg.own_positions:
                p.weekly[start] = v
            apply_injury_outlook(p, start, status_is_for_this_game=(start == week))
        return start

    def waivers(self, week: Optional[int] = None) -> RunResult:
        self.warnings = []
        week = week or self.week()
        roster = self.load_roster(week)
        self.enrich(roster.players, week)
        slots = roster.slots
        roster_limit = len(slots) + roster.bench_size
        balance = self.cfg.faab_balance
        rival_max = None
        try:
            teams = self.web.teams()
            mine = next((t for t in teams if t.team_id == self.cfg.team_id), None)
            if balance is None and mine is not None:
                balance = mine.faab
            others = [t.faab for t in teams if t.team_id != self.cfg.team_id and t.faab is not None]
            rival_max = max(others) if others else None
        except YahooSessionExpired:
            raise
        except Exception as exc:  # noqa: BLE001
            self.warnings.append(f"no pude leer los saldos FAAB: {exc}")
        if balance is None:
            balance = roster.faab_balance
        active = [p for p in roster.players if p.slot != "IR"]
        ir_moves = [p for p in active if p.ir_eligible and p.slot == "BN"][: roster.open_ir_spots()]
        waiver_roster = [p for p in active if p not in ir_moves]
        asked = week
        week = self._weekly_for_roster(waiver_roster, week)  # skip a week that is already played
        failed_before = len(self.web.failed_notes)
        candidates = self._candidates(week, roster, slots)
        failed = self.web.failed_notes[failed_before:]
        if failed:
            self.warnings.append(f"WAIVERS INCOMPLETO: fallaron {len(failed)} notas de Yahoo. No confíes en un "
                                 "\"no pujes\"; espera 1 hora y vuelve a correrlo.")
        wset = self.waiver_settings()
        repl = replacement_players(candidates, slots, horizon(week, wset), wset)
        history: list[int] = []
        try:
            history = [t.amount for t in self.web.transactions()]
        except YahooSessionExpired:
            raise
        except Exception:  # noqa: BLE001
            pass
        claims = plan_claims(waiver_roster, candidates, slots, week, roster_limit, balance, wset,
                             rival_max_balance=rival_max, replacements=repl,
                             league_bids=history if self.cfg.bid_history_cap else ())
        after = [p for p in waiver_roster if p.pid not in {c.drop.pid for c in claims if c.drop}] + [c.add for c in claims]
        useful_now = None    # this week's lineup and its backups, as in cell 5d (the next week's when this one is over)
        if week == asked:
            plan = optimize_lineup(after, slots, self.opt_settings())
            useful_now = {p.pid for p in plan.starters()} | set(plan.hedges.values())
        dead, upgrades = bench_upgrades(after, candidates, slots, week, wset, repl,
                                        exclude={c.add.pid for c in claims}, useful_now=useful_now)
        writes = []
        if claims and (self.cfg.rehearsal or (self.cfg.writes_enabled and self.cfg.auto_claims)):
            browser = self.browser()
            if browser is None:
                self.warnings.append("para pujar automáticamente instala Playwright (celda 1 del notebook)")
            else:
                dry = not (self.cfg.writes_enabled and self.cfg.auto_claims)
                if ir_moves and any(c.drop is None for c in claims):
                    # free the roster spot the claim counts on
                    if dry:
                        writes.append(WriteResult(True, "lineup", "simulacro: movería a IR a " +
                                                  ", ".join(p.name for p in ir_moves), dry_run=True))
                    else:
                        written = self.write_lineup({p.pid: "IR" for p in ir_moves}, week)
                        if written is not None:
                            writes.append(written)
                done = self.state.claimed(week)
                for c in claims:
                    if c.add.pid in done:
                        self.warnings.append(f"ya se había reclamado a {c.add.name} esta semana")
                        continue
                    add_url = next((n for n in c.add.notes if n.startswith("http")), "")
                    res = browser.claim(c.add.pid, c.drop.pid if c.drop else None,
                                        c.bid if c.on_waivers else None, add_url=add_url, dry_run=dry)
                    writes.append(res)
                    if res.ok and not res.dry_run:
                        self.state.add_claim(week, c.add.pid)
        if claims:
            self._log_suggestions("waivers", week, [(c.add, c.drop, c.bid) for c in claims])
        text = rpt.claims_report(week, self.cfg.mode, claims, balance, rival_max, history, writes,
                                 ir_moves, self.warnings, f"{self.web.url('/players')}?status=A")
        text += rpt.bench_report(dead, upgrades)
        bench = ", ".join(f"{u.add.name} ($1)" if u.on_waivers else f"{u.add.name} (FA)" for u in upgrades)
        title = f"Waivers semana {week}: " + (
            ", ".join(f"{c.add.name} ${c.bid}" if c.on_waivers else f"{c.add.name} (FA)" for c in claims)
            if claims else (f"ninguna puja por titulares; mejora de banca: {bench}" if upgrades else "no pujes"))
        return RunResult("waivers", title, text, changed=bool(claims), urgent=any(not w.ok for w in writes),
                         writes=writes, data={"claims": claims, "candidates": candidates, "roster": roster,
                                              "dead_spots": dead, "bench_upgrades": upgrades})

    def matchup(self, week: Optional[int] = None) -> RunResult:
        self.warnings = []
        week = week or self.week()
        fc = self.forecast(week)
        if fc is None:
            return RunResult("matchup", "Matchup no encontrado", "No encontré tu partido de esta semana en Yahoo.", notify=False)
        movable, free_slots = movable_part(fc.opp_roster.players, fc.roster.slots)
        audit = audit_lineup(movable, free_slots)
        text = rpt.matchup_report(fc, audit)
        if self.warnings:
            text += "\nAvisos:\n" + "\n".join(f"  ⚠ {w}" for w in self.warnings)
        return RunResult("matchup", f"Semana {week}: {_pct(fc.win_prob)} de ganar", text,
                         data={"audit": audit, "win_probability": fc.win_prob, "forecast": fc})

    def preview(self, with_waivers: bool = True, week: Optional[int] = None) -> RunResult:
        """Scouting report on the next opponent: standings, past scores, the week's forecast (the same one
        cells 4, 5 and 5d print), slot by slot, and byes. Adds, drops and bids: cell 5d."""
        self.warnings = []
        week = week or self._target_week()
        fc = self.forecast(week)
        if fc is None:
            return RunResult("preview", "Rival no encontrado", f"No encontré tu partido de la semana {week}.", notify=False)
        me_id, opp_id = self.cfg.team_id, fc.opp_team_id
        table = self.standings(week - 1)
        place = {r["team_id"]: r for r in table}
        history = []
        for w, games in sorted(self.results(week - 1).items()):
            row = {"week": w, "mine": None, "mine_result": "", "opp": None, "opp_result": ""}
            for a, sa, b, sb in games:
                for side, mine_score, other_score in ((a, sa, sb), (b, sb, sa)):
                    for key, tid in (("mine", me_id), ("opp", opp_id)):
                        if side == tid:
                            row[key] = mine_score
                            row[f"{key}_result"] = "G" if mine_score > other_score else "P" if mine_score < other_score else "E"
            history.append(row)
        mine_scores = [h["mine"] for h in history if h["mine"] is not None]
        opp_scores = [h["opp"] for h in history if h["opp"] is not None]
        slots_cmp = []
        for a, o in zip(fc.plan.assignments, fc.opp_plan.assignments):
            m, t = a.player, o.player
            slots_cmp.append({"slot": a.slot, "mine": m, "opp": t,
                              "diff": (_simple(m) - _simple(t))})
        strategy = []
        gap = fc.my_ev - fc.opp_ev
        if fc.win_prob < 0.45:
            strategy.append(f"Llegas {abs(gap):.1f} pts abajo (esperado). Entre dos jugadores parecidos elige el de más "
                            "techo: necesitas una semana por encima de tu promedio.")
        elif fc.win_prob > 0.55:
            strategy.append(f"Llegas {gap:.1f} pts arriba (esperado). Entre dos jugadores parecidos elige el más seguro "
                            "(más balones garantizados): no te hace falta arriesgar.")
        else:
            strategy.append("Partido parejo: cada punto de banca cuenta.")
        weak = sorted((r for r in slots_cmp if r["diff"] < -1.0), key=lambda r: r["diff"])
        if weak:
            strategy.append("Donde él proyecta más: " + ", ".join(f"{r['slot']} ({r['diff']:+.1f})" for r in weak[:3]) + ".")
        risky = [x for x in fc.plan.starters() if 0 < x.prob < 1]
        if risky:
            backups = fc.plan.hedges
            by_pid = {x.pid: x for x in fc.roster.players}
            strategy.append("Dudosos en tu alineación: " + ", ".join(
                f"{x.name} ({x.status}, {_pct(x.prob)}"
                + (f"; si sale inactivo entra {by_pid[backups[x.pid]].name}" if x.pid in backups and backups[x.pid] in by_pid
                   else "; sin suplente que juegue después") + ")" for x in risky) + ".")
        strategy.append("Altas, bajas y pujas para esta semana: celda 5d (con este mismo cálculo).")
        pv = {
            "week": week, "my_name": fc.my_name, "opp_name": fc.opp_name, "history": history,
            "my_avg": sum(mine_scores) / len(mine_scores) if mine_scores else None,
            "opp_avg": sum(opp_scores) / len(opp_scores) if opp_scores else None,
            "standings": table, "my_place": place.get(me_id), "opp_place": place.get(opp_id),
            "forecast": fc, "win_probability": fc.win_prob, "slots": slots_cmp,
            "my_byes": [x.name for x in fc.roster.players if x.on_bye and x.slot != "IR"],
            "opp_byes": [x.name for x in fc.opp_roster.players if x.on_bye and x.slot != "IR"],
            "strategy": strategy,
        }
        text = rpt.preview_report(pv)
        if self.warnings:
            text += "\nAvisos:\n" + "\n".join(f"  ⚠ {w}" for w in self.warnings)
        return RunResult("preview", f"Semana {week} vs {fc.opp_name}: {_pct(fc.win_prob)} de ganar", text, data=pv)

    # ------------------------------------------------------------ standings
    def results(self, through: int) -> dict[int, list[tuple[str, float, str, float]]]:
        """Final score of every game of weeks 1..through: {week: [(team_a, score_a, team_b, score_b)]}.
        Saved in state.json; the last of those weeks is read again (Yahoo corrects stats)."""
        saved = self.state.data.setdefault("resultados", {})
        out: dict[int, list[tuple[str, float, str, float]]] = {}
        changed = False
        for w in range(1, max(0, through) + 1):
            if str(w) in saved and w < through:
                out[w] = [tuple(x) for x in saved[str(w)]]
                continue
            try:
                games = parse.parse_matchups(self.web.league_home(w).html)
            except YahooSessionExpired:
                raise
            except Exception as exc:  # noqa: BLE001
                self.warnings.append(f"no pude leer los resultados de la semana {w}: {exc}")
                continue
            rows = [(a.team_id, float(a.score), b.team_id, float(b.score)) for a, b in games
                    if a.score is not None and b.score is not None and (a.score or b.score)]   # 0-0 = not played
            if rows:
                out[w] = rows
                saved[str(w)] = [list(r) for r in rows]
                changed = True
        if changed:
            self.state.save()
        return out

    def standings(self, through: Optional[int] = None) -> list[dict[str, Any]]:
        """Wins, losses and points of every team from the real scores (Yahoo breaks ties by points for)."""
        through = self._target_week() - 1 if through is None else through
        try:
            names = {t.team_id: t.name for t in self.web.teams()}
        except YahooSessionExpired:
            raise
        except Exception:  # noqa: BLE001
            names = {}
        table: dict[str, dict[str, float]] = {}
        for games in self.results(through).values():
            for a, sa, b, sb in games:
                for x, sx, sy in ((a, sa, sb), (b, sb, sa)):
                    r = table.setdefault(x, {"w": 0, "l": 0, "t": 0, "pf": 0.0, "pa": 0.0})
                    r["pf"] += sx
                    r["pa"] += sy
                    r["w" if sx > sy else "l" if sx < sy else "t"] += 1
        rows = sorted(table.items(), key=lambda kv: (-(kv[1]["w"] + 0.5 * kv[1]["t"]), -kv[1]["pf"]))
        return [{"rank": i + 1, "team_id": tid, "name": names.get(tid, tid), **r} for i, (tid, r) in enumerate(rows)]

    # ------------------------------------------------- learning from past weeks
    def learned_probs(self) -> dict[str, float]:
        """Discounts for injury tags measured in this league by `learn_from_past` (cell 7f)."""
        out = {}
        for k, v in (self.state.data.get("status_probs_learned") or {}).items():
            try:
                out[str(k)] = min(1.0, max(0.3, float(v)))
            except (TypeError, ValueError):
                continue
        return out

    def status_probs(self) -> dict[str, float]:
        """Chance of playing for each injury tag: the defaults, then what your league taught, then your config."""
        probs = dict(DEFAULT_PROBS)
        probs.update(self.learned_probs())
        probs.update(self.cfg.status_probs)
        return probs

    def learn_from_past(self) -> RunResult:
        """What the finished weeks teach. Saved in state.json and used from then on by every cell:

        * the Questionable discount: what the players tagged Q before kickoff (yours and your rivals',
          estado_log.csv) really scored, against healthy players;
        * the score spread: how far this league's teams land from their projection, so the win
          probability is neither over- nor under-confident;
        * the check: the win probability the model would have given before every past game of the
          league, against who won (Brier score)."""
        self.warnings = []
        last = self._target_week() - 1
        data: dict[str, Any] = {"hasta": last}
        if last < 1:
            return RunResult("learn", "Sin semanas jugadas", "Todavía no hay semanas terminadas.", notify=False)
        log_rows = calibration.read_log(self.cfg.state_path / "estado_log.csv")
        if log_rows:
            snaps = {k: r for k, r in calibration.last_snapshots(log_rows).items() if k[0] <= last}
            points, _ = self.real_points(sorted({w for w, _ in snaps}))
            actual = {}
            for (w, pid), r in snaps.items():
                v = points(w, r.get("name", ""), r.get("pos", ""))
                if v is not None:
                    actual[(w, pid)] = v
            q = calibration.questionable_factor(log_rows, actual, prior=DEFAULT_PROBS["Q"])
            data["q"] = q
            if q["raw"] is not None:
                self.state.data["status_probs_learned"] = {"Q": round(q["factor"], 3)}
        rows = self.history_rows(list(range(1, last + 1)))
        tw = learn.team_weeks(rows, lambda r: r.team_id or r.side)
        scale, n_tw, raw = learn.spread_scale(tw)
        results = self.results(last)
        data.update(team_weeks=n_tw, raw=raw, scale=scale, used=n_tw >= 24,
                    before=learn.win_calibration(results, tw, 1.0), after=learn.win_calibration(results, tw, scale),
                    from_7d=bool(hist_mod.read_7d_csv(self.cfg.state_path / "historial_proyecciones.csv")))
        if data["used"]:
            self.state.data["sd_scale"] = round(scale, 3)
        self.state.data["aprendido"] = {"fecha": self.now_fn().isoformat(timespec="minutes"), "hasta": last,
                                        "q": self.learned_probs().get("Q"), "sd_scale": self.sd_scale(),
                                        "partidos": data["after"].get("n", 0)}
        self.state.save()
        self._forecasts.clear()           # the next forecast uses what was just learned
        text = rpt.learning_report(data)
        if self.warnings:
            text += "\nAvisos:\n" + "\n".join(f"  ⚠ {w}" for w in self.warnings)
        cal = data["after"]
        title = (f"Aprendido: el favorito ganó {cal['favorito']} de {cal['n']}" if cal.get("n")
                 else "Aprendido: sin partidos para examinar")
        return RunResult("learn", title, text, notify=False, data=data)

    # ------------------------------------------- one forecast shared by every cell
    FORECAST_TTL = 600   # seconds: cells run within ten minutes show exactly the same numbers

    def sd_scale(self) -> float:
        """Correction of the score spread learned from this league's past weeks (cell 7f); 1.0 until then."""
        try:
            return min(1.6, max(0.7, float(self.state.data.get("sd_scale", 1.0))))
        except (TypeError, ValueError):
            return 1.0

    def opp_settings(self) -> OptimizerSettings:
        """The rival is a person: his inactive swaps count like yours in 'sugerir' mode."""
        return OptimizerSettings(hedge_reliability=self.cfg.hedge_reliability_sugerir,
                                 uncertain_penalty=self.cfg.uncertain_penalty,
                                 assume_autoswap=self.cfg.assume_autoswap)

    def _plan_for(self, roster: Roster, opt: OptimizerSettings, pins: bool = True) -> Any:
        return optimize_lineup(
            roster.players, roster.slots, opt,
            pins_start=self.resolve(self.cfg.pins_start, roster.players) if pins else (),
            pins_bench=self.resolve(self.cfg.pins_bench, roster.players) if pins else (),
        )

    def forecast(self, week: Optional[int] = None, roster: Optional[Roster] = None, plan: Any = None,
                 refresh: bool = False) -> Optional[Forecast]:
        """This week's game computed ONCE and the same way for both teams; cells 4, 5, 5b and 5d print it.

        Expected points = Yahoo's projection × the chance of playing, plus the backup who would come in if
        a starter is ruled out (counted at the reliability of whoever makes the swap). Your side: the
        recommended lineup. The rival: his best possible lineup with the same method (and, for reference,
        the one he has set now). One spread (team_sd), one win probability."""
        week = week or self.week()
        hit = self._forecasts.get(week)
        if hit and not refresh and plan is None and time.time() - hit.computed_at < self.FORECAST_TTL:
            return hit
        pair = self._opponent(week)
        if pair is None:
            return None
        me, opp = pair
        if roster is None:
            roster = self.load_roster(week)
            self.enrich(roster.players, week)
            self.attach_actuals(roster)
        opt = self.opt_settings()
        if plan is None:
            plan = self._plan_for(roster, opt)
        opp_roster = self.load_roster(week, team_id=opp.team_id)
        self.enrich(opp_roster.players, week)
        self.attach_actuals(opp_roster)
        if self.cfg.log_status:
            try:  # rival players' pre-game status too: more cases to learn the Questionable rate
                calibration.log_statuses(self.cfg.state_path / "estado_log.csv", week, opp_roster.players, self.now_fn())
            except OSError:
                pass
        oset = self.opp_settings()
        opp_best = self._plan_for(opp_roster, oset, pins=False)
        opp_now = current_plan(opp_roster.players, opp_roster.slots, oset)
        my_now = current_plan(roster.players, roster.slots, opt)
        live = any(started(p) for p in roster.players + opp_roster.players)
        scale = self.sd_scale()

        def total(lp: Any) -> float:
            return team_outlook(lp.starters()).mean if live else lp.ev

        mine, theirs = team_outlook(plan.starters()), team_outlook(opp_best.starters())
        my_ev, opp_ev = total(plan), total(opp_best)
        my_sd = team_sd(plan.starters(), scale, self._sd_of)
        opp_sd = team_sd(opp_best.starters(), scale, self._sd_of)
        fc = Forecast(
            week=week, my_name=me.name or "Tú", opp_name=opp.name or "Rival", opp_team_id=opp.team_id,
            my_simple=plan.naive, my_ev=my_ev, my_sd=my_sd, my_now_ev=total(my_now),
            opp_simple=opp_best.naive, opp_ev=opp_ev, opp_sd=opp_sd, opp_now_ev=total(opp_now),
            win_prob=win_probability(my_ev, my_sd, opp_ev, opp_sd),
            win_prob_now=win_probability(my_ev, my_sd, total(opp_now), team_sd(opp_now.starters(), scale, self._sd_of)),
            live=live, source="propia" if self._own.get(week) else "Yahoo", sd_scale=scale,
            q_factor=self.status_probs().get("Q", DEFAULT_PROBS["Q"]), q_learned="Q" in self.learned_probs(),
            my_scored=mine.scored, opp_scored=theirs.scored, my_pending=mine.pending, opp_pending=theirs.pending,
            plan=plan, opp_plan=opp_best, roster=roster, opp_roster=opp_roster, computed_at=time.time(),
        )
        self._forecasts[week] = fc
        return fc

    # ------------------------------------------------- win this week / byes
    def _target_week(self) -> int:
        """The week to prepare: the current one, or the next once most of its games are over."""
        current = self.week()
        games = list({id(g): g for g in self.games(current).values()}.values())
        if games:
            return current + 1 if sum(g.state == "post" for g in games) * 2 >= len(games) else current
        return current

    def _opponent(self, week: int) -> Optional[tuple[parse.MatchupSide, parse.MatchupSide]]:
        games = parse.parse_matchups(self.web.league_home(week).html)
        return next(((a, b) if a.team_id == self.cfg.team_id else (b, a)
                     for a, b in games if self.cfg.team_id in (a.team_id, b.team_id)), None)

    def _bye_teams(self, week: int) -> Optional[set[str]]:
        games = self.games(week)
        return (ALL_TEAMS - set(games)) if len(games) >= 10 else None

    def _set_kickoffs(self, players: Sequence[Player], week: int) -> None:
        """Kickoff times for free agents, so a backup's value counts the same way as in your lineup."""
        games = self.games(week)
        for p in players:
            g = games.get(p.team)
            if g is not None and p.kickoff is None:
                p.kickoff = g.kickoff

    def win_week(self, week: Optional[int] = None, max_adds: int = 2, shortlist: int = 8, finalists: int = 15) -> RunResult:
        """Adds and drops that raise the chance of winning this week's game the most, paying for what they
        cost the rest of the season (1 point of lineup later ≈ what 1 point is worth this week).

        Starts from the same forecast as cells 4, 5 and 5b. Dead roster spots (players who would not enter
        your lineup in the coming weeks: out on IR, a second kicker...) are dropped before anyone useful,
        and an open IR slot is used before dropping anyone. The finalists are valued with the same method
        as the forecast (backups counted)."""
        self.warnings = []
        week = week or self._target_week()
        fc = self.forecast(week)
        if fc is None:
            return RunResult("win_week", "Rival no encontrado", f"No encontré tu partido de la semana {week}.", notify=False)
        roster = fc.roster
        slots = roster.slots
        opt = self.opt_settings()
        active = [p for p in roster.players if p.slot != "IR"]
        roster_limit = len(slots) + roster.bench_size
        ir_moves = [p for p in active if p.ir_eligible and p.slot == "BN"][: roster.open_ir_spots()]
        active = [p for p in active if p not in ir_moves]
        open_spots = max(0, roster_limit - len(active))
        margin_sd = max(10.0, math.hypot(fc.my_sd, fc.opp_sd))
        rate = 1.0 / (math.sqrt(2 * math.pi) * margin_sd)   # wins per lineup point in an even game

        def fast(pool: Sequence[Player]) -> float:      # screening only: expected points, no backups
            chosen = assign(pool, slots, lambda p, s: p.expected + 1e-9)
            return sum(p.expected for p in chosen if p is not None)

        def full(pool: Sequence[Player]) -> tuple[float, float, Any]:   # the forecast's method
            plan = optimize_lineup(pool, slots, opt,
                                   pins_start=self.resolve(self.cfg.pins_start, pool),
                                   pins_bench=self.resolve(self.cfg.pins_bench, pool))
            return plan.ev, team_sd(plan.starters(), fc.sd_scale, self._sd_of), plan

        wset = self.waiver_settings()
        self._weekly_for_roster(active, week)
        future = [w for w in horizon(week + 1, wset)]
        candidates = self._candidates(week, roster, slots)
        self._set_kickoffs(candidates, week)
        repl = replacement_players(candidates, slots, future, wset)
        base_ros = lineup_value(active, slots, future, wset.discount, repl)[0] if future else 0.0
        costs = drop_costs(active, slots, future, wset, repl) if future else {p.pid: 0.0 for p in active}
        for p in active:
            if role_mod_protected(p, self.cfg.never_drop):
                costs.pop(p.pid, None)
        # this week: the forecast's lineup and the backups of its doubtful starters
        useful_now = {p.pid for p in fc.plan.starters()} | set(fc.plan.hedges.values())
        # how many of this week and the next ones each player would be in your best lineup
        starts: dict[str, int] = {p.pid: int(p.pid in useful_now) for p in active}
        for w in future[:5]:
            for p in assign(active, slots, lambda q, s, w=w: q.weekly.get(w, 0.0) + 1e-9):
                if p is not None and p.weekly.get(w, 0.0) > 0:
                    starts[p.pid] += 1
        long_out = {p.pid for p in active if p.status in ("IR", "PUP", "NFI", "SUSP")
                    or (p.prob == 0 and sum(p.weekly.get(w, 0.0) for w in future[:2]) == 0)}
        dead = dead_spots(active, slots, [week] + future, costs, useful_now)   # the same list as cell 6
        dead_ids = {p.pid for p, _ in dead}

        def tier(p: Player, adds: Sequence[Player]) -> int:
            """Among players who would not start: who goes first."""
            if p.pid in long_out:
                return 0                                   # injured for weeks
            if p.pid in dead_ids:
                return 1                                   # a dead spot: a second kicker, a third quarterback...
            if starts[p.pid] == 0 and any(a.position == p.position for a in adds):
                return 2                                   # the add makes him redundant
            return 3

        def keep(drops: Sequence[Player], adds: Sequence[Player]) -> tuple:
            return (sum(round(costs.get(d.pid, 0.0)) for d in drops), sum(starts[d.pid] for d in drops),
                    sum(tier(d, adds) for d in drops), sum(sum(d.weekly.values()) for d in drops))

        keep_value = {p.pid: keep([p], []) for p in active}
        base_fast = fast(active)
        gains = {c.pid: fast(active + [c]) - base_fast for c in candidates}
        short = sorted((c for c in candidates if gains[c.pid] > 0.3), key=lambda c: -gains[c.pid])[:shortlist]
        ranked = sorted((p for p in active if p.pid in costs), key=lambda p: keep_value[p.pid])
        droppable = ranked[:6] + [p for p in ranked[6:] if p.pid in dead_ids or p.pid in long_out][:4]

        balance, rival_max, history = self.cfg.faab_balance, None, []
        try:
            teams = self.web.teams()
            mine_t = next((t for t in teams if t.team_id == self.cfg.team_id), None)
            balance = balance if balance is not None else (mine_t.faab if mine_t else None)
            others = [t.faab for t in teams if t.team_id != self.cfg.team_id and t.faab is not None]
            rival_max = max(others) if others else None
            history = [t.amount for t in self.web.transactions()]
        except YahooSessionExpired:
            raise
        except Exception as exc:  # noqa: BLE001
            self.warnings.append(f"no pude leer saldos o pujas de la liga: {exc}")
        if balance is None:
            balance = roster.faab_balance

        options = []
        base_sd_fast = fc.my_sd
        for n in range(1, max_adds + 1):
            for adds in combinations(short, n):
                need = max(0, n - open_spots)
                for drops in (ds for k in range(need, n + 1) for ds in combinations(droppable, k)):
                    pool = [p for p in active if p not in drops] + list(adds)
                    ev = fast(pool)
                    ros = (lineup_value(pool, slots, future, wset.discount, repl)[0] - base_ros) if future else 0.0
                    wp = win_probability(ev, base_sd_fast, fc.opp_ev, fc.opp_sd)
                    quick_base = win_probability(base_fast, base_sd_fast, fc.opp_ev, fc.opp_sd)
                    options.append({"adds": list(adds), "drops": list(drops), "ros": ros, "pool": pool,
                                    "quick": wp - quick_base + rate * ros, "keep": keep(drops, adds)})
        options.sort(key=lambda o: (-round(o["quick"], 4), o["keep"]))
        best: list[dict] = []
        for o in options[:finalists]:            # same method as the forecast for the ones that matter
            ev, sd, plan = full(o["pool"])
            o.update(ev=ev, sd=sd, wp=win_probability(ev, sd, fc.opp_ev, fc.opp_sd), lineup=list(plan.assignments))
            o["score"] = o["wp"] - fc.win_prob + rate * o["ros"]
            best.append(o)
        best.sort(key=lambda o: (-round(o["score"], 4), o["keep"]))
        best = [o for o in best if o["score"] > 0.01][:3]
        for o in best:
            o["bids"] = []
            o["dead"] = {d.pid for d in o["drops"] if d.pid in dead_ids or d.pid in long_out}
            for a, d in zip(o["adds"], o["drops"] + [None] * len(o["adds"])):
                pool = [p for p in active if d is None or p.pid != d.pid] + [a]
                gain = fast(pool) - base_fast
                if future:
                    gain += lineup_value(pool, slots, future, wset.discount, repl)[0] - base_ros
                waiver = a.owner.upper().startswith("W")
                o["bids"].append(suggest_bid(max(0.0, gain), horizon(week, wset), balance, wset, rival_max, waiver,
                                             a.position, history if self.cfg.bid_history_cap else ()))
        data = {
            "week": week, "forecast": fc, "opp_name": fc.opp_name, "wp": fc.win_prob, "options": best,
            "slots": slots, "balance": balance, "rate": rate, "ir_moves": ir_moves,
            "my_byes": [p for p in active if p.on_bye], "opp_byes": [p for p in fc.opp_roster.players
                                                                  if p.on_bye and p.slot != "IR"],
            "dead": dead,
        }
        if best:
            o = best[0]
            drops = o["drops"] + [None] * (len(o["adds"]) - len(o["drops"]))
            self._log_suggestions("ganar", week, [(a, d, bid) for a, d, (bid, _) in zip(o["adds"], drops, o["bids"])])
        text = rpt.win_week_report(data)
        if self.warnings:
            text += "\nAvisos:\n" + "\n".join(f"  ⚠ {w}" for w in self.warnings)
        top = best[0] if best else None
        title = (f"Semana {week}: {_pct(fc.win_prob)} → {_pct(top['wp'])} con " + ", ".join(a.name for a in top["adds"])
                 if top else f"Semana {week}: {_pct(fc.win_prob)} de ganar; ningún agente libre la sube")
        return RunResult("win_week", title, text, data=data)

    def bye_radar(self, weeks_ahead: int = 5, week: Optional[int] = None) -> RunResult:
        """The coming weeks' lineups with byes (schedule) and long injuries: which slots go empty or weak,
        and the free agents who cover each week (pick them up before the rest of the league does).

        Starts the week after the one cell 5d covers (or at `week`). Only players who would start in a
        normal week are listed, and future weeks are not discounted for doubtful players (nobody knows yet
        who will be Questionable then)."""
        self.warnings = []
        covered = 0 if week else self._target_week()      # the week cell 5d plans
        first = week or covered + 1
        current = self.week()
        roster = self.load_roster(current)
        self.enrich(roster.players, current)
        slots = roster.slots
        active = [p for p in roster.players if p.slot != "IR"]
        first = self._weekly_for_roster(active, first)
        weeks = list(range(first, min(first + weeks_ahead, self.cfg.last_week + 1)))
        candidates = self._candidates(first, roster, slots)
        typical = {p.pid: (sum(v for v in p.weekly.values() if v > 0) / max(1, sum(1 for v in p.weekly.values() if v > 0)))
                   for p in active}
        normal_lineup = [p for p in assign(active, slots, lambda p, s: typical[p.pid] + 1e-9) if p is not None]
        normal = sum(typical[p.pid] for p in normal_lineup)
        regulars = {p.pid for p in normal_lineup}
        rows = []
        for w in weeks:
            byes = self._bye_teams(w)
            if byes is not None:
                for p in active + candidates:
                    if p.team in byes and w in p.weekly:
                        p.weekly[w] = 0.0
            off = [p for p in active if p.pid in regulars and p.weekly.get(w, 0.0) <= 0]
            chosen = assign(active, slots, lambda p, s, w=w: p.weekly.get(w, 0.0) + 1e-9)
            total = sum(p.weekly.get(w, 0.0) for p in chosen if p is not None)
            empty = [s for s, p in zip(slots, chosen) if p is None or p.weekly.get(w, 0.0) <= 0]
            fixes = []
            if empty or normal - total > 8:
                for c in candidates:
                    g = best_total(active + [c], slots, lambda p, w=w: p.weekly.get(w, 0.0)) - total
                    if g > 1.0:
                        fixes.append((g, c))
                fixes.sort(key=lambda t: -t[0])
            rows.append({"week": w, "total": total, "normal": normal, "off": off, "empty": empty,
                         "fixes": fixes[:3], "byes": byes is not None})
        text = rpt.bye_radar_report(rows, covered=covered)
        if self.warnings:
            text += "\nAvisos:\n" + "\n".join(f"  ⚠ {w}" for w in self.warnings)
        bad = [r for r in rows if r["empty"] or r["total"] - r["normal"] < -8]
        title = ("Descansos: " + "; ".join(
            f"semana {r['week']} " + (f"sin {', '.join(sorted(set(r['empty'])))}" if r["empty"]
                                      else f"{r['total'] - r['normal']:+.0f} pts") for r in bad)
                 if bad else f"Descansos: sin huecos de la semana {weeks[0]} a la {weeks[-1]}" if weeks
                 else "Descansos: sin datos")
        return RunResult("bye_radar", title, text, data={"weeks": rows})

    # ------------------------------------------------- learning from history
    def past_weeks(self, weeks: Optional[Sequence[int]] = None) -> list[hist_mod.PastRow]:
        """Every player of every game of the league in finished weeks, with Yahoo's original
        projection and the real points (the matchup page keeps both). Finished weeks are saved
        in historial_matchups.json; the last one is read again (Yahoo corrects stats)."""
        current = self.week()
        weeks = list(weeks or range(1, current))
        path = self.cfg.state_path / "historial_matchups.json"
        try:
            saved = json.loads(path.read_text())
        except (OSError, ValueError):
            saved = {}
        rows: list[hist_mod.PastRow] = []
        for w in weeks:
            if str(w) in saved and w < current - 1:
                rows += [hist_mod.PastRow(**r) for r in saved[str(w)]]
                continue
            got = []
            for a, b in parse.parse_matchups(self.web.league_home(w).html):
                try:
                    page = self.web.matchup_page(w, a.team_id, b.team_id)
                except YahooSessionExpired:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self.warnings.append(f"no pude leer el partido {a.name} vs {b.name} (semana {w}): {exc}")
                    continue
                text = hist_mod.matchup_html_to_text(page.html)
                for r in hist_mod.parse_matchup_text(text, week=w, use_headers=False):
                    r.team_id = a.team_id if r.side == "left" else b.team_id
                    got.append(r)
            if got:
                saved[str(w)] = [asdict(r) for r in got]
            rows += got
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(saved))
        except OSError:
            pass
        return rows

    def history_rows(self, weeks: Optional[Sequence[int]] = None) -> list[hist_mod.PastRow]:
        """The league's finished weeks: cell 7d's saved team pages (historial_proyecciones.csv) when
        they exist, else the matchup pages."""
        rows = hist_mod.read_7d_csv(self.cfg.state_path / "historial_proyecciones.csv")
        if rows:
            wanted = set(weeks) if weeks else None
            return [r for r in rows if wanted is None or r.week in wanted]
        return self.past_weeks(weeks)

    def projection_exam(self, weeks: Optional[Sequence[int]] = None, rows: Optional[Sequence[Any]] = None) -> RunResult:
        """Own projections vs Yahoo on the finished weeks of this league, every week predicted
        with a model trained only on earlier weeks. If the own projection loses, Yahoo is used."""
        self.warnings = []
        if not self.sleeper or not hasattr(self.sleeper, "rows"):
            return RunResult("projection_exam", "Sin Sleeper", "La proyección propia necesita Sleeper (use_sleeper).",
                             notify=False)
        rows = list(rows) if rows is not None else self.history_rows(weeks)
        if not rows:
            return RunResult("projection_exam", "Sin historial", "No pude leer semanas pasadas de la liga.", notify=False)
        model = self.own_model()
        through = max(r.week for r in rows)
        ex = model.exam(through, rows)
        league = learn.lineup_comparison(ex.rows, self.cfg_slots(),
                                         team_of=lambda r: r.team_id or r.side)
        mine = [t for k, t in league.by_team_week.items() if k[0] == self.cfg.team_id] or [
            t for k, t in league.by_team_week.items() if k[0] == "left"]
        lineups = {"yahoo": sum(t["yahoo"] for t in mine), "propia": sum(t["own"] for t in mine),
                   "perfecta": sum(t["best"] for t in mine)}
        misses = learn.chronic_misses(rows, lambda r: r.team_id == self.cfg.team_id or (not r.team_id and r.side == "left"))
        mae_gain = (1 - ex.own_league / ex.yahoo) if ex.yahoo and ex.own_league is not None else 0.0
        # both measures, with margin: per-player error at least 1% lower AND the lineups it picks score
        # more than Yahoo's by more than the luck of those weeks (one standard error)
        use = bool(mae_gain >= 0.01 and league.diff > max(0.0, league.se))
        self.state.data["own_projection_ok"] = use
        self.state.save()
        self._own.clear()
        data = {"exam": ex, "lineups": lineups, "league": league, "mae_gain": mae_gain, "misses": misses,
                "bonus": self.scoring_bonus(), "use": use, "positions": list(self.cfg.own_positions), "rows": len(rows),
                "mode": self.cfg.projections}
        text = rpt.projection_exam_report(data)
        if self.warnings:
            text += "\nAvisos:\n" + "\n".join(f"  ⚠ {w}" for w in self.warnings)
        title = (f"Proyección propia: error {ex.own_league:.2f} vs Yahoo {ex.yahoo:.2f}"
                 if ex.yahoo is not None and ex.own_league is not None else "Proyección propia: sin examen")
        return RunResult("projection_exam", title, text, notify=False, data=data)

    # ------------------------------------------------ were the suggestions good?
    def _log_suggestions(self, kind: str, week: int, moves: Sequence[tuple[Player, Optional[Player], int]]) -> None:
        self.state.log_decision(self.cfg.state_path / "decisiones_log.jsonl", {
            "time": self.now_fn().isoformat(timespec="minutes"), "week": week, "tipo": kind, "mode": self.cfg.mode,
            "sugerencias": [{"add": a.name, "add_pos": a.position, "drop": d.name if d else None,
                             "drop_pos": d.position if d else None, "bid": int(bid or 0)} for a, d, bid in moves],
        })

    def real_points(self, weeks: Sequence[int]) -> tuple[score.Points, dict[str, str]]:
        """Points really scored, by (week, player): Yahoo's own where cell 7d saved them, otherwise
        Sleeper's stats in the league's scoring. Also each player's position (by name key)."""
        yahoo: dict[tuple[int, str], float] = {}
        pos: dict[str, str] = {}
        for r in hist_mod.read_7d_csv(self.cfg.state_path / "historial_proyecciones.csv"):
            key = score.name_key(r.name, r.pos)
            pos.setdefault(key, r.pos)
            if r.pts is not None:
                yahoo[(r.week, key)] = r.pts
        sleeper: dict[tuple[int, str], float] = {}
        if self.sleeper and hasattr(self.sleeper, "rows"):
            current = self.week()
            for w in sorted(set(weeks)):
                try:
                    rows = self.sleeper.rows("stats", self.season(), w, final=w < current)
                except Exception as exc:  # noqa: BLE001
                    self.warnings.append(f"sin estadísticas de Sleeper de la semana {w}: {exc}")
                    continue
                for row in rows:
                    p, k = row_key(row)
                    key = f"DEF:{k}" if p == "DEF" else k
                    v = league_points(row.get("stats") or {}, self.reception_points(), self.scoring_bonus())
                    if v is not None and k:
                        sleeper[(w, key)] = v
                        pos.setdefault(key, p)

        def points(week: int, name: str, position: str = "") -> Optional[float]:
            key = score.name_key(name, position or pos.get(score.name_key(name), ""))
            return yahoo.get((week, key), sleeper.get((week, key)))

        return points, pos

    def scorecard(self) -> RunResult:
        """Every suggestion checked against the points really scored: lineups, trades, adds, claims."""
        self.warnings = []
        last = self._target_week() - 1          # last week whose games are over
        path = self.cfg.state_path / "decisiones_log.jsonl"
        decisions = []
        try:
            for line in path.read_text().splitlines():
                try:
                    decisions.append(json.loads(line))
                except ValueError:
                    continue
        except OSError:
            pass
        moves = []
        try:
            with open(self.cfg.state_path / "movimientos_liga.csv", newline="") as fh:
                moves = list(csv.DictReader(fh))
        except OSError:
            pass
        weeks = sorted({int(d["week"]) for d in decisions if d.get("week")} | set(range(1, last + 1)))
        points, pos = self.real_points(weeks)
        names = {n for d in decisions for n in (d.get("yahoo_now") or {})}
        positions = {n: pos.get(score.name_key(n), "") for n in names}
        me = str(self.cfg.team_id)
        roster: dict[int, set[str]] = {}          # who was on your roster each week
        for r in hist_mod.read_7d_csv(self.cfg.state_path / "historial_proyecciones.csv"):
            if r.team_id == me:
                roster.setdefault(r.week, set()).add(score.name_key(r.name, r.pos))
        for d in decisions:
            if d.get("week") and d.get("yahoo_now"):
                roster.setdefault(int(d["week"]), set()).update(
                    score.name_key(n, positions.get(n, "")) for n in d["yahoo_now"])
        data = {
            "current": last + 1,
            "lineups": [w for w in score.lineup_weeks(decisions, points, positions) if w.week <= last + 1],
            "trades": score.trade_checks(moves, me, points, last, roster),
            "adds": score.add_checks(moves, me, points, last, roster),
            "suggestions": score.suggestion_checks(decisions, points, last),
        }
        text = rpt.scorecard_report(data)
        if not decisions and not moves:
            text += ("\nTodavía no hay nada guardado: las decisiones se guardan al correr la celda 4 u 8, y los "
                     "movimientos de la liga al correr la 6c.")
        if self.warnings:
            text += "\nAvisos:\n" + "\n".join(f"  ⚠ {w}" for w in self.warnings)
        done = [w for w in data["lineups"] if w.week <= last]
        title = ("Auditoría: seguir mis alineaciones habría dado "
                 f"{sum(w.recommended - w.played for w in done):+.1f} pts" if done else "Auditoría de sugerencias")
        return RunResult("scorecard", title, text, notify=False, data=data)

    def cfg_slots(self) -> list[str]:
        slots = self.league_settings().starting_slots
        return slots or list(learn.SLOTS)

    def attach_actuals(self, roster: Roster) -> None:
        """Real points for players whose game started (the lineup page shows projections)."""
        if not any(started(p) or (p.locked and p.kickoff is None) for p in roster.players):
            return
        try:
            points = self.web.team_points(team_id=roster.team_id, week=roster.week)
        except YahooSessionExpired:
            raise
        except Exception as exc:  # noqa: BLE001
            self.warnings.append(f"no pude leer los puntos reales: {exc}")
            return
        for p in roster.players:
            if p.pid not in points:
                continue
            if not p.game_state and p.locked:
                p.game_state = "in"  # locked but no schedule: treat as under way
            if started(p):
                p.actual = points[p.pid]

    def trade(self, give: Sequence[str], get: Sequence[str], week: Optional[int] = None) -> RunResult:
        self.warnings = []
        week = week or self.week()
        roster = self.load_roster(week)
        self.enrich(roster.players, week)
        active = [p for p in roster.players if p.slot != "IR"]
        give_players = [p for p in active if p.pid in self.resolve(give, active)]
        if len(give_players) != len(give):
            missing = set(give) - {p.name for p in give_players}
            return RunResult("trade", "Trade: jugador no encontrado", f"No están en tu roster: {missing}", notify=False)
        start = self._weekly_for_roster(active, week)
        get_players, free = [], []
        for name in get:
            found = self.find_player(name, start, roster.slots)
            if found is None:
                return RunResult("trade", "Trade: jugador no encontrado",
                                 f"No encontré a «{name}» en Yahoo. Escríbelo como aparece en Yahoo.", notify=False)
            get_players.append(found)
            if re.match(r"(free agent|waivers?\b|fa$|w \()", found.owner.strip().lower()):
                free.append(found.name)
        wset = self.waiver_settings()
        try:
            first_playoff = self.league_settings().playoff_start_week or 15
        except YahooSessionExpired:
            raise
        except Exception:  # noqa: BLE001
            first_playoff = 15
        playoffs = list(range(first_playoff, wset.last_week + 1))
        rep = evaluate_trade(active, give_players, get_players, roster.slots, start,
                             len(roster.slots) + roster.bench_size, wset, playoff_weeks=playoffs)
        text = rpt.trade_report(rep)
        try:
            me = next((r for r in self.standings() if str(r["team_id"]) == str(self.cfg.team_id)), None)
        except YahooSessionExpired:
            raise
        except Exception:  # noqa: BLE001
            me = None
        if me and rep.playoff_weeks:
            text += (f"\nVas {me['rank']}.º ({me['w']}-{me['l']}" + (f"-{me['t']}" if me["t"] else "") + "): "
                     + ("con tu lugar en playoffs casi seguro, lo que más cuenta son las semanas "
                        if me["rank"] <= 2 else "necesitas ganar ya y también llegar fuerte a las semanas ")
                     + f"S{rep.playoff_weeks[0]}–S{rep.playoff_weeks[-1]} ({rep.playoffs:+.1f} pts con este trade).")
        if free:
            text = (f"Ojo: {', '.join(free)} no tiene dueño ({'agente libre / waivers'}). No se consigue con un "
                    "trade: se agrega en waivers (celda 6). Abajo va el cálculo como si lo agregaras.\n\n" + text)
        return RunResult("trade", rep.verdict.split(":")[0], text, notify=False, data={"trade": rep})

    def find_player(self, name: str, week: int, slots: Sequence[str]) -> Optional[Player]:
        """Any NFL player by name: Yahoo's own search first, then Sleeper's id map."""
        key = norm_name(name)
        hit = None
        try:
            hits = self.web.search_players(name)
            hit = next((h for h in hits if norm_name(h.name) == key), hits[0] if len(hits) == 1 else None)
        except YahooSessionExpired:
            raise
        except Exception as exc:  # noqa: BLE001
            self.warnings.append(f"búsqueda en Yahoo falló: {exc}")
        pid = hit.pid if hit else ""
        sp = None
        if not pid and self.sleeper:
            try:
                sp = self.sleeper.match(name=name)
            except Exception:  # noqa: BLE001
                sp = None
            pid = str((sp or {}).get("yahoo_id") or "")
        if not pid:
            return None
        note = self.web.playernote(pid)
        positions = note.positions or (hit.positions if hit else []) or [(sp or {}).get("position", "")]
        return Player(
            pid=pid, name=note.name or (hit.name if hit else name), position=positions[0] if positions else "",
            team=(hit.team if hit else norm_team((sp or {}).get("team"))), eligible=eligible_slots(positions, slots),
            weekly=projected_weekly(note, week), owner=note.owner,
        )

    # --------------------------------------------------------- delivery
    def deliver(self, result: RunResult, dedupe: bool = True) -> RunResult:
        if (dedupe and result.task == "gameday" and not result.urgent and not result.changed
                and self.notifier.enabled and self.state.resolve("gameday")):
            self.notifier.send("✓ Listo: Yahoo ya tiene la alineación recomendada",
                               "La alerta anterior quedó resuelta: tu alineación en Yahoo coincide con la recomendada.",
                               urgent=False, click_url=self.team_url)
        if not result.notify or not self.notifier.enabled:
            return result
        title = result.title
        if dedupe and result.task == "gameday":
            send, times = self.state.should_send("gameday", result.text, result.urgent, time.time(),
                                                 self.cfg.resend_minutes, self.cfg.max_resends)
            if not send:
                return result
            if times:
                title = f"RECORDATORIO {times}: {title}"
        errors = self.notifier.send(title, result.text, urgent=result.urgent, click_url=self.team_url)
        if errors:
            print("Avisos de notificación:", "; ".join(errors))
        return result

    def run(self, task: str, **kwargs: Any) -> RunResult:
        """Run a task and always deliver something: failures become urgent notifications."""
        try:
            result = getattr(self, task)(**kwargs)
        except YahooSessionExpired as exc:
            result = RunResult(task, "⚠ Sesión de Yahoo vencida", str(exc), urgent=True)
        except Exception as exc:  # noqa: BLE001
            result = RunResult(task, f"⚠ Error en {task}", f"{type(exc).__name__}: {exc}", urgent=True)
        return self.deliver(result)

    def loop(self, hours: float = 10.0, every_minutes: int = 10) -> None:
        """Keep checking game-day inactives (for a Colab session left open on Sunday)."""
        end = time.monotonic() + hours * 3600
        while time.monotonic() < end:
            result = self.run("gameday")
            stamp = datetime.now(self.tz).strftime("%H:%M")
            print(f"[{stamp}] {result.title}")
            time.sleep(every_minutes * 60)


def role_mod_protected(p: Player, never_drop: Sequence[str]) -> bool:
    keys = {norm_name(x) for x in never_drop} | set(never_drop)
    return p.pid in keys or norm_name(p.name) in keys


def _pct(x: float) -> str:
    return f"{x * 100:.0f}%"


def _simple(p: Optional[Player]) -> float:
    """Yahoo's projection as it adds up in the 'suma simple' (a player ruled out counts 0)."""
    return 0.0 if p is None or p.prob <= 0 else p.proj


_DAYS = {"tue": 0, "wed": 1, "thu": 2, "fri": 3, "sat": 4, "sun": 5, "mon": 6}
_KICK_RE = re.compile(r"\b(Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+(\d{1,2}):(\d{2})\s*([ap]m)", re.I)


def kickoff_from_text(text: str, now: datetime, tz: ZoneInfo) -> Optional[datetime]:
    """'Sun 8:20 pm' -> that day of the current Yahoo week (Tuesday..Monday), in UTC."""
    m = _KICK_RE.search(text or "")
    if not m:
        return None
    day, hour, minute, ampm = m.group(1).lower(), int(m.group(2)), int(m.group(3)), m.group(4).lower()
    hour = hour % 12 + (12 if ampm == "pm" else 0)
    local_now = now.astimezone(tz)
    week_start = local_now.date() - timedelta(days=(local_now.weekday() - 1) % 7)  # last Tuesday
    date = week_start + timedelta(days=_DAYS[day])
    return datetime(date.year, date.month, date.day, hour, minute, tzinfo=tz).astimezone(timezone.utc)


def projected_weekly(note: parse.PlayerNote, week: int) -> dict[int, float]:
    """Only Yahoo's projections (weeks marked with *), never points already scored."""
    return {w: v for w, v in note.weekly.items() if w >= week and w in note.projected_weeks}


def apply_injury_outlook(p: Player, week: int, status_is_for_this_game: bool = True) -> None:
    """Yahoo's future-week projections assume everyone is healthy. Discount the
    next weeks for injured players: IR-type out 4 weeks, Out/Doubtful half next
    week, and this week times the chance of playing.

    When `week` is the week *after* the game the status was given for (waivers
    run on Monday/Tuesday), Out/Doubtful count half in `week` instead of zero."""
    if not p.weekly:
        return
    if p.status in ("IR", "PUP", "NFI", "SUSP"):
        factors = {week + i: 0.0 for i in range(4)}
    elif p.status in ("O", "NA", "D"):
        if status_is_for_this_game:
            factors = {week: p.prob if p.status == "D" else 0.0, week + 1: 0.5}
        else:
            factors = {week: 0.5}
    elif p.status == "Q" and status_is_for_this_game:
        factors = {week: p.prob}
    else:
        factors = {}
    for w, f in factors.items():
        if w in p.weekly:
            p.weekly[w] = round(p.weekly[w] * f, 2)
