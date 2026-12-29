"""Tests de las piezas de la validación del mapa, con datos sintéticos."""

import math

import numpy as np
import pandas as pd
import pytest

from cayiforge.liqmap import model, validate
from cayiforge.liqmap.model import Params


def test_spearman_handles_ties_and_constants() -> None:
    assert validate.spearman(np.array([1.0, 2, 3, 4]), np.array([10.0, 20, 30, 40])) == 1.0
    assert validate.spearman(np.array([4.0, 3, 2, 1]), np.array([1.0, 2, 3, 4])) == -1.0
    assert math.isnan(validate.spearman(np.array([1.0, 2, 3]), np.array([5.0, 5, 5])))
    assert validate.spearman(np.array([0.0, 0, 0]), np.array([1.0, 0, 2])) == 0.0
    tied = validate.spearman(np.array([0.0, 0, 1, 2]), np.array([0.0, 1, 1, 3]))
    assert 0.5 < tied < 1.0


def test_wilcoxon_matches_the_textbook_case() -> None:
    d = np.arange(1.0, 11.0)  # todo positivo, n = 10: exacto 1/1024, normal ~0,003
    assert validate.wilcoxon_greater(d) < 0.01
    assert validate.wilcoxon_greater(-d) > 0.99
    rng = np.random.default_rng(0)
    noise = rng.normal(0, 1, 400)
    assert 0.02 < validate.wilcoxon_greater(noise) < 0.98
    assert validate.wilcoxon_greater(np.zeros(5)) == 1.0


def test_bootstrap_ci_covers_the_mean_and_resamples_whole_days() -> None:
    rng = np.random.default_rng(1)
    d = np.array([1.0] * 6 + [3.0] * 6)
    groups = np.array([0] * 6 + [1] * 6)
    lo, hi = validate.bootstrap_mean_ci(d, groups, rng)
    assert lo == 1.0 and hi == 3.0  # con dos días, solo salen 1, 2 o 3


def test_touched_buckets_are_the_centers_inside_each_candle() -> None:
    p = Params()
    c = model.centers(p)
    j = 1500
    bars = pd.DataFrame({"low": [c[j] - 1e-6, c[j + 10] - 1e-6], "high": [c[j + 2], c[j + 10]]})
    assert validate.touched_buckets(bars, c).tolist() == [j, j + 1, j + 2, j + 10]


def test_truth_counts_distinct_seconds_and_clips_to_the_mark() -> None:
    p = Params()
    c = model.centers(p)
    j = 1500
    t = pd.Timestamp("2024-08-05 00:00:10", tz="UTC")
    mark = pd.DataFrame(
        {"low": [c[j] - 1e-6], "high": [c[j] + 1e-6]},
        index=pd.DatetimeIndex([t.floor("1min")]),
    )
    events = pd.DataFrame(
        {
            # Dos en el mismo segundo, una más tarde, y precios de orden más allá del mark.
            "time": [t, t + pd.Timedelta("200ms"), t + pd.Timedelta("3s")],
            "price": [c[j] * 0.99, c[j] * 0.99, c[j] * 1.02],
        }
    )
    counts = validate.truth_counts(events, mark, p)
    assert counts[j] == 2.0 and counts.sum() == 2.0


def test_volume_profile_spreads_each_candle_over_its_buckets() -> None:
    c = model.centers(Params())
    j = 1500
    bars = pd.DataFrame(
        {
            "low": [c[j] - 1e-6, c[j + 5] + 1e-6],
            "high": [c[j + 3] + 1e-6, c[j + 5] + 2e-6],
            "close": [c[j], c[j + 5] + 1.5e-6],
            "volume": [8.0, 1.0],
        }
    )
    v = validate.volume_profile(bars, c, Params())
    assert v[j : j + 4].tolist() == [2.0, 2.0, 2.0, 2.0] and v.sum() == 9.0
    # La segunda no llega a ningún centro: va a la franja de su cierre, no a la de encima.
    assert v[j + 5] == 1.0


def test_score_window_mirror_and_shift() -> None:
    p = Params()
    j0 = 1500
    longs, shorts = np.zeros(model.N_BUCKETS), np.zeros(model.N_BUCKETS)
    longs[j0 - 5 : j0] = [1.0, 2.0, 3.0, 4.0, 5.0]  # más cerca del precio, más masa
    touched = np.arange(j0 - 5, j0 + 6)
    truth = np.zeros(model.N_BUCKETS)
    truth[j0 - 5 : j0] = [1.0, 2.0, 3.0, 4.0, 5.0]
    start = float(model.centers(p)[j0])
    rng = np.random.default_rng(0)
    s = validate.score_window(longs, shorts, start, touched, truth, truth.copy(), rng, p)
    assert s["model"] == pytest.approx(1.0) and s["volume"] == pytest.approx(1.0)
    assert s["mirrored"] < 0  # el reflejo pone la masa del otro lado
    assert s["shifted"] < s["model"]


def scores_frame(model_rho: np.ndarray, placebo_rho: np.ndarray) -> pd.DataFrame:
    n = len(model_rho)
    day = pd.date_range("2021-01-01", periods=n // 6 + 1, freq="1D", tz="UTC").repeat(6)[:n]
    return pd.DataFrame(
        {
            "day": day,
            "model": model_rho,
            **{name: placebo_rho for name in validate.PLACEBOS},
        }
    )


def test_verdict_wins_ties_and_insufficient() -> None:
    rng = np.random.default_rng(2)
    base = rng.uniform(-0.2, 0.2, 120)
    win = validate.verdict(scores_frame(base + 0.3, base))
    assert win["overall"] == "wins"
    tie = validate.verdict(scores_frame(base + rng.normal(0, 0.01, 120), base))
    assert tie["overall"] == "ties"
    lose = validate.verdict(scores_frame(base - 0.3, base))
    assert lose["overall"] == "loses"
    few = validate.verdict(scores_frame(base[:20] + 0.3, base[:20]))
    assert few["overall"] == "insufficient"


def synthetic_market(days: int = 10, seed: int = 5) -> validate.Market:
    rng = np.random.default_rng(seed)
    t0 = pd.Timestamp("2024-08-01", tz="UTC")
    steps = days * 288
    metrics = pd.DataFrame(
        {"oi": 1000 + np.cumsum(rng.normal(0, 5, steps))},
        index=pd.date_range(t0, periods=steps, freq="5min", name="time"),
    )
    minutes = steps * 5
    close = 50_000 * np.exp(np.cumsum(rng.normal(0, 0.001, minutes)))
    spread = np.abs(rng.normal(0, 0.0008, minutes)) * close
    idx = pd.date_range(t0 - pd.Timedelta("5min"), periods=minutes, freq="1min", name="open_time")
    mark = pd.DataFrame(
        {"open": close, "high": close + spread, "low": close - spread, "close": close}, index=idx
    )
    price = mark.assign(volume=rng.uniform(1, 10, minutes))
    pick = rng.choice(minutes, size=3000)
    truth = pd.DataFrame(
        {
            "time": idx[pick] + pd.to_timedelta(rng.uniform(0, 59, len(pick)), unit="s"),
            "price": close[pick],
        }
    ).sort_values("time", ignore_index=True)
    last_days = [t0 + pd.Timedelta(days=d) for d in (days - 2, days - 1)]
    return validate.Market("synthetic", metrics, mark, price, truth, last_days, Params())


def test_score_market_runs_end_to_end_and_skips_windows_without_metrics() -> None:
    m = synthetic_market()
    scores = validate.score_market(m)
    assert len(scores) == 12
    assert scores["model"].notna().sum() >= 10
    assert (scores.metrics_coverage > 0.9).all()
    # Sin metrics en los 7 días anteriores a la última ventana, esa ventana no cuenta.
    cut = m.metrics[
        (m.metrics.index < scores.start.iloc[-1] - pd.Timedelta("5D"))
        | (m.metrics.index >= scores.start.iloc[-1])
    ]
    holed = validate.score_market(validate.Market(**{**m.__dict__, "metrics": cut}))
    assert math.isnan(holed["model"].iloc[-1]) and holed.metrics_coverage.iloc[-1] < 0.9


def test_wilcoxon_matches_a_hand_computed_value() -> None:
    # n = 5, W+ = 10, media 7,5, varianza 13,75; con corrección de continuidad z = 2 / √13,75.
    p = validate.wilcoxon_greater(np.array([1.0, 2.0, 3.0, 4.0, -5.0]))
    assert p == pytest.approx(0.5 * math.erfc(2 / math.sqrt(13.75) / math.sqrt(2)), abs=1e-12)
    assert p == pytest.approx(0.2948, abs=1e-4)


def test_verdict_needs_p_below_alpha_over_three(monkeypatch: pytest.MonkeyPatch) -> None:
    # p = 0,03: por debajo de 0,05 pero no de 0,05/3, así que empata.
    monkeypatch.setattr(
        validate, "wilcoxon_greater", lambda d: 0.03 if float(np.mean(d)) > 0 else 0.97
    )
    rng = np.random.default_rng(3)
    base = rng.uniform(-0.2, 0.2, 120)
    result = validate.verdict(scores_frame(base + 0.3, base))
    for name in validate.PLACEBOS:
        placebo = result[name]
        assert isinstance(placebo, dict) and placebo["result"] == "ties"
    assert result["overall"] == "ties"


def test_mirror_reflects_around_the_exact_opening_bucket() -> None:
    p = Params()
    j0 = 1500
    longs, shorts = np.zeros(model.N_BUCKETS), np.zeros(model.N_BUCKETS)
    longs[j0 - 3] = 5.0  # una sola franja con masa, 3 por debajo de la apertura
    touched = np.arange(j0 - 6, j0 + 7)
    truth = np.zeros(model.N_BUCKETS)
    truth[j0 + 3] = 4.0  # la verdad, justo en su reflejo
    start = float(model.centers(p)[j0])
    rng = np.random.default_rng(0)
    s = validate.score_window(longs, shorts, start, touched, truth, truth.copy(), rng, p)
    assert s["mirrored"] == pytest.approx(1.0)


def test_score_market_counts_only_the_truth_inside_its_window() -> None:
    m = synthetic_market()
    t = m.days[-1] + validate.WINDOW  # la segunda ventana del último día
    price = float(m.mark.close.to_numpy()[m.mark.index < t][-1])
    truth = pd.DataFrame(
        {
            "time": [t - pd.Timedelta("1s"), t + validate.WINDOW - pd.Timedelta("1s")],
            "price": [price, price],
        }
    )
    scores = validate.score_market(validate.Market(**{**m.__dict__, "truth": truth}))
    row = scores[scores.start == t].iloc[0]
    # Solo la de justo antes del final de la ventana; la de justo antes de su inicio, no.
    assert row.seconds + row.outside == 1
