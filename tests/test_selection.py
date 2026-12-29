"""PSR, DSR y compañía contra los ejemplos de los papers de Bailey y López de Prado.

"The Sharpe Ratio Efficient Frontier" (2012) y "The Deflated Sharpe Ratio" (2014): sus cifras
vienen redondeadas a 3 o 4 decimales, y la tolerancia es la de ese redondeo.
"""

import math

import numpy as np
import pandas as pd
import pytest

from cayiforge.backtest import selection

# El ejemplo del paper de 2014: Sharpe anual 2,5 en 5 años de 250 días, tras 100 pruebas cuyos
# Sharpe anuales tienen varianza 1/2. Todo pasado a días.
DAYS = 250
SR = 2.5 / math.sqrt(DAYS)
VAR = 0.5 / DAYS
T = 5 * DAYS


def test_expected_max_sharpe_of_the_paper() -> None:
    assert selection.expected_max_sr(100, VAR) == pytest.approx(0.1132, abs=5e-5)


def test_one_trial_sets_no_bar() -> None:
    assert selection.expected_max_sr(1, VAR) == 0.0
    assert selection.dsr(SR, T, 0, 3, 1, VAR) == selection.psr(SR, T, 0, 3)


@pytest.mark.parametrize(
    "n, skew, kurtosis, expected",
    [(100, -3, 10, 0.9004), (46, -3, 10, 0.9505), (88, 0, 3, 0.9505)],
)
def test_deflated_sharpe_of_the_paper(
    n: int, skew: float, kurtosis: float, expected: float
) -> None:
    assert selection.dsr(SR, T, skew, kurtosis, n, VAR) == pytest.approx(expected, abs=5e-5)


def test_the_break_n_of_the_paper() -> None:
    # Exhibit 2: con esos momentos, el DSR pasa de 0,95 hasta 46 pruebas; si fuera normal, 88.
    assert selection.break_n(SR, T, -3, 10, VAR) == 46
    assert selection.break_n(SR, T, 0, 3, VAR) == 88


def test_the_break_n_at_the_edges() -> None:
    assert selection.break_n(0.0, T, 0, 3, VAR) == 0  # ni sola pasa
    assert selection.break_n(SR, T, 0, 3, 0.0) is None  # sin varianza, ningún N la hunde


@pytest.mark.parametrize(
    "months, skew, kurtosis, expected",
    [(24, 0, 3, 0.982), (24, -2.448, 10.164, 0.913), (36, -2.448, 10.164, 0.953)],
)
def test_probabilistic_sharpe_of_the_2012_paper(
    months: int, skew: float, kurtosis: float, expected: float
) -> None:
    # El paper trunca (0,95351 sale 0,953). Con √T en vez de √(T − 1), 24 meses darían 0,9836 y
    # 0,9179: la tolerancia los separa.
    assert selection.psr(0.458, months, skew, kurtosis) == pytest.approx(expected, abs=1e-3)


def test_min_track_record_of_the_2012_paper() -> None:
    # Sharpe anual 2 frente a 1, diario y normal: 2,73 años de 252 días.
    days = selection.min_track_record(2 / math.sqrt(252), 0, 3, 1 / math.sqrt(252))
    assert days is not None and days / 252 == pytest.approx(2.73, abs=5e-3)
    # A mano: 1 + (1 + (3 − 1)/4)·(Z⁻¹(0,95)/1)² = 1 + 1,5·1,64485².
    assert selection.min_track_record(1.0, 0, 3, 0.0) == pytest.approx(5.0583, abs=1e-4)
    assert selection.min_track_record(0.01, 0, 3, 0.02) is None


def test_a_radicand_that_is_not_positive_gives_no_psr() -> None:
    assert selection.psr(1.0, 100, 2.0, 1.0) is None  # 1 − 2 + 0 < 0
    assert selection.psr(0.1, 1, 0, 3) is None


def test_moments_use_raw_kurtosis() -> None:
    r = np.random.default_rng(0).normal(0.001, 0.02, 200_000)
    m = selection.daily_moments(r)
    assert m is not None and m.t == len(r)
    assert m.kurtosis == pytest.approx(3, abs=0.05)  # cruda: 3 en una normal, no 0
    assert m.skew == pytest.approx(0, abs=0.02)
    assert m.sr == pytest.approx(0.05, abs=0.01)
    assert selection.daily_moments([0.01, 0.01, 0.01]) is None  # sin volatilidad


def test_moments_of_a_skewed_sample() -> None:
    # Una exponencial tiene asimetría 2 y curtosis cruda 9.
    m = selection.daily_moments(np.random.default_rng(2).exponential(size=1_000_000))
    assert m is not None
    assert (m.skew, m.kurtosis) == (pytest.approx(2, abs=0.05), pytest.approx(9, abs=0.3))


def test_moments_are_population_moments() -> None:
    m = selection.daily_moments([1.0, -1.0, 1.0, -1.0, 2.0])
    r = np.array([1.0, -1.0, 1.0, -1.0, 2.0])
    assert m is not None and m.sr == pytest.approx(r.mean() / r.std(ddof=0))


def test_effective_n_by_average_correlation() -> None:
    rng = np.random.default_rng(1)
    base = rng.normal(size=500)
    same = pd.DataFrame({"a": base, "b": base, "c": base})
    assert selection.effective_n(same) == pytest.approx(1)
    apart = pd.DataFrame(rng.normal(size=(5000, 4)))
    assert selection.effective_n(apart) == pytest.approx(4, abs=0.1)
    # El paper la da por mal condicionada con menos fechas que M·(M − 1)/2.
    assert selection.effective_n(pd.DataFrame(rng.normal(size=(5, 4)))) is None
    assert selection.effective_n(same[["a"]]) is None
