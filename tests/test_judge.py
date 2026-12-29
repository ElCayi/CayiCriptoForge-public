"""El juicio de las pruebas de un registro sintético: qué cuenta, el listón y los avisos."""

import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from cayiforge.backtest import hl_rules, judge, selection, trials

DAYS = 400


def launch(
    root: Path,
    run_id: str,
    family: str,
    code: str = "s1",
    requested: str | None = None,
    sweep: str | None = None,
    **params: float,
) -> None:
    """Apunta el lanzamiento de `run_id` en `family`, con el hash de estrategia `code`.

    :param requested: el hash de la config pedida; :param sweep: el barrido que lo lanza.
    """
    config = {"data": {"bar": "4h"}, "strategy": {"params": params}}
    trials.append(
        {"event": "launch", "run_id": run_id, "family": family, "strategy_sha256": code,
         "config": config, "requested_sha256": requested, "sweep_id": sweep},
        root,
    )  # fmt: skip


def result(
    root: Path,
    run_id: str,
    key: str,
    sr: float | None,
    status: str = "ok",
    data: str = "d",
    assumptions: str = "a",
    data_field: str = "data_read_sha256",
    simulator: str | None = None,
    limits_skipped: int | None = 0,
    **rules: float,
) -> None:
    """Apunta un resultado de la prueba `key` con Sharpe diario `sr` y sus rentabilidades.

    Las rentabilidades son ruido al azar (la semilla sale del `run_id`): solo sirven para N^.
    Con el simulador de ahora salvo que se dé otro; sin `limits_skipped`, como los de antes de
    esa cifra. Con las reglas de Hyperliquid de hoy, y los valores de `rules` sobre ellas.
    """
    counted = {} if limits_skipped is None else {"limits_skipped": limits_skipped}
    counted |= {"rules": hl_rules.current() | rules}
    rng = np.random.default_rng(abs(hash(run_id)) % 2**32)
    daily = pd.Series(
        rng.normal(0.001, 0.02, DAYS), index=pd.date_range("2024-01-01", periods=DAYS, tz="UTC")
    )
    trials.append(
        {"event": "result", "run_id": run_id, "status": status, "trial_key": key, "sr": sr,
         "sharpe": None if sr is None else sr * judge.ANNUAL, "t": DAYS, "skew": -0.5,
         "kurtosis": 6.0, "psr": None, "total_return": 0.1, data_field: data,
         "assumptions_sha256": assumptions,
         "simulator_sha256": simulator or trials.loaded_simulator_sha256(), **counted,
         "returns": trials.write_returns(run_id, daily, root)},
        root,
    )  # fmt: skip


def test_what_counts_and_the_bar(tmp_path: Path) -> None:
    for i, sr in enumerate([0.02, 0.05, 0.08, 0.11]):
        launch(tmp_path, f"r{i}", "grid", levels=10 + i)
        result(tmp_path, f"r{i}", f"k{i}", sr)
    # Repetir k0 no suma y su último resultado sustituye al anterior.
    launch(tmp_path, "r0b", "grid", levels=10)
    result(tmp_path, "r0b", "k0", 0.03)
    launch(tmp_path, "liq", "grid", levels=99)  # liquidada: cuenta
    result(tmp_path, "liq", "k4", -0.01, status="liquidated")
    launch(tmp_path, "bad", "grid", levels=5)  # error: no cuenta
    trials.append({"event": "result", "run_id": "bad", "status": "error", "error": "x"}, tmp_path)
    launch(tmp_path, "lost", "grid", levels=6)  # sin resultado: no cuenta
    launch(tmp_path, "s0", "sma", code="s2")  # otra familia
    result(tmp_path, "s0", "q0", 0.04)
    launch(tmp_path, "s1", "sma", code="s1")  # la misma prueba que k1, en otra familia
    result(tmp_path, "s1", "k1", 0.05)

    fams = judge.families(trials.read(tmp_path), tmp_path)
    grid = fams["grid"]
    assert grid.m == 5 and grid.m_all == 6  # k1 cuenta una vez en el total
    assert (grid.without_result, grid.failed) == (["lost"], 1)
    by_key = {t.key: t for t in grid.trials}
    assert by_key["k0"].result["run_id"] == "r0b"
    srs = [0.03, 0.05, 0.08, 0.11, -0.01]
    assert grid.var == pytest.approx(np.var(srs, ddof=1))
    assert grid.sr0 == pytest.approx(selection.expected_max_sr(5, grid.var))
    best = grid.trials[0]
    assert best.key == "k3"  # ordenadas por Sharpe
    assert best.dsr == pytest.approx(selection.dsr(0.11, DAYS, -0.5, 6.0, 5, grid.var))
    assert best.break_n == selection.break_n(0.11, DAYS, -0.5, 6.0, grid.var)
    assert best.min_days == pytest.approx(selection.min_track_record(0.11, -0.5, 6.0, grid.sr0))
    sma = fams["sma"]
    assert sma.m == 2 and sma.effective_n is not None
    assert sma.warnings == [
        f"only 2 trials (N^ {sma.effective_n:.1f}): the variance across trials is unreliable"
    ]
    text = judge.render(grid)
    assert "M = 5 trials (all BTC perp: 6)" in text
    assert judge.dsr_text(best.dsr) in text and "levels=13" in text
    assert "in progress (or dead): 1 launched without result, 0 planned" in text
    assert "freeze counts them: M = 6" in text and "error or aborted: 1 (they do not" in text
    assert "without result: lost" in text


def test_effective_n_only_when_well_conditioned(tmp_path: Path) -> None:
    launch(tmp_path, "r0", "f", levels=0)
    result(tmp_path, "r0", "k0", 0.0)
    assert "N^ = —" in judge.render(judge.families(trials.read(tmp_path), tmp_path)["f"])
    for i in range(1, 3):
        launch(tmp_path, f"r{i}", "f", levels=i)
        result(tmp_path, f"r{i}", f"k{i}", 0.01 * i)
    fam = judge.families(trials.read(tmp_path), tmp_path)["f"]
    # 400 días comunes ≥ 3·2/2; independientes, N^ ≈ M.
    assert fam.effective_n == pytest.approx(3, abs=0.3)
    assert fam.m == 3  # el listón sigue con M
    assert fam.sr0 == selection.expected_max_sr(3, fam.var)
    for i in range(3, 30):  # 30 pruebas piden 435 días comunes: no se calcula
        launch(tmp_path, f"r{i}", "f", levels=i)
        result(tmp_path, f"r{i}", f"k{i}", 0.001 * i)
    fam = judge.families(trials.read(tmp_path), tmp_path)["f"]
    assert fam.effective_n is None
    assert "N^ = not computable (400 common days, fewer than M(M-1)/2 = 435)" in judge.render(fam)


def test_effective_n_says_why_it_is_missing(tmp_path: Path) -> None:
    for i in range(3):
        launch(tmp_path, f"r{i}", "f", levels=i)
        result(tmp_path, f"r{i}", f"k{i}", 0.01 * i)
    (tmp_path / "returns" / "r1.parquet").unlink()
    fam = judge.families(trials.read(tmp_path), tmp_path)["f"]
    assert "N^ = not computable (returns of 1 trials are missing)" in judge.render(fam)
    flat = pd.Series(0.0, index=pd.date_range("2024-01-01", periods=DAYS, tz="UTC"))
    trials.write_returns("r1", flat, tmp_path)  # nunca operó: sin volatilidad
    fam = judge.families(trials.read(tmp_path), tmp_path)["f"]
    assert "N^ = not computable (a trial without volatility)" in judge.render(fam)


def test_warnings_for_new_families_copying_a_strategy_and_changed_data(tmp_path: Path) -> None:
    launch(tmp_path, "a", "grid", code="same")
    result(tmp_path, "a", "k", 0.05, data="d1")
    launch(tmp_path, "b", "grid", code="same")
    result(tmp_path, "b", "k", 0.05, data="d2")  # la misma prueba, sobre otros datos
    launch(tmp_path, "c", "grid2", code="same")
    launch(tmp_path, "d", "grid2", code="same")
    result(tmp_path, "d", "k", 0.05, data="d3")  # en grid2, con unos solos datos: no avisa
    # La huella de los archivos, de antes de Ef-7a, no se compara con la del tramo leído.
    result(tmp_path, "d", "k", 0.05, data="files", data_field="data_sha256")
    fams = judge.families(trials.read(tmp_path), tmp_path)
    assert "1 trials gave results on different data (re-ingested?): the latest wins" in (
        fams["grid"].warnings
    )
    assert "started with the same strategy code as family 'grid'" in fams["grid2"].warnings
    assert not any("same strategy" in w for w in fams["grid"].warnings)
    assert not any("different data" in w for w in fams["grid2"].warnings)


def test_a_trial_repeated_under_other_assumptions_is_warned(tmp_path: Path) -> None:
    launch(tmp_path, "a", "f")
    result(tmp_path, "a", "k", 0.05)
    launch(tmp_path, "b", "f")
    result(tmp_path, "b", "k", 0.09, assumptions="no fees")  # sustituye a la anterior
    fam = judge.families(trials.read(tmp_path), tmp_path)["f"]
    (only,) = fam.trials
    assert only.result["run_id"] == "b"
    warning = "1 trials gave results under different simulator assumptions (fees, slippage, "
    assert warning + "execution bars...): the latest wins" in fam.warnings


def test_trials_that_set_the_bar_with_another_simulator_or_skipped_limits_are_warned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Reg-1: `freeze` solo exige el simulador de ahora y las límites llenas a
    # la candidata, pero el listón sale de todas. De las demás, solo avisos de la familia.
    for i in range(5):
        launch(tmp_path, f"r{i}", "f", levels=i)
    result(tmp_path, "r0", "k0", 0.01)
    result(tmp_path, "r1", "k1", 0.02, simulator="old")
    result(tmp_path, "r2", "k2", 0.03, simulator="older", limits_skipped=3)
    result(tmp_path, "r3", "k3", 0.04, limits_skipped=None)  # de antes de la cifra
    result(tmp_path, "r4", "k4", 0.05, limits_skipped=1)

    def warnings(simulator: str | None = None) -> list[str]:
        family = judge.families(trials.read(tmp_path), tmp_path, simulator)["f"]
        text = judge.render(family)
        assert all(f"  warning: {w}" in text for w in family.warnings)  # lo dice `trials`
        return family.warnings

    stale = "result of another simulator than the current one in {} of 5 trials: the bar comes "
    assert warnings() == [
        stale.format(2) + "from them too",
        "crossed limits left unfilled in 2 of 5 trials (limits_skipped): their figures are not "
        "the exchange's, and the bar comes from them too",
        "no count of crossed limits left unfilled in 1 of 5 trials (limits_skipped, newer than "
        "their results): the bar comes from them too",
    ]
    # El simulador de ahora es el que se le dé (el panel y `freeze`, el del disco); si no, el
    # que cargó el proceso.
    assert warnings("old")[0] == stale.format(4) + "from them too"
    # Repetidas con el simulador de ahora y sin límites saltadas, su último resultado no avisa.
    for i in range(1, 5):
        launch(tmp_path, f"again{i}", "f", levels=i)
        result(tmp_path, f"again{i}", f"k{i}", 0.01 * i)
    assert warnings() == []
    # En una familia de demostración no hay listón que valga: sin estos avisos.
    launch(tmp_path, "d0", "panel-demo")
    result(tmp_path, "d0", "q0", 0.01, simulator="old", limits_skipped=2)
    demo = judge.families(trials.read(tmp_path), tmp_path)["panel-demo"]
    assert demo.warnings == ["only 1 trials: the variance across trials is unreliable"]
    # Sin ninguna prueba con resultado no se lee el simulador: no hay con qué compararlo.
    monkeypatch.setattr(trials, "loaded_simulator_sha256", lambda: pytest.fail("it was read"))
    empty = tmp_path / "empty"
    launch(empty, "x", "g")
    assert judge.families(trials.read(empty), empty)["g"].warnings == [
        "only 0 trials: the variance across trials is unreliable"
    ]


def test_the_trials_with_other_hyperliquid_rules_than_todays_are_warned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fam-1 = b: con reglas más duras que las de hoy, de una fila de la tabla,
    # una prueba sigue fijando el listón, con este aviso; con unas más baratas o de ninguna fila
    # (escritas a mano; revisor de la tanda B, M-1), además, `freeze` pide repetirla.
    today = hl_rules.current()
    past = [
        today | {"since": "2024-01-01", "taker_fee": 0.0005},
        today | {"since": "2024-06-01", "taker_fee": 0.001, "maker_fee": 0.0005},
        today | {"since": "2024-09-01", "taker_fee": 0.0004},
    ]
    for i in range(6):
        launch(tmp_path, f"r{i}", "f", levels=i)
    result(tmp_path, "r0", "k0", 0.01)
    result(tmp_path, "r1", "k1", 0.02, taker_fee=0.0005)
    result(tmp_path, "r2", "k2", 0.03, taker_fee=0.001, maker_fee=0.0005)
    result(tmp_path, "r3", "k3", 0.04, taker_fee=0.0004)
    result(tmp_path, "r4", "k4", 0.05, taker_fee=0.0045)  # escrita a mano: más dura, sin fila
    result(tmp_path, "r5", "k5", 0.06)

    def warnings(table: list[dict] | None = None) -> list[str]:
        return judge.families(trials.read(tmp_path), tmp_path, table=table)["f"].warnings

    unlisted = (
        "Hyperliquid rules of no row of hl_rules.toml in {} of 6 trials: to freeze, run them "
        "again with today's"
    )
    cheaper = "Hyperliquid rules cheaper than today's in {} of 6 trials: to freeze, run them again"
    harder = "Hyperliquid rules harder than today's in {} of 6 trials: the bar comes from them too"
    table = [*past, today]
    assert warnings(table) == [
        unlisted.format(1), cheaper.format(1) + " with today's", harder.format(2)
    ]  # fmt: skip
    # Con la tabla de verdad, solo con la fila de hoy, ninguna de las de antes es de una fila.
    assert warnings() == [unlisted.format(4)]
    # Las de hoy son las de la tabla que se le dé (el panel y `freeze`, las de la suya). Si
    # Hyperliquid sube el taker a 0.0005, lo simulado con 0.00045 pasa a ser más barato.
    risen = today | {"since": "2026-12-01", "taker_fee": 0.0005}
    assert warnings([*table, risen]) == [
        unlisted.format(1), cheaper.format(3) + " with today's", harder.format(1)
    ]  # fmt: skip

    # En una familia de demostración no hay listón que valga: sin estos avisos.
    launch(tmp_path, "d0", "panel-demo")
    result(tmp_path, "d0", "q0", 0.01, taker_fee=0.0)
    demo = judge.families(trials.read(tmp_path), tmp_path, table=[*table, risen])["panel-demo"]
    assert demo.warnings == ["only 1 trials: the variance across trials is unreliable"]

    # Si la tabla no se puede leer, se dice, y las reglas quedan sin comparar.
    def broken(path: Path | None = None) -> list[dict]:
        raise ValueError("row 1: it lacks maker_fee")

    monkeypatch.setattr(hl_rules, "rows", broken)
    assert warnings() == [
        "the Hyperliquid rules of the trials were not compared with today's: row 1: it lacks "
        "maker_fee"
    ]


def test_the_dsr_shown_never_contradicts_the_verdict() -> None:
    # Redondeado, un DSR de 0.9496 se leía "0.950 … below the 0.95 bar". Truncado hacia abajo,
    # lo que se lee nunca es más de lo que hay, cerca del listón o lejos.
    bar = selection.DSR_THRESHOLD
    shown = {
        0.9496: "0.949", 0.94999999: "0.949", 0.9499999999999998: "0.949", 0.95: "0.950",
        0.9504: "0.950", 0.951: "0.951", 0.9996: "0.999", 1.0: "1.000", 0.0004: "0.000",
        0.0005: "0.000", 0.0: "0.000", 0.1 + 0.2: "0.300",
    }  # fmt: skip
    assert {x: judge.dsr_text(x) for x in shown} == shown
    assert judge.dsr_text(None) == "—" and judge.dsr_text(np.float64(0.9496)) == "0.949"
    # Vale porque el listón no tiene más decimales que la cifra: si no, truncada podría leerse
    # por debajo de un listón que sí pasa.
    assert float(judge.dsr_text(bar)) == bar
    rng = np.random.default_rng(0)
    near = np.concatenate([bar + rng.uniform(-2e-3, 2e-3, 2000), rng.uniform(0, 1, 2000)])
    for x in map(float, near):
        read = float(judge.dsr_text(x))
        assert (read >= bar) == (x >= bar) and x - 10**-judge.DSR_DECIMALS < read <= x
    # En la tabla de `trials`, la cifra y el veredicto, juntos.
    result = {"run_id": "r", "status": "ok", "sr": 0.1, "sharpe": 1.9, "psr": 0.99, "t": 400,
              "skew": 0.0, "kurtosis": 3.0, "total_return": 0.1}  # fmt: skip
    launch = {"config": {"data": {"bar": "4h"}, "strategy": {"params": {}}}}
    row = judge.row(judge.Trial("k", "f", launch, result, dsr=0.9496))
    assert (row["dsr"], row["pass"]) == ("0.949", "no")
    row = judge.row(judge.Trial("k", "f", launch, result, dsr=0.95))
    assert (row["dsr"], row["pass"]) == ("0.950", "yes")


def test_a_trial_without_sharpe_counts_but_has_no_dsr(tmp_path: Path) -> None:
    launch(tmp_path, "a", "f")
    result(tmp_path, "a", "k", None)  # nunca operó: sin volatilidad
    launch(tmp_path, "b", "f")
    result(tmp_path, "b", "j", 0.15)
    fam = judge.families(trials.read(tmp_path), tmp_path)["f"]
    assert fam.m == 2 and fam.var == 0.0
    assert [t.key for t in fam.trials] == ["j", "k"]  # la que no tiene Sharpe, al final
    warning = "1 trials with a Sharpe: the variance across trials is 0, so the DSR is not deflated"
    assert warning in fam.warnings
    flat = next(t for t in fam.trials if t.key == "k")
    assert flat.dsr is None and judge.break_text(flat) == "—"
    assert judge.break_text(next(t for t in fam.trials if t.key == "j")) == "∞"
    assert not math.isnan(fam.sr0)


def test_trials_in_progress_count_at_freeze(tmp_path: Path) -> None:
    launch(tmp_path, "a", "f")
    result(tmp_path, "a", "k", 0.05)
    plan = {"event": "sweep", "sweep_id": "s", "family": "f", "planned": ["p1", "p2", "p2"]}
    trials.append(plan, tmp_path)
    running = {"event": "launch", "run_id": "b", "family": "f", "sweep_id": "s",
               "requested_sha256": "p2", "strategy_sha256": "s1", "config": {}}  # fmt: skip
    trials.append(running, tmp_path)
    fam = judge.families(trials.read(tmp_path), tmp_path)["f"]
    # "b" sigue en marcha, y faltan por lanzar "p1" y un "p2".
    assert (fam.m, fam.without_result, fam.planned, fam.m_with_pending) == (1, ["b"], 2, 4)
    assert "M = 4" in judge.render(fam)


def test_repeating_a_trial_or_ending_its_sweep_stops_counting_it_in_progress(
    tmp_path: Path,
) -> None:
    def plan(sweep: str, *planned: str) -> None:
        trials.append({"event": "sweep", "sweep_id": sweep, "family": "f", "planned": planned},
                      tmp_path)  # fmt: skip

    plan("s", "p1", "p2", "p3")
    launch(tmp_path, "a", "f", requested="p1", sweep="s")
    result(tmp_path, "a", "k1", 0.05)
    launch(tmp_path, "dead", "f", requested="p2", sweep="s")  # kill -9: ni resultado ni fin
    fam = judge.families(trials.read(tmp_path), tmp_path)["f"]
    assert (fam.m, fam.without_result, fam.planned) == (1, ["dead"], 1)
    # Repetido entero en otro barrido, o suelto: cada combinación cuenta una vez.
    plan("t", "p1", "p2")
    for i, requested in enumerate(["p1", "p2"]):
        launch(tmp_path, f"t{i}", "f", requested=requested, sweep="t")
        result(tmp_path, f"t{i}", f"k{i + 1}", 0.05)
    trials.append({"event": "sweep_end", "sweep_id": "t", "status": "ok"}, tmp_path)
    launch(tmp_path, "solo", "f", requested="p3")
    result(tmp_path, "solo", "k3", 0.07)
    fam = judge.families(trials.read(tmp_path), tmp_path)["f"]
    assert (fam.m, fam.without_result, fam.planned, fam.m_with_pending) == (3, [], 0, 3)
    # Uno interrumpido (Ctrl-C) apunta su fin: lo que no lanzó deja de contar. Lo lanzado antes
    # de su barrido no descuenta nada.
    plan("u", "p1", "p4", "p5")
    launch(tmp_path, "u0", "f", requested="p4", sweep="u")
    fam = judge.families(trials.read(tmp_path), tmp_path)["f"]
    assert (fam.without_result, fam.planned) == (["u0"], 2)
    trials.append({"event": "sweep_end", "sweep_id": "u", "status": "aborted"}, tmp_path)
    fam = judge.families(trials.read(tmp_path), tmp_path)["f"]
    assert (fam.without_result, fam.planned, fam.m_with_pending) == (["u0"], 0, 4)


def test_a_result_without_a_data_hash_is_judged(tmp_path: Path) -> None:
    # Solo un registro escrito a mano no trae ninguna de las dos huellas.
    launch(tmp_path, "a", "grid")
    result(tmp_path, "a", "k", 0.05, data_field="other")
    assert judge.families(trials.read(tmp_path), tmp_path)["grid"].m == 1


def paper_launch(root: Path, run_id: str, family: str) -> None:
    """Apunta el lanzamiento de un papel (backtest/paper.py): un `launch` con la marca `paper`."""
    trials.append(
        {"event": "launch", "run_id": run_id, "family": family, "strategy_sha256": "s1",
         "config": {"data": {"bar": "1m"}, "strategy": {"params": {}}},
         "requested_sha256": f"p-{run_id}", "sweep_id": None, "paper": {"days": 30}},
        root,
    )  # fmt: skip


def test_papers_count_in_m_from_their_launch_and_never_in_v_nor_n_hat(tmp_path: Path) -> None:
    # Cayi, Pap-2 = b: sin pasada, parado o muerto, cuenta en M desde que se lanza; nunca en V
    # ni en N^, ni en los mínimos ni en las filas, ni como "without result" (Pf-2 = a: no hay
    # `result` de papel).
    for i, sr in enumerate([0.02, 0.05, 0.08]):
        launch(tmp_path, f"r{i}", "grid", levels=10 + i)
        result(tmp_path, f"r{i}", f"k{i}", sr)
    launch(tmp_path, "pending", "grid", levels=99)  # una prueba en curso, para comparar
    before = judge.families(trials.read(tmp_path), tmp_path)["grid"]
    paper_launch(tmp_path, "p-quiet", "grid")  # sin ninguna pasada
    paper_launch(tmp_path, "p-stopped", "grid")
    trials.append({"event": "paper_stop", "run_id": "p-stopped", "reason": "by_hand",
                   "text": "x", "end": "2026-12-19T00:00:00+00:00"}, tmp_path)  # fmt: skip
    paper_launch(tmp_path, "p-dead", "grid")
    trials.append({"event": "paper_stop", "run_id": "p-dead", "reason": "strategy_changed",
                   "text": "x", "end": "2026-12-19T00:00:00+00:00"}, tmp_path)  # fmt: skip
    paper_launch(tmp_path, "p-other", "sma")  # una familia solo con un papel
    judged = judge.families(trials.read(tmp_path), tmp_path)
    after = judged["grid"]
    assert after.papers == ["p-quiet", "p-stopped", "p-dead"]
    assert after.m == before.m + 3 == 6 and len(after.trials) == 3
    assert after.m_with_pending == before.m_with_pending + 3 == 7
    assert after.without_result == before.without_result == ["pending"]
    assert after.var == before.var and after.effective_n == before.effective_n
    assert after.m_all == before.m_all + 4
    # El listón y el DSR de cada prueba, con la M que cuenta sus papeles.
    assert after.sr0 == selection.expected_max_sr(6, after.var) > before.sr0
    top = after.trials[0]
    r = top.result
    assert top.dsr == selection.dsr(r["sr"], r["t"], r["skew"], r["kurtosis"], 6, after.var)
    assert judged["sma"].m == 1 and judged["sma"].trials == [] and judged["sma"].var == 0.0
    # Ni en V ni en los avisos de mínimos de pruebas: siguen siendo 3 pruebas.
    assert "only 3 trials" in " ".join(after.warnings)
    text = judge.render(after)
    assert "M = 6 (3 trials + 3 papers)" in text
    assert "papers: p-quiet, p-stopped, p-dead (they count in M from their launch" in text
    assert "launched without result" in text and "1 launched without result" in text


def test_nothing_reads_a_paper_as_a_result(tmp_path: Path) -> None:
    paper_launch(tmp_path, "p", "grid")
    registry = trials.read(tmp_path)
    assert not [e for e in registry.events if e["event"] == "result"]
    pending, planned = judge.in_progress(registry)
    assert pending == {} and not planned
    assert trials.unrepeated_failures(registry) == {}
    assert trials.missing_returns(registry, tmp_path) is None
