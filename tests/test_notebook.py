"""Run the Colab notebook's cells (3-7) against the local Yahoo mock."""

import json
import sys
import types
from pathlib import Path

from datetime import datetime, timezone

from fantasy_autopilot.config import Config
from mock_yahoo import LEAGUE, TEAM, MockYahoo

FRIDAY = datetime(2026, 9, 25, 20, 0, tzinfo=timezone.utc)
NOTEBOOK = Path(__file__).resolve().parents[1] / "FantasyAutopilot.ipynb"


def code_cells():
    nb = json.loads(NOTEBOOK.read_text())
    return ["".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code"]


def cell(prefix):
    return next(c for c in code_cells() if c.startswith(prefix))


def test_notebook_is_valid_and_has_the_steps():
    cells = code_cells()
    titles = [c.splitlines()[0] for c in cells]
    assert titles[0].startswith("#@title 1. Instalar")
    for step in ("3b. Parches", "4b. Alerta de rol", "6c. Inteligencia", "6d. Lesionados", "6e. Historia",
                 "7e. Proyección propia", "7f. ¿Fueron buenas", "5d. Ganar la semana", "5e. Radar de descansos",
                 "Piloto automático del domingo"):
        assert any(step in t for t in titles), step
    assert any(c.startswith("# ===== CELDA 7d") for c in cells)
    assert any(c.startswith("# ===== CELDA 7c") for c in cells)
    for src in cells[1:]:  # everything but the install cell (shell magics) must be valid Python
        compile(src, "cell", "exec")


def test_notebook_cells_run_against_mock(tmp_path, monkeypatch, capsys):
    import time

    from fantasy_autopilot import engine
    from fantasy_autopilot.sources import sleeper
    from fantasy_autopilot.yahoo import web

    cookies = json.dumps([{"name": "T", "value": "session", "domain": "127.0.0.1", "path": "/"}])
    colab = types.ModuleType("google.colab")
    colab.userdata = types.SimpleNamespace(get=lambda key: cookies)
    google = types.ModuleType("google")
    google.colab = colab
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.colab", colab)
    # cell 3b patches classes for the whole Colab session: undo it after this test
    monkeypatch.setattr(time, "sleep", lambda s: None)
    for cls, names in ((web.YahooWeb, ("get", "playernote", "_get_original", "_playernote_original")),
                       (sleeper.Sleeper, ("players", "_players_original")),
                       (engine.Autopilot, ("_candidates", "_candidates_original"))):
        for name in names:
            monkeypatch.setattr(cls, name, getattr(cls, name, None), raising=False)
            if getattr(cls, name) is None:
                monkeypatch.delattr(cls, name)
    with MockYahoo() as mock:
        cfg = Config(league_id=LEAGUE, team_id=TEAM, state_dir=str(tmp_path), quiet=True,
                     use_sleeper=False, use_espn=False, request_delay=0, yahoo_base_url=mock.base_url)
        ns = {"cfg": cfg, "display": print}
        exec(compile(cell("#@title 3. Conectar"), "cell3", "exec"), ns)
        ns["pilot"].now_fn = lambda: FRIDAY                   # before week 3's games
        # every analysis cell; 7d is left out on purpose: it needs Yahoo's real past-week pages
        # (the mock serves the same page for every week). 7e runs without Sleeper: it must say so
        for prefix in ("#@title 3b.", "#@title 4. Alineaci", "#@title 4b.", "#@title 5. Tu rival",
                       "#@title 5b.", "#@title 5c.", "#@title 5d.", "#@title 5e.", "#@title 6. Waivers",
                       "#@title 7e.", "#@title 7f.", "#@title 6c.", "#@title 6d.",
                       "#@title 6e.", "# ===== CELDA 7c", "#@title 7. Evaluar"):
            src = cell(prefix)
            if prefix == "#@title 7. Evaluar":            # the form's fields, as the user fills them
                src = src.replace('DOY = ""', 'DOY = "Rashod Bateman"').replace('RECIBO = ""', 'RECIBO = "Michael Pittman Jr."')
            exec(compile(src, prefix, "exec"), ns)
    out = capsys.readouterr().out
    assert "Semana 3" in out
    assert "Alineación semana 3" in out
    assert "Parches incluidos en el paquete" in out
    assert "Ninguna noticia de pérdida de rol" in out
    assert "Rival FC" in out
    # cells 4, 5, 5b and 5d print the same game forecast (the user saw three different numbers)
    import re
    probs = re.findall(r"Probabilidad de ganar: (\d+%)", out)
    assert len(probs) >= 4 and len(set(probs)) == 1, probs
    assert "Método: proyección de Yahoo" in out                  # no Sleeper here: Yahoo
    assert "Radar de descansos" in out                         # 5e
    assert "La proyección propia necesita Sleeper" in out       # 7e without Sleeper
    assert "¿FUERON BUENAS LAS SUGERENCIAS?" in out              # 7f
    assert "LO QUE APRENDÍ DE LAS SEMANAS 1 A 2" in out         # 7f learns from the finished weeks
    assert "EXAMEN: ¿quién agrega y en qué posición?" in out or "no se puede examinar la predicción" in out
    assert "Waivers semana 3" in out
    assert "Trade: das Rashod Bateman · recibes Michael Pittman Jr." in out
    assert "5) Playoffs (S15–S17)" in out and "Veredicto" in out
    assert "Posición por posición" in out
    assert "CÓMO JUEGA CADA MANAGER" in out   # cell 6c got past the manager profiles
    assert not mock.posts  # default mode "sugerir" never writes
