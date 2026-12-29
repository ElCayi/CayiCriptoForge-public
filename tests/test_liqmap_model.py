"""Tests del modelo del mapa de liquidaciones, con datos sintéticos (sin red ni archivos)."""

import numpy as np
import pandas as pd
import pytest

from cayiforge.liqmap import model
from cayiforge.liqmap.model import Params

T0 = pd.Timestamp("2024-08-01", tz="UTC")


def flat_mark(start: pd.Timestamp, minutes: int, price: float = 50_000.0) -> pd.DataFrame:
    idx = pd.date_range(start, periods=minutes, freq="1min", name="open_time")
    return pd.DataFrame(
        {"open": price, "high": price, "low": price, "close": price}, index=idx, dtype=float
    )


def metrics_of(values: list[float], start: pd.Timestamp = T0) -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(values), freq="5min", name="time")
    return pd.DataFrame({"oi": values}, index=idx, dtype=float)


def random_inputs(seed: int, days: int = 3) -> tuple[pd.DataFrame, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    n = days * 288
    oi = 1000 + np.cumsum(rng.normal(0, 5, n))
    minutes = n * 5
    close = 50_000 * np.exp(np.cumsum(rng.normal(0, 0.0015, minutes)))
    spread = np.abs(rng.normal(0, 0.001, minutes)) * close
    idx = pd.date_range(T0 - pd.Timedelta("5min"), periods=minutes, freq="1min", name="open_time")
    mark = pd.DataFrame(
        {"open": close, "high": close + spread, "low": close - spread, "close": close}, index=idx
    )
    return metrics_of(list(oi)), mark


def test_new_open_interest_opens_a_long_and_a_short_per_leverage() -> None:
    p = Params()
    mark = flat_mark(T0 - pd.Timedelta("5min"), 30)
    metrics = metrics_of([100.0, 110.0])  # +10 en el segundo paso
    at = pd.DatetimeIndex([T0 + pd.Timedelta("10min")])
    longs, shorts = model.simulate(metrics, mark, at, p)
    liq_long, liq_short = model.liquidation_prices(np.array([50_000.0]), p)
    assert longs.sum() == pytest.approx(10.0) and shorts.sum() == pytest.approx(10.0)
    for price in liq_long[0]:
        assert longs[0, model.bucket_of(price, p)] == pytest.approx(2.5)
    for price in liq_short[0]:
        assert shorts[0, model.bucket_of(price, p)] == pytest.approx(2.5)
    # Largos por debajo del precio y cortos por encima.
    c = model.centers(p)
    assert c[longs[0] > 0].max() < 50_000 < c[shorts[0] > 0].min()


def test_the_delay_hides_the_last_five_minutes() -> None:
    mark = flat_mark(T0 - pd.Timedelta("5min"), 30)
    metrics = metrics_of([100.0, 110.0])
    at = pd.DatetimeIndex([T0 + pd.Timedelta("5min"), T0 + pd.Timedelta("10min")])
    longs, _ = model.simulate(metrics, mark, at)
    assert longs[0].sum() == 0.0 and longs[1].sum() == pytest.approx(10.0)


def test_a_level_is_erased_when_the_mark_reaches_it() -> None:
    p = Params()
    mark = flat_mark(T0 - pd.Timedelta("5min"), 60)
    liq_long, _ = model.liquidation_prices(np.array([50_000.0]), p)
    at_100x = liq_long[0, -1]  # el largo de 100x, a ~0,6 %
    dip = T0 + pd.Timedelta("20min")
    mark.loc[dip, "low"] = at_100x * 0.999
    metrics = metrics_of([100.0, 110.0, 110.0, 110.0, 110.0, 110.0, 110.0, 110.0])
    at = pd.DatetimeIndex([dip, dip + pd.Timedelta("15min")])
    longs, shorts = model.simulate(metrics, mark, at, p)
    assert longs[0].sum() == pytest.approx(10.0)
    assert longs[1].sum() == pytest.approx(7.5)  # el de 100x ya no está
    assert longs[1, model.bucket_of(at_100x, p)] == 0.0
    assert shorts[1].sum() == pytest.approx(10.0)


def test_falling_open_interest_shrinks_every_level_in_proportion() -> None:
    mark = flat_mark(T0 - pd.Timedelta("5min"), 30)
    metrics = metrics_of([100.0, 110.0, 55.0])
    at = pd.DatetimeIndex([T0 + pd.Timedelta("15min")])
    longs, shorts = model.simulate(metrics, mark, at)
    assert longs.sum() == pytest.approx(5.0) and shorts.sum() == pytest.approx(5.0)


def test_open_interest_gained_across_a_gap_opens_nothing() -> None:
    mark = flat_mark(T0 - pd.Timedelta("5min"), 40)
    metrics = metrics_of([100.0, 110.0, 110.0, 130.0]).drop(T0 + pd.Timedelta("10min"))
    at = pd.DatetimeIndex([T0 + pd.Timedelta("25min")])
    longs, _ = model.simulate(metrics, mark, at)
    assert longs.sum() == pytest.approx(10.0)  # solo el +10 del principio, no el +20 del hueco


def test_liquidation_prices_zero_the_equity_at_maintenance() -> None:
    lev, mmr, e = 25.0, 0.004, 40_000.0
    for inverse in (False, True):
        p = Params(leverages=(lev,), weights=(1.0,), mmr=mmr, inverse=inverse)
        long_px, short_px = model.liquidation_prices(np.array([e]), p)
        lp, sp = float(long_px[0, 0]), float(short_px[0, 0])
        if inverse:  # en BTC, por USD de contrato
            assert 1 / (e * lev) + (1 / e - 1 / lp) == pytest.approx(mmr / lp)
            assert 1 / (e * lev) + (1 / sp - 1 / e) == pytest.approx(mmr / sp)
        else:  # en USD, por BTC
            assert e / lev + (lp - e) == pytest.approx(mmr * lp)
            assert e / lev + (e - sp) == pytest.approx(mmr * sp)
        assert lp < e < sp


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_deleting_or_changing_the_future_does_not_change_the_present(seed: int) -> None:
    metrics, mark = random_inputs(seed)
    p = Params()
    now = T0 + pd.Timedelta("1D") + pd.Timedelta("7h35min")
    at = pd.DatetimeIndex([now])
    full = model.simulate(metrics, mark, at, p)
    assert full[0].sum() > 0 and full[1].sum() > 0  # que el test no compare dos mapas vacíos
    known = now - p.delay
    # Sin nada de lo posterior a T - delay (el sello de una vela de 1m es su cierre).
    cut_metrics = metrics[metrics.index <= known]
    closes = pd.DatetimeIndex(mark.index) + pd.Timedelta("1min")
    cut_mark = mark[closes <= known]
    cut = model.simulate(cut_metrics, cut_mark, at, p)
    np.testing.assert_array_equal(full[0], cut[0])
    np.testing.assert_array_equal(full[1], cut[1])
    # Con un futuro disparatado, igual.
    wild_metrics = metrics.copy()
    wild_metrics.loc[wild_metrics.index > known, "oi"] *= 7
    wild_mark = mark.copy()
    later = closes > known
    wild_mark.loc[later, ["high", "low", "close"]] *= np.array([1.3, 0.6, 0.9])
    wild = model.simulate(wild_metrics, wild_mark, at, p)
    np.testing.assert_array_equal(full[0], wild[0])
    np.testing.assert_array_equal(full[1], wild[1])


def test_the_last_known_data_does_change_the_present() -> None:
    """Que el test anterior no pase porque el modelo ignore los datos recientes."""
    metrics, mark = random_inputs(4)
    p = Params()
    now = T0 + pd.Timedelta("1D") + pd.Timedelta("7h35min")
    known = (now - p.delay).floor("5min")
    bumped = metrics.copy()
    bumped["oi"] = bumped.oi.where(bumped.index != known, bumped.oi + 50)
    at = pd.DatetimeIndex([now])
    a, b = model.simulate(metrics, mark, at, p), model.simulate(bumped, mark, at, p)
    assert not np.array_equal(a[0], b[0])


def test_params_refuse_nonsense() -> None:
    with pytest.raises(ValueError, match="pair up"):
        Params(leverages=(10.0,), weights=(0.5, 0.5))
    with pytest.raises(ValueError, match="mmr"):
        Params(leverages=(300.0,), weights=(1.0,))
    with pytest.raises(ValueError, match="delay"):
        Params(delay=pd.Timedelta("3min"))
