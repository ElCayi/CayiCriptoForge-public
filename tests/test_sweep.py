"""El barrido sobre el catálogo sintético de test_backtest."""

import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pandas as pd
import pytest

from cayiforge.backtest import judge, store, sweep, trials
from cayiforge.backtest.config import RunConfig
from test_backtest import make_catalog


def sweep_file(path: Path, catalog: str, axes: str) -> Path:
    """Escribe un barrido de Hold en 1h sobre `catalog`, con `axes` en su tabla `[sweep]`."""
    path.write_text(
        'name = "s"\nfamily = "f"\n[data]\ninstrument = "BTCUSDT-PERP.BINANCE"\nbar = "1h"\n'
        f'execution_bar = "1h"\ncatalog = "{catalog}"\nstart = "2026-01-01"\nend = "2026-01-03"\n'
        '[account]\nmargin_mode = "cross"\n'
        '[strategy]\npath = "cayiforge.strategies.hold:Hold"\n'
        f"[sweep]\n{axes}\n"
    )
    return path


AXES = '"strategy.params.exposure" = [1, 2]\n"account.leverage" = [2, 3]'


def closes() -> list[float]:
    """Dos días de cierres horarios que oscilan entre 10 000 y 10 200."""
    return [10_000.0 + 50 * ((i * 7) % 5) for i in range(48)]


def test_a_two_by_two_sweep(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path / "catalog", closes())
    swept = sweep.run(sweep_file(tmp_path / "s.toml", catalog, AXES), tmp_path / "runs")
    assert swept.failed == [] and len(swept.runs) == 4 and swept.family == "f"
    events = trials.read().events
    (plan,) = [e for e in events if e["event"] == "sweep"]
    launches = [e for e in events if e["event"] == "launch"]
    results = [e for e in events if e["event"] == "result"]
    assert len(plan["planned"]) == len(launches) == len(results) == 4
    assert {e["sweep_id"] for e in launches} == {plan["sweep_id"]}
    assert sorted(plan["planned"]) == sorted(e["requested_sha256"] for e in launches)
    assert {(e["config"]["strategy"]["params"]["exposure"], e["config"]["account"]["leverage"])
            for e in launches} == {(1, 2), (1, 3), (2, 2), (2, 3)}  # fmt: skip
    assert [r.name.split("-")[3] for r in swept.runs] == ["000", "001", "002", "003"]
    assert len(store.load_index(tmp_path / "runs")) == 4
    assert events[-1] == events[-1] | {"event": "sweep_end", "sweep_id": plan["sweep_id"],
                                       "status": "ok"}  # fmt: skip


def test_ctrl_c_ends_the_sweep_and_repeating_it_counts_each_trial_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = make_catalog(tmp_path / "catalog", closes())
    path = sweep_file(tmp_path / "s.toml", catalog, AXES)
    first = sweep.run_combination
    calls: list[int] = []

    def ctrl_c_on_the_second(
        cfg: RunConfig, runs_dir: Path, number: int, sweep_id: str, source: Path
    ) -> tuple[bool, str]:
        calls.append(number)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return first(cfg, runs_dir, number, sweep_id, source)

    monkeypatch.setattr(sweep, "run_combination", ctrl_c_on_the_second)
    with pytest.raises(KeyboardInterrupt):
        sweep.run(path, tmp_path / "runs")
    events = trials.read().events
    assert events[-1] == events[-1] | {"event": "sweep_end", "status": "aborted"}
    (family,) = judge.families(trials.read()).values()
    # Las tres que no se lanzaron no las vio nadie: no cuentan.
    assert (family.m, family.planned, family.m_with_pending) == (1, 0, 1)
    monkeypatch.setattr(sweep, "run_combination", first)
    sweep.run(path, tmp_path / "runs")
    (family,) = judge.families(trials.read()).values()
    assert (family.m, family.without_result, family.planned, family.m_with_pending) == (
        4, [], 0, 4,
    )  # fmt: skip


def test_an_invalid_combination_stops_the_sweep_before_any_run(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path / "catalog", closes())
    fast_slow = '"strategy.path" = ["cayiforge.strategies.sma_cross:SmaCross"]\n'
    fast_slow += '"strategy.params.fast" = [5, 20]\n"strategy.params.slow" = [10]'
    with pytest.raises(ValueError, match="fast.*must be less than slow"):
        sweep.run(sweep_file(tmp_path / "s.toml", catalog, fast_slow), tmp_path / "runs")
    with pytest.raises(ValueError, match="leverage 0.5"):
        sweep.run(
            sweep_file(tmp_path / "t.toml", catalog, '"account.leverage" = [1, 0.5]'),
            tmp_path / "runs",
        )
    with pytest.raises(ValueError, match="explicit data.start and data.end"):
        path = sweep_file(tmp_path / "u.toml", catalog, '"account.leverage" = [1]')
        path.write_text(path.read_text().replace('start = "2026-01-01"\n', ""))
        sweep.run(path, tmp_path / "runs")
    with pytest.raises(ValueError, match="do not sweep them"):
        sweep.run(sweep_file(tmp_path / "v.toml", catalog, 'family = ["a", "b"]'), tmp_path)
    for route in ("venue.slippage_bps", "venue", "rules.taker_fee", "rules", "data.execution_bar",
                  "data.max_unwatched_share", "data.catalog"):  # fmt: skip
        with pytest.raises(
            ValueError, match=f"{route}: the simulator assumptions, the Hyperliquid"
        ):
            sweep.run(sweep_file(tmp_path / "x.toml", catalog, f'"{route}" = [1, 2]'), tmp_path)
    for axis in ('"account.leverage" = []', '"data.bar" = "4h"'):
        with pytest.raises(ValueError, match="each axis is a list with its values"):
            sweep.run(sweep_file(tmp_path / "w.toml", catalog, axis), tmp_path)
    assert trials.read().events == []


def test_parallel_jobs_give_the_same_results(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path / "catalog", closes())
    path = sweep_file(tmp_path / "s.toml", catalog, AXES)
    one = sweep.run(path, tmp_path / "runs1", jobs=1)
    two = sweep.run(path, tmp_path / "runs2", jobs=2)
    assert one.failed == two.failed == []
    results = [e for e in trials.read().events if e["event"] == "result"]
    by_key = pd.DataFrame(results).groupby("trial_key")
    assert len(by_key) == 4  # repetir el barrido no añade pruebas
    assert all(g.sr.nunique() == 1 and len(g) == 2 for _, g in by_key)


def test_after_ctrl_c_the_parallel_jobs_launch_nothing_else(tmp_path: Path) -> None:
    # Diez días, para que cada run dure bastante más que lo que tarda en llegar el aviso.
    catalog = make_catalog(tmp_path / "catalog", [10_000.0 + 50 * (i % 5) for i in range(240)])
    axes = '"strategy.params.exposure" = [1, 2, 3, 4]\n"account.leverage" = [2, 3, 4]'
    path = sweep_file(tmp_path / "s.toml", catalog, axes)
    path.write_text(path.read_text().replace('end = "2026-01-03"', 'end = "2026-01-11"'))
    launched_at_ctrl_c: list[int] = []

    def ctrl_c_with_both_processes_in_a_run() -> None:
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            events = [e["event"] for e in trials.read().events]
            if "result" in events and events.count("launch") - events.count("result") == 2:
                launched_at_ctrl_c.append(events.count("launch"))
                # Solo al principal, como `kill -INT <pid>`: los procesos del pool acaban su
                # combinación y es el aviso compartido lo que les impide lanzar la siguiente.
                signal.pthread_kill(threading.main_thread().ident or 0, signal.SIGINT)
                return
            time.sleep(0.01)

    # Un proceso lanzado en segundo plano por un shell hereda SIGINT ignorado.
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    watcher = threading.Thread(target=ctrl_c_with_both_processes_in_a_run)
    watcher.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            sweep.run(path, tmp_path / "runs", jobs=2)
    finally:
        watcher.join()
        signal.signal(signal.SIGINT, previous)
    events = [e["event"] for e in trials.read().events]
    assert [events.count("launch")] == launched_at_ctrl_c
    assert events.count("result") == events.count("launch")  # acabaron las que estaban en marcha
    assert events[-1] == "sweep_end"


def test_a_combination_that_fails_does_not_stop_the_others(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path / "catalog", closes())
    axes = '"data.start" = ["2027-01-01", "2026-01-01"]\n"data.end" = ["2027-02-01"]'
    swept = sweep.run(sweep_file(tmp_path / "s.toml", catalog, axes), tmp_path / "runs")
    assert len(swept.runs) == 1
    (failed,) = swept.failed
    assert "-000-" in failed and "MissingData: no " in failed
    statuses = [e["status"] for e in trials.read().events if e["event"] == "result"]
    assert statuses == ["error", "ok"]


def test_zero_jobs_are_refused_before_recording_anything(tmp_path: Path) -> None:
    path = sweep_file(tmp_path / "s.toml", make_catalog(tmp_path / "catalog", closes()), AXES)
    cmd = [sys.executable, "-m", "cayiforge.backtest", "sweep", str(path), "--jobs", "0"]
    out = subprocess.run(cmd, capture_output=True, text=True)
    assert out.returncode == 2 and "0 is not a positive number" in out.stderr
    with pytest.raises(ValueError, match="jobs = 0: at least 1"):
        sweep.run(path, tmp_path / "runs", jobs=0)
    assert trials.read().events == []


def test_a_sweep_with_other_assumptions_warns_that_it_cannot_be_frozen(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog = make_catalog(tmp_path / "catalog", closes())
    sweep.run(sweep_file(tmp_path / "s.toml", catalog, AXES), tmp_path / "runs")
    err = capsys.readouterr().err
    assert "data.execution_bar = '1h' (default '1m')" in err and "cannot be frozen" in err
    # Y, una vez por barrido y no por combinación, lo que eso le costará a la familia (R-1); lo
    # mismo por no ser el catálogo de verdad (Reg-1).
    costs = "while this result counts, family 'f' cannot be frozen"
    assert err.count(f"(default '1m')): {costs}") == 1
    assert err.count(f"not on the real one ('{trials.real_catalog()}'): {costs}") == 1


def test_a_sweep_in_a_family_with_a_bad_name_launches_nothing(tmp_path: Path) -> None:
    # El nombre se valida al lanzar cada run (trials.record_launch): el plan queda apuntado, y
    # acabado, pero ninguna combinación se lanza ni cuenta.
    path = sweep_file(tmp_path / "s.toml", make_catalog(tmp_path / "catalog", closes()), AXES)
    path.write_text(path.read_text().replace('family = "f"', 'family = "F"'))
    swept = sweep.run(path, tmp_path / "runs")
    assert swept.runs == [] and len(swept.failed) == 4
    assert all("a family name is lowercase letters" in failure for failure in swept.failed)
    assert [e["event"] for e in trials.read().events] == ["sweep", "sweep_end"]
    assert judge.families(trials.read()) == {}


def test_a_sweep_in_a_demo_family_launches_nothing(tmp_path: Path) -> None:
    # Pd-5 = a': en una familia de demostración no hay barridos.
    path = sweep_file(tmp_path / "s.toml", make_catalog(tmp_path / "catalog", closes()), AXES)
    path.write_text(path.read_text().replace('family = "f"', 'family = "panel-demo"'))
    swept = sweep.run(path, tmp_path / "runs")
    assert swept.runs == [] and len(swept.failed) == 4
    assert all("only the configs of configs/demo/" in failure for failure in swept.failed)
    assert all("no sweeps" in failure for failure in swept.failed)
    assert [e["event"] for e in trials.read().events] == ["sweep", "sweep_end"]
    assert judge.families(trials.read()) == {}


def test_a_sweep_on_a_registry_that_lost_its_tail_records_nothing(tmp_path: Path) -> None:
    path = sweep_file(tmp_path / "s.toml", make_catalog(tmp_path / "catalog", closes()), AXES)
    trials.append({"event": "x"})
    (trials.location() / "returns").mkdir()
    (trials.location() / "returns" / "lost.parquet").touch()
    log = (trials.location() / trials.LOG).read_bytes()
    with pytest.raises(RuntimeError, match="lost.parquet has no launch"):
        sweep.run(path, tmp_path / "runs")
    assert (trials.location() / trials.LOG).read_bytes() == log
