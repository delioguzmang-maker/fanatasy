"""Human-readable reports (Spanish). Every recommendation carries its numbers."""

from __future__ import annotations

from datetime import datetime
from typing import Iterable, Optional, Sequence
from zoneinfo import ZoneInfo

from .matchup import LineupAudit
from .models import LineupPlan, Move, Player, WriteResult
from .optimizer import OptimizerSettings, breakeven_probability
from .trade import TradeReport
from .waivers import ClaimPlan

MODE_TEXT = {
    "sugerir": "solo sugerencias (no toca Yahoo)",
    "simulacro": "simulacro (prueba los cambios sin guardarlos)",
    "automatico": "automático (guarda los cambios en Yahoo)",
}


def when(dt: Optional[datetime], tz: ZoneInfo) -> str:
    if dt is None:
        return "hora ?"
    local = dt.astimezone(tz)
    days = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]
    hour = local.strftime("%I:%M %p").lstrip("0").lower()
    return f"{days[local.weekday()]} {hour}"


def _pct(x: float) -> str:
    return f"{x * 100:.0f}%"


def lineup_table(plan: LineupPlan) -> list[str]:
    lines = []
    for a in plan.assignments:
        if a.player is None:
            lines.append(f"  {a.slot:<6} (vacío)")
            continue
        p = a.player
        flag = f" [{p.status} {_pct(p.prob)}]" if p.status else ""
        lock = " 🔒" if p.locked else ""
        lines.append(f"  {a.slot:<6} {p.name:<24} {p.proj:6.2f}{flag}{lock}")
    return lines


def move_lines(moves: Sequence[Move]) -> list[str]:
    out = []
    for i, m in enumerate(moves, 1):
        p = m.player
        if m.to_slot == "BN":
            out.append(f"  {i}. {p.name} ({m.from_slot}, {p.proj:.2f}) → banca")
        elif m.from_slot == "BN":
            out.append(f"  {i}. {p.name} ({p.position}, {p.proj:.2f}) → {m.to_slot}")
        else:
            out.append(f"  {i}. {p.name}: {m.from_slot} → {m.to_slot}")
    return out


def uncertain_lines(players: Iterable[Player], plan: LineupPlan, settings: OptimizerSettings, tz: ZoneInfo) -> list[str]:
    by_pid = {p.pid: p for p in players}
    starters = {a.player.pid for a in plan.assignments if a.player}
    shared = {b for b in plan.hedges.values() if list(plan.hedges.values()).count(b) > 1}
    out = []
    for p in sorted(by_pid.values(), key=lambda x: -x.proj):
        if p.slot == "IR" or not p.status or p.prob >= 1.0:
            continue
        head = f"  {p.name} ({p.status}, juega {_pct(p.prob)}, {when(p.kickoff, tz)})"
        if p.practice:
            head += f" práctica: {p.practice}"
        if p.pid in starters:
            backup = by_pid.get(plan.hedges.get(p.pid, ""))
            tail = (f" — titular; si sale inactivo entra {backup.name} ({backup.proj:.2f}, {when(backup.kickoff, tz)})"
                    if backup else " — titular SIN respaldo que juegue después")
            if backup and backup.pid in shared:
                tail += " (es el mismo suplente de otro dudoso: cubre a uno solo; el esperado ya lo cuenta así)"
        elif p.prob == 0.0:
            tail = " — fuera"
        else:
            need = breakeven_probability(p, plan, settings)
            tail = f" — banca: necesita ≥{_pct(need)} para entrar" if need else " — banca"
        out.append(head + tail)
    return out


def write_lines(results: Sequence[WriteResult]) -> list[str]:
    out = []
    for r in results:
        mark = "✅" if r.ok else "❌"
        tag = " (simulacro)" if r.dry_run else ""
        out.append(f"{mark} {r.detail}{tag}")
        out += [f"   - no aplicado: {f}" for f in r.failed]
        out += [f"   - evidencia: {e}" for e in r.evidence if e.endswith(".png")]
    return out


def lineup_report(
    week: int,
    mode: str,
    players: Sequence[Player],
    before: LineupPlan,
    plan: LineupPlan,
    moves: Sequence[Move],
    obj_before: float,
    obj_after: float,
    decided: bool,
    threshold: float,
    writes: Sequence[WriteResult],
    settings: OptimizerSettings,
    tz: ZoneInfo,
    warnings: Sequence[str] = (),
    link: str = "",
) -> str:
    lines = [f"Semana {week} · modo: {MODE_TEXT.get(mode, mode)}"]
    if moves:
        verb = "Cambios" if decided else f"Cambios posibles (no alcanzan el mínimo de {threshold:.2f} pts)"
        lines.append(f"{verb} ({plan.naive - before.naive:+.2f} pts proyectados):")
        lines += move_lines(moves)
    else:
        lines.append("Tu alineación ya es la de más puntos esperados con estas proyecciones y estos estados de "
                     "lesión. No hay cambios.")
    lines.append(f"Suma simple (proyecciones sumadas): {before.naive:.2f} → {plan.naive:.2f}")
    lines.append(f"Esperado (dudosos × su probabilidad de jugar, más el suplente que entraría): "
                 f"{before.ev:.2f} → {plan.ev:.2f}")
    lines.append("Alineación recomendada:")
    lines += lineup_table(plan)
    doubts = uncertain_lines(players, plan, settings, tz)
    if doubts:
        lines.append("Jugadores dudosos:")
        lines += doubts
    if writes:
        lines.append("Resultado en Yahoo:")
        lines += write_lines(writes)
    elif moves and decided and mode == "sugerir":
        lines.append("Hazlo en la app de Yahoo (modo sugerir: no se tocó nada).")
    if warnings:
        lines.append("Avisos:")
        lines += [f"  ⚠ {w}" for w in warnings]
    if link:
        lines.append(link)
    return "\n".join(lines)


def claims_report(
    week: int,
    mode: str,
    claims: Sequence[ClaimPlan],
    balance: Optional[int],
    rival_max: Optional[int],
    history: Sequence[int],
    writes: Sequence[WriteResult],
    ir_moves: Sequence[Player] = (),
    warnings: Sequence[str] = (),
    link: str = "",
) -> str:
    lines = [f"Waivers semana {week} · modo: {MODE_TEXT.get(mode, mode)}"]
    lines.append(f"Saldo FAAB: {'$' + str(balance) if balance is not None else 'desconocido'}"
                 + (f" · el rival con más saldo tiene ${rival_max}" if rival_max is not None else ""))
    if history:
        lines.append("Pujas ganadoras recientes en tu liga: " + ", ".join(f"${x}" for x in history[:10]))
    for p in ir_moves:
        lines.append(f"• Mueve a {p.name} al puesto IR: libera un lugar sin soltar a nadie.")
    if not claims:
        lines.append("Ningún jugador disponible mejora tus titulares lo suficiente para gastar FAAB. No pujes por "
                     "titulares (mira abajo las mejoras de banca).")
    for i, c in enumerate(claims, 1):
        drop = f"soltar a {c.drop.name}" if c.drop else "sin soltar a nadie (hay espacio)"
        kind = f"puja ${c.bid}" if c.on_waivers else "agente libre: agrégalo ya ($0)"
        nxt = ", ".join(f"{x:.1f}" for x in c.next_weeks)
        lines.append(f"{i}. Agregar {c.add.name} ({c.add.position}, {c.add.team}) · {drop} · {kind}")
        lines.append(f"   Sube tu alineación {c.gain:.1f} pts ponderados en lo que queda "
                     f"({c.avg_gain:.2f}/semana). Proyección próximas semanas: {nxt}")
        lines.append(f"   Puja: {c.bid_reason}")
    if writes:
        lines.append("Resultado en Yahoo:")
        lines += write_lines(writes)
    if warnings:
        lines.append("Avisos:")
        lines += [f"  ⚠ {w}" for w in warnings]
    if link:
        lines.append(link)
    return "\n".join(lines)


def forecast_lines(fc) -> list[str]:
    """The week's game, printed with the same words and numbers by cells 4, 5, 5b and 5d."""
    src = "proyección propia" if fc.source == "propia" else "proyección de Yahoo"
    lines = [f"PARTIDO semana {fc.week}: {fc.my_name} vs {fc.opp_name} (mismo cálculo en las celdas 4, 5, 5b y 5d)"]
    if fc.my_scored or fc.opp_scored:
        lines.append(f"  Puntos ya anotados: {fc.my_scored:.2f} vs {fc.opp_scored:.2f} "
                     f"(les faltan por jugar: tú {fc.my_pending}, rival {fc.opp_pending})")
    mine = f"  Tú:    suma simple {fc.my_simple:.2f} · esperado {fc.my_ev:.2f} ± {fc.my_sd:.0f}"
    if abs(fc.my_now_ev - fc.my_ev) > 0.05:
        mine += f" con la alineación recomendada ({fc.my_now_ev:.2f} con la que tienes hoy en Yahoo)"
    lines.append(mine)
    theirs = f"  Rival: suma simple {fc.opp_simple:.2f} · esperado {fc.opp_ev:.2f} ± {fc.opp_sd:.0f} con su mejor alineación"
    if abs(fc.opp_now_ev - fc.opp_ev) > 0.05:
        theirs += f" ({fc.opp_now_ev:.2f} con la que tiene hoy)"
    lines.append(theirs)
    if fc.live and fc.my_pending == 0 and fc.opp_pending == 0:
        lines.append("  Todos los partidos terminaron: " + ("GANASTE" if fc.my_ev > fc.opp_ev
                                                               else "perdiste" if fc.my_ev < fc.opp_ev else "empate"))
    else:
        line = f"  Probabilidad de ganar: {_pct(fc.win_prob)}"
        if abs(fc.win_prob_now - fc.win_prob) >= 0.005:
            line += f" ({_pct(fc.win_prob_now)} si él no corrige su alineación)"
        lines.append(line)
    q = (f"un Q cuenta {fc.q_factor:.2f}, medido en tu liga" if getattr(fc, "q_learned", False)
         else f"un Q cuenta {getattr(fc, 'q_factor', 0.75):.2f} hasta que la celda 7f lo mida en tu liga")
    lines.append(f"  Método: {src}. «Suma simple» = proyecciones sumadas. «Esperado» = cada dudoso × su probabilidad "
                 f"de jugar ({q}), más el suplente que entraría si sale inactivo (cada suplente cubre a uno). «±» = "
                 "variación típica de un equipo en una semana" + (f", ajustada con tu liga (× {fc.sd_scale:.2f})"
                                                                  if abs(fc.sd_scale - 1.0) > 0.01 else "") + ".")
    return lines


def learning_report(d: dict) -> str:
    """What learn_from_past measured (cell 7f)."""
    lines = [f"LO QUE APRENDÍ DE LAS SEMANAS 1 A {d['hasta']} (se guarda y lo usan desde ya las celdas 4, 5, 5b y 5d)"]
    q = d.get("q")
    if q is None:
        lines.append("• Dudosos (Q): todavía no hay estado_log.csv (se escribe cada vez que corres la celda 4 o 5).")
    elif q.get("raw") is None:
        lines.append(f"• Dudosos (Q): {q['texto']}")
    else:
        lines.append(f"• Dudosos (Q): {q['texto']} Desde ahora un Q cuenta {q['factor']:.2f} (antes 0.75).")
    b, a = d.get("before") or {}, d.get("after") or {}
    if a.get("n"):
        lines.append(f"• Probabilidad de ganar, examinada en {a['n']} partidos ya jugados de tu liga (con la proyección de "
                     f"Yahoo de la alineación que cada uno jugó): el favorito ganó {a['favorito']} de {a['n']} "
                     f"({a['favorito'] / a['n']:.0%}).")
        lines.append(f"  Brier (0.25 = tirar una moneda; más bajo = mejor): {b.get('brier', 0):.3f} con la «±» de antes, "
                     f"{a['brier']:.3f} con la ajustada.")
        for k in a.get("buckets", []):
            lines.append(f"    favorito al {k['rango']}: el modelo decía {k['predicho']:.0%}, ganó el {k['real']:.0%} "
                         f"({k['n']} partidos)")
    else:
        lines.append("• Probabilidad de ganar: sin partidos para examinar (corre la 7d para guardar las semanas de "
                     "todos los equipos).")
    if d.get("raw") is not None:
        how = ("los equipos se alejan de su proyección" + (" más" if d["raw"] > 1 else " menos")
               + f" de lo que suponía el modelo ({d['raw']:.2f}×, en {d['team_weeks']} semanas-equipo)")
        lines.append(f"• Variación de los marcadores: {how}. "
                     + (f"La «±» ahora se multiplica por {d['scale']:.2f} (con freno hacia 1)." if d["used"] else
                        "Son pocas semanas-equipo (hacen falta 24): la «±» no se cambia todavía."))
    if not d.get("from_7d"):
        lines.append("  (Sin la celda 7d solo tengo tus partidos; con ella aprendo de los 12 equipos.)")
    lines.append("• Alertas de rol: una noticia sin fecha ya no es alerta si en su último partido tuvo su uso normal, "
                 "y un fumble solo no cuenta como pérdida de puesto (la falsa alarma de Bucky Irving).")
    return "\n".join(lines)


def matchup_report(fc, audit: LineupAudit) -> str:
    lines = forecast_lines(fc)
    if audit.issues:
        lines.append("Errores que el rival todavía puede corregir (con el mismo descuento por dudosos):")
        lines += [f"  • {x}" for x in audit.issues]
    lines.append("La probabilidad es una estimación, no un dato de Yahoo.")
    return "\n".join(lines)


def _tag(p: Optional[Player]) -> str:
    if p is None:
        return "(vacío)"
    status = f" [{p.status} {_pct(p.prob)}]" if p.status and p.prob < 1 else ""
    value = 0.0 if p.prob <= 0 else p.proj
    return f"{p.name} {value:.1f}{status}"


def preview_report(pv: dict) -> str:
    """Next-opponent scouting report (see Autopilot.preview)."""
    fc = pv["forecast"]
    lines = [f"Semana {pv['week']}: {pv['my_name']} vs {pv['opp_name']}"]
    me, him = pv.get("my_place"), pv.get("opp_place")
    if me:
        line = f"Clasificación (de los marcadores reales): vas {me['rank']}.º, {me['w']}-{me['l']}"
        line += (f"-{me['t']}" if me["t"] else "") + f", {me['pf']:.1f} pts a favor"
        if him:
            line += f" · él va {him['rank']}.º, {him['w']}-{him['l']}" + (f"-{him['t']}" if him["t"] else "")
        lines.append(line)
    hist = pv["history"]
    if hist:
        lines.append("Resultados anteriores (tú / rival; G = ganó, P = perdió):")
        for h in hist:
            mine = "—" if h["mine"] is None else f"{h['mine']:.2f} ({h['mine_result']})"
            his = "—" if h["opp"] is None else f"{h['opp']:.2f} ({h['opp_result']})"
            lines.append(f"  S{h['week']}: {mine}  /  {his}")
        if pv["my_avg"] is not None and pv["opp_avg"] is not None:
            lines.append(f"Promedio en la temporada: tú {pv['my_avg']:.2f} · rival {pv['opp_avg']:.2f}")
    lines += forecast_lines(fc)
    lines.append("Posición por posición (proyección de cada uno; [Q 75%] = dudoso y su probabilidad de jugar):")
    for row in pv["slots"]:
        lines.append(f"  {row['slot']:<6} {_tag(row['mine']):<34} vs {_tag(row['opp']):<34} {row['diff']:+.1f}")
    lines.append(f"  Suma simple: {fc.my_simple:.2f} vs {fc.opp_simple:.2f}; el esperado de arriba descuenta a los dudosos.")
    for who, byes in (("Tus", pv["my_byes"]), ("Sus", pv["opp_byes"])):
        if byes:
            lines.append(f"{who} jugadores en semana de descanso: {', '.join(byes)}")
    lines.append("Estrategia:")
    lines += [f"  • {x}" for x in pv["strategy"]]
    return "\n".join(lines)


def trade_report(rep: TradeReport) -> str:
    lines = [
        "Trade: das " + ", ".join(p.name for p in rep.give) + " · recibes " + ", ".join(p.name for p in rep.get),
        *rep.checks,
        "Por semana (+ = mejor para ti): " + ", ".join(f"S{w} {d:+.1f}" for w, d in sorted(rep.per_week.items())),
        f"Veredicto: {rep.verdict}",
    ]
    return "\n".join(lines)


def dead_line(dead) -> str:
    """The same sentence in cells 5d and 6 (waivers.dead_spots)."""
    return ("Lugares muertos (no están en tu alineación de esta semana ni de suplentes de un dudoso, no entrarían "
            "en las próximas 3 y soltarlos no te quita puntos; la misma lista en las celdas 5d y 6): "
            + ", ".join(f"{p.name} ({p.position})" for p, _ in dead[:5]))


def bench_report(dead, upgrades) -> str:
    """Dead roster spots and free bench upgrades (depth for byes and injuries)."""
    if not dead and not upgrades:
        return ""
    lines = ["", "MEJORAS DE BANCA (no suben tus titulares de hoy, pero te dan suplentes para descansos y lesiones):"]
    if dead:
        lines.append(dead_line(dead))
    for u in upgrades:
        how = "puja $1" if u.on_waivers else "agente libre: $0"
        lines.append(f"  → Suelta a {u.drop.name} ({u.drop.position}) y agrega a {u.add.name} ({u.add.position}, "
                     f"{u.add.team}) · {how}. Promedio próximas 4 semanas {u.depth:.2f} (suplente para el FLEX, descansos "
                     f"y lesiones); con las proyecciones de hoy tu alineación cambia {u.gain:+.1f} pts.")
    if dead and not upgrades:
        lines.append("  Ningún corredor, receptor o ala cerrada libre le da más valor a ese lugar ahora mismo.")
    return "\n".join(lines)


def _who(p) -> str:
    own = f" (Yahoo {p.yahoo_proj:.1f})" if getattr(p, "yahoo_proj", None) is not None else ""
    status = f" [{p.status} {_pct(p.prob)}]" if p.status and p.prob < 1 else ""
    return f"{p.name} {p.proj:.1f}{status}{own}"


def win_week_report(d: dict) -> str:
    """Moves for this week's game (see Autopilot.win_week)."""
    fc = d["forecast"]
    lines = forecast_lines(fc)
    for who, byes in (("Tus", d["my_byes"]), ("Sus", d["opp_byes"])):
        if byes:
            lines.append(f"{who} jugadores en descanso: " + ", ".join(f"{p.name} ({p.position})" for p in byes))
    if d.get("ir_moves"):
        lines.append("Primero: mueve al IR a " + ", ".join(p.name for p in d["ir_moves"])
                     + " (libera un lugar sin soltar a nadie).")
    if d.get("dead"):
        lines.append(dead_line(d["dead"]) + ". Se sueltan antes que nadie.")
    if not d["options"]:
        lines.append("Ningún agente libre sube tu probabilidad de ganar lo suficiente: no cambies nada.")
        return "\n".join(lines)
    for i, o in enumerate(d["options"], 1):
        head = "MEJOR PLAN" if i == 1 else f"Alternativa {i - 1}"
        lines.append(f"{head}: {_pct(d['wp'])} → {_pct(o['wp'])} de ganar (esperado {fc.my_ev:.2f} → {o['ev']:.2f}, "
                     f"mismo método; resto de temporada {o['ros']:+.1f} pts)")
        drops = o["drops"] + [None] * (len(o["adds"]) - len(o["drops"]))
        for a, dr, (bid, _why) in zip(o["adds"], drops, o["bids"]):
            how = (f"puja ${bid} (waivers {a.owner[2:].strip('()') or ''})".replace(" ()", "")
                   if a.owner.upper().startswith("W") else "agente libre: agrégalo YA, antes que otro (sin puja)")
            if dr is None:
                out = " — sin soltar a nadie (tienes lugar)"
            else:
                out = f" — suelta a {dr.name}" + (" (lugar muerto)" if dr.pid in o.get("dead", set()) else "")
            lines.append(f"  + {a.name} ({a.position}, {a.team}) {a.proj:.1f} pts{out} · {how}")
        if i == 1:
            lines.append("  Alineación con este plan:")
            for asg in o["lineup"]:
                p = asg.player
                lines.append(f"    {asg.slot:<6} {_who(p) if p else '(vacío)'}")
            if o["bids"] and o["bids"][0][1] and o["adds"][0].owner.upper().startswith("W"):
                lines.append(f"  Cómo salió la puja: {o['bids'][0][1]}")
    lines.append("Los puntos del resto de la temporada se cobran: perder 1 punto de alineación en semanas futuras "
                 f"cuesta lo mismo que {d['rate'] * 100:.1f} puntos de % de ganar esta semana.")
    if d["wp"] < 0.4:
        lines.append("Llegas abajo: entre dos opciones parecidas elige la de más techo (más balones o más pases).")
    return "\n".join(lines)


def bye_radar_report(rows: list, covered: int = 0) -> str:
    head = ("Radar de descansos" + (f" (desde la semana {rows[0]['week']}; la semana {covered} está en la 5d)"
                                    if rows and covered else "")
            + ": tu mejor alineación de cada semana con la proyección de Yahoo, sin descontar dudosos "
              "(todavía no se sabe quién lo estará); «normal» = tu alineación de una semana sin descansos.")
    lines = [head]
    for r in rows:
        diff = r["total"] - r["normal"]
        flag = "⚠ " if r["empty"] or diff < -8 else "  "
        lines.append(f"{flag}Semana {r['week']}: {r['total']:.1f} pts ({diff:+.1f} contra tu semana normal)")
        if r["off"]:
            lines.append("    Titulares que no juegan: " + ", ".join(f"{p.name} ({p.position}, {p.team})" for p in r["off"]))
        if r["empty"]:
            lines.append("    Puestos vacíos: " + ", ".join(r["empty"]))
        for g, c in r["fixes"]:
            when = "puja en waivers" if c.owner.upper().startswith("W") else "agente libre"
            lines.append(f"    → {c.name} ({c.position}, {c.team}, {when}): +{g:.1f} esa semana")
    lines.append("Consejo: el que cubre una semana mala se consigue barato 1–2 semanas antes; "
                 "la misma semana lo buscan todos.")
    return "\n".join(lines)


def projection_exam_report(d: dict) -> str:
    ex = d["exam"]
    lines = [f"EXAMEN de la proyección propia (semanas pasadas de tu liga, {d['rows']} jugador-semanas leídas).",
             "Cada semana se predijo con un modelo entrenado SOLO con semanas anteriores, como en la vida real.",
             f"Posiciones con proyección propia: {', '.join(d['positions'])} (K y DEF siguen con Yahoo).",
             "Semana | jugadores | error Yahoo | error propia | (toda la NFL: Sleeper → propia)"]
    for w in ex.weeks:
        if w.mae_yahoo is None:
            continue
        lines.append(f"  S{w.week:<3} {w.n_league:>4}       {w.mae_yahoo:5.2f}        {w.mae_own_league:5.2f}"
                     f"        ({w.mae_sleeper:.2f} → {w.mae_own:.2f}, {w.n_nfl} jugadores)")
    if ex.yahoo is not None:
        lines.append(f"Promedio: Yahoo {ex.yahoo:.2f} · propia {ex.own_league:.2f} pts de error por jugador "
                     f"({(ex.own_league / ex.yahoo - 1) * 100:+.1f}%)")
    if ex.pairs_n:
        lines.append(f"Decisiones titular/banca (pares de la misma posición y semana, {ex.pairs_n}): "
                     f"Yahoo acierta {_pct(ex.pairs_yahoo)} · propia {_pct(ex.pairs_own)}")
    lg = d.get("league")
    if lg is not None and lg.by_team_week:
        lines.append(f"LO QUE DECIDE PARTIDOS: la alineación que cada proyección habría elegido, en las "
                     f"{len(lg.by_team_week)} semanas-equipo de la liga (puntos reales): propia {lg.diff:+.1f} contra "
                     f"Yahoo (±{lg.se:.0f} de pura suerte); mejor en {lg.better}, peor en {lg.worse}, igual en {lg.same}.")
    lu = d["lineups"]
    if lu["perfecta"]:
        lines.append(f"Tus alineaciones elegidas con cada proyección (puntos reales): Yahoo {lu['yahoo']:.1f} · "
                     f"propia {lu['propia']:.1f} · perfecta (sabiendo el futuro) {lu['perfecta']:.1f}")
    if d["bonus"]:
        names = {"pass_td": "TD de pase", "pass_int": "intercepción", "pass_yd": "yarda de pase"}
        lines.append("Puntuación de tu liga aprendida (sobre la de Sleeper): " +
                     ", ".join(f"{names.get(k, k)} {v:+g}" for k, v in d["bonus"].items()))
    if d["misses"]:
        lines.append("Jugadores tuyos que Yahoo proyecta mal una y otra vez (el modelo ya lo toma en cuenta):")
        lines += [f"  • {m}" for m in d["misses"]]
    lines.append("REGLA: la propia se usa solo si baja el error al menos 1% Y sus alineaciones suman más que Yahoo "
                 "por encima de la suerte.")
    if d["use"]:
        lines.append("DECISIÓN: le gana a Yahoo en las dos cosas: se usa la proyección propia en alineación, rival, "
                     "waivers y piloto.")
    else:
        lines.append(f"DECISIÓN: no le gana a Yahoo con claridad (error {d.get('mae_gain', 0) * 100:+.1f}% mejor, "
                     "alineaciones dentro de la suerte): se usa Yahoo"
                     + (" (tu configuración dice 'propia': la propia se sigue usando igual)."
                        if d.get("mode") == "propia" else "."))
    lines.append("Límite real: un partido es en gran parte suerte. Ni sabiendo el promedio real de cada jugador "
                 "se baja de ~5 pts de error; las mejores proyecciones ganan por décimas, y esas décimas "
                 "se notan en muchas decisiones a lo largo de la temporada.")
    return "\n".join(lines)


def scorecard_report(d: dict) -> str:
    """Were the suggestions good? (see Autopilot.scorecard)"""
    lines = ["¿FUERON BUENAS LAS SUGERENCIAS? (puntos reales: Yahoo cuando la 7d los guardó, si no Sleeper "
             "con la puntuación de tu liga; pateadores aproximados)"]
    weeks = d["lineups"]
    if weeks:
        lines.append("ALINEACIÓN: lo que jugaste · lo que recomendé al final · la mejor posible con tu roster")
        for w in weeks:
            tag = "seguiste la recomendación" if w.followed else f"recomendado {w.recommended - w.played:+.1f}"
            lines.append(f"  S{w.week}: jugaste {w.played:.1f} · recomendado {w.recommended:.1f} · mejor {w.best:.1f} "
                         f"({tag})" + (f" — {'; '.join(w.differences)}" if w.differences else ""))
            if w.missing and w.week >= d["current"]:
                lines.append(f"      (todavía sin puntos: {', '.join(w.missing)})")
        done = [w for w in weeks if w.week < d["current"]]
        if done:
            gain = sum(w.recommended - w.played for w in done)
            lost = sum(w.best - w.recommended for w in done)
            lines.append(f"  Total semanas terminadas: seguir la recomendación habría dado {gain:+.1f} pts; aun así quedaron "
                         f"{lost:.1f} pts en la banca que ninguna proyección veía venir.")
    for title, items in (("TRADES (después del trade: lo que recibiste − lo que diste)", d["trades"]),
                         ("ALTAS (el que agregaste − el que soltaste, en las semanas que lo tuviste; "
                          "en K y DEF casi todo es suerte del rival de esa semana)", d["adds"]),
                         ("SUGERENCIAS DE PUJAS Y DE LA 5d (el sugerido − el que decía soltar)", d["suggestions"])):
        if not items:
            continue
        lines.append(title)
        for m in items:
            verdict = ("sin baja: no hay con qué comparar" if m.kind == "alta" and not m.gave
                       else "buena" if m.net > 2 else "mala" if m.net < -2 else "neutra")
            ws = (f"S{m.weeks[0]}-{m.weeks[-1]}" if len(m.weeks) > 1 and m.weeks[-1] - m.weeks[0] + 1 == len(m.weeks)
                  else "S" + ",".join(str(w) for w in m.weeks))
            gave = f" por {', '.join(m.gave)} {m.gave_points:.1f}" if m.gave else ""
            lines.append(f"  {m.date} {ws}: {', '.join(m.got)} {m.got_points:.1f}{gave} → {m.net:+.1f} ({verdict})"
                         + (f" [{m.note}]" if m.note else ""))
        total = sum(m.net for m in items if m.gave or m.kind != "alta")
        lines.append(f"  Neto: {total:+.1f} pts" + (" (sin contar las altas sin baja)" if items is d["adds"] else ""))
    if not d["suggestions"]:
        lines.append("Las sugerencias de pujas y de la 5d se guardan desde esta versión: la próxima semana aparecen aquí.")
    return "\n".join(lines)
