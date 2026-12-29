"""Un `alarm_replay` en el registro de pruebas no cambia ningún juicio: judge, freeze y la vista.

Con los runs de juguete y las TSA de prueba de test_freeze, en el registro de los tests.
"""

import json
import shutil
from pathlib import Path

import pytest
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.alarms import lab
from cayiforge.backtest import freeze, judge, runner, store, trials
from cayiforge.panel import trialsview
from test_alarms import closes_bars, price
from test_alarms_lab import CLOSES, END, START

# Los fixtures de test_freeze: el repo donde congelar y las TSA de prueba (autouse).
from test_freeze import freeze_in, local_tsa, repo, rising, slow, stamps_locally  # noqa: F401

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("openssl") is None, reason="sin git u openssl"
)


def test_an_alarm_replay_changes_no_judgement_view_or_freeze(
    tmp_path: Path,
    repo: Path,  # noqa: F811
) -> None:
    alarms = tmp_path / "alarm-catalog"
    ParquetDataCatalog(str(alarms)).write_data(closes_bars(CLOSES))
    runner.run(slow(tmp_path / "catalog"))
    lab.record_replay([price()], START, END, alarms)  # en medio de la cadena
    best = runner.run(rising(tmp_path / "catalog"))
    root = trials.location()
    log = trials.read(root)
    assert [e["event"] for e in log.events].count(lab.EVENT) == 1 and log.problems == []
    assert log.events[-1]["event"] == "result"
    # judge, lo que está en curso y las demos, como si no estuviera.
    clean = trials.Registry(
        events=[e for e in log.events if e["event"] != lab.EVENT], returns=log.returns
    )
    assert judge.families(log, root) == judge.families(clean, root)
    assert judge.in_progress(log) == judge.in_progress(clean)

    def demos(events: list[dict]) -> freeze.Demos:
        return freeze.demo_launches(events, runs=root / "runs", repo=store.REPO, registry=root)

    assert demos(log.events) == demos(clean.events)
    # La vista de pruebas, igual tras otra repetición al final.
    before = trialsview.view(tmp_path, registry=root)
    assert [(f["name"], f["m"]) for f in before["families"]] == [("test", 2)]
    lab.record_replay([price()], START, END, alarms)
    assert trialsview.view(tmp_path, registry=root) == before
    # Y freeze congela con la misma M y el mismo DSR, y pasa sus comprobaciones.
    frozen = json.loads(freeze_in(repo, best.run_id, "rise").read_text())
    (family,) = judge.families(clean, root).values()
    trial = next(t for t in family.trials if t.result["run_id"] == best.run_id)
    assert frozen["family"]["m"] == frozen["family"]["m_with_pending"] == family.m == 2
    assert frozen["trial"]["dsr"] == pytest.approx(trial.dsr)
    assert trials.read(root).events[-1]["event"] == "freeze"
