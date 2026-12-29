"""Tests sin red de los días de Binance que se rehacen con un archivo diario (`binance.repair`)."""

import io
import zipfile
from collections.abc import Callable
from pathlib import Path

import pandas as pd
import pytest

from cayiforge.data import binance, binance_state

DAY = pd.Timestamp("2025-01-14", tz="UTC")
MS = int(DAY.value // 1_000_000)  # la apertura del día, en ms


def zipped(name: str, csv: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, csv)
    return buf.getvalue()


def trades_zip(
    rows: list[tuple[int, str, str, int]], header: bool = True, day: pd.Timestamp = DAY
) -> bytes:
    """Un zip de trades de Binance: (id, precio, cantidad, ms desde la apertura de `day`)."""
    start = int(day.value // 1_000_000)
    lines = [f"{i},{p},{q},0,{start + t},true" for i, p, q, t in rows]
    head = "id,price,qty,quote_qty,time,is_buyer_maker\n" if header else ""
    return zipped("BTCUSDT-trades-2025-01-14.csv", head + "\n".join(lines) + "\n")


def day_candles(price: float = 100.0, volume: float = 1.0, day: pd.Timestamp = DAY) -> pd.DataFrame:
    """Las 1440 velas de 1m de `day`, todas iguales."""
    idx = pd.date_range(day, periods=1440, freq="1min", name="open_time")
    return pd.DataFrame(
        {"open": price, "high": price + 1, "low": price - 1, "close": price, "volume": volume},
        index=idx,
    )


def klines_zip(candles: pd.DataFrame) -> bytes:
    ms = pd.DatetimeIndex(candles.index).as_unit("ms").asi8
    rows = [
        f"{t},{r.open},{r.high},{r.low},{r.close},{r.volume},{t + 59_999},0,0,0,0,0"
        for t, r in zip(ms, candles.itertuples(), strict=True)
    ]
    return zipped("BTCUSDT-1m-2025-01-14.csv", "\n".join(rows) + "\n")


@pytest.mark.parametrize("header", [True, False])
def test_trades_become_1m_candles_like_binance_builds_them(header: bool) -> None:
    rows = [
        (12, "101.5", "0.2", 30_000),  # en el archivo antes que el 10, pero va después
        (10, "100.0", "0.1", 30_000),
        (11, "103.0", "0.001", 30_000),
        (13, "99.9", "0.3", 59_999),
        (14, "104.0", "0.1", 3 * 60_000 + 5),  # los minutos 1 y 2, sin operaciones
        (15, "104.0", "0.2", 3 * 60_000 + 9),  # 0.1 + 0.2 en float da 0.30000000000000004
    ]
    candles = binance.trades_to_1m(trades_zip(rows, header), DAY, prev_close=95.0)
    assert len(candles) == 1440
    assert candles.index[0] == DAY
    first = candles.iloc[0]
    assert (first.open, first.high, first.low, first.close) == (100.0, 103.0, 99.9, 99.9)
    assert first.volume == 0.601  # exacta: sumada en milésimas
    for quiet in (1, 2):
        assert tuple(candles.iloc[quiet]) == (99.9, 99.9, 99.9, 99.9, 0.0)
    assert tuple(candles.iloc[3]) == (104.0, 104.0, 104.0, 104.0, 0.3)
    assert (candles.iloc[4:].close == 104.0).all() and (candles.iloc[4:].volume == 0).all()


def test_a_day_that_opens_without_trades_starts_at_the_previous_close() -> None:
    candles = binance.trades_to_1m(trades_zip([(1, "100.0", "1", 120_000)]), DAY, prev_close=95.5)
    assert tuple(candles.iloc[0]) == tuple(candles.iloc[1]) == (95.5, 95.5, 95.5, 95.5, 0.0)
    assert candles.iloc[2].open == 100.0


@pytest.mark.parametrize(
    ("row", "error"),
    [
        ((1, "100.0", "1", 24 * 3_600_000), "outside 2025-01-14"),
        ((1, "100.0", "1", -1), "outside 2025-01-14"),
        ((1, "100.0", "0.0005", 0), "0.001"),
    ],
)
def test_trades_that_do_not_fit_are_rejected(row: tuple[int, str, str, int], error: str) -> None:
    with pytest.raises(ValueError, match=error):
        binance.trades_to_1m(trades_zip([row]), DAY, prev_close=100.0)


def test_a_repeated_trade_is_rejected() -> None:
    rows = [(1, "100.0", "1", 0), (2, "101.0", "1", 10), (1, "100.0", "1", 0)]
    with pytest.raises(ValueError, match="more than once"):
        binance.trades_to_1m(trades_zip(rows), DAY, prev_close=100.0)


def history(bad: pd.DataFrame) -> pd.DataFrame:
    """La víspera de DAY, buena, y DAY tal como lo trae el mensual (`bad`)."""
    eve = day_candles(price=90.0)
    eve.index = pd.DatetimeIndex(eve.index) - pd.Timedelta("1D")
    return pd.concat([eve, bad])


def monthly_with_a_hole(good: pd.DataFrame) -> pd.DataFrame:
    """Lo que trae el mensual: un tramo plano y sin volumen, y la vela de después, cortada.

    De 10:00 a 10:04, plano al cierre anterior; la de 10:05, con la mitad del volumen.
    """
    bad = good.copy()
    hole = bad.index[600:605]
    bad.loc[hole, ["open", "high", "low", "close"]] = bad.close.iloc[599]
    bad.loc[hole, "volume"] = 0.0
    bad.loc[bad.index[605], "volume"] /= 2
    return bad


@pytest.fixture
def daily_files(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    """Sustituye la descarga por los zips de este dict (clave de Binance -> bytes)."""
    files: dict[str, bytes] = {}

    monkeypatch.setattr(binance.Cache, "fetch", lambda _, key: files[key])
    return files


@pytest.mark.parametrize("source", ["klines", "trades"])
@pytest.mark.parametrize(("symbol", "other"), [("BTCUSDT", "BTCUSDC"), ("BTCUSDC", "BTCUSDT")])
def test_repair_rebuilds_only_the_named_day(
    source: str,
    symbol: str,
    other: str,
    daily_files: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repairs = {"2025-01-14": source}
    good = day_candles()
    # Precios de un decimal, divididos una sola vez: el mismo float que lee el CSV.
    good["open"] = good["close"] = pd.Series(range(1000, 2440), index=good.index) / 10
    good["high"], good["low"] = good.close + 1, good.close - 1
    key = binance.DAILY_KEYS[source].format(symbol=symbol, day="2025-01-14")
    if source == "klines":
        daily_files[key] = klines_zip(good)
    else:
        # Una operación por minuto, al precio de la vela: así el minuto tiene o = h = l = c.
        good["high"] = good["low"] = good.close
        rows = [(i, f"{c:.1f}", "1", i * 60_000) for i, c in enumerate(good.close)]
        daily_files[key] = trades_zip(rows)
    monthly = history(monthly_with_a_hole(good))
    fixed, notes = binance.repair(monthly, symbol, binance.Cache(Path("/nonexistent")), repairs)
    pd.testing.assert_frame_equal(fixed.loc[DAY:], good, check_freq=False, check_names=False)
    eve = DAY - pd.Timedelta("1min")
    pd.testing.assert_frame_equal(fixed.loc[:eve], monthly.loc[:eve])
    assert notes == [
        f"2025-01-14 rebuilt from the daily {source} file: 6 minutes changed, "
        "volume 1,434.500 -> 1,440.000"
    ]
    # Las velas de otro par, sin días que rehacer.
    untouched, none = binance.repair(monthly, other, binance.Cache(Path("/nonexistent")), {})
    pd.testing.assert_frame_equal(untouched, monthly)
    assert none == []


def test_two_repaired_days_in_a_row_chain_their_closes(
    daily_files: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Al revés a propósito: el orden de los días no importa, se rehacen por fecha.
    repairs = {"2025-01-14": "trades", "2025-01-13": "trades"}
    eve = DAY - pd.Timedelta("1D")
    # La víspera, una operación por minuto, cada una a un precio distinto.
    good_eve = day_candles(day=eve)
    good_eve["close"] = pd.Series(range(1000, 2440), index=good_eve.index) / 10
    good_eve["open"] = good_eve["high"] = good_eve["low"] = good_eve.close
    rows = [(i, f"{c:.1f}", "1", i * 60_000) for i, c in enumerate(good_eve.close)]
    daily_files[binance.DAILY_KEYS["trades"].format(symbol="BTCUSDT", day="2025-01-13")] = (
        trades_zip(rows, day=eve)
    )
    # El mensual pierde su último minuto: plano al cierre anterior.
    bad_eve = good_eve.copy()
    bad_eve.loc[bad_eve.index[-1], ["open", "high", "low", "close"]] = good_eve.close.iloc[-2]
    bad_eve.loc[bad_eve.index[-1], "volume"] = 0.0
    # DAY abre sin operaciones (minutos 0-2) y opera a 300 desde el 3.
    rows = [(10_000 + i, "300.0", "1", i * 60_000) for i in range(3, 1440)]
    daily_files[binance.DAILY_KEYS["trades"].format(symbol="BTCUSDT", day="2025-01-14")] = (
        trades_zip(rows)
    )
    monthly_day = day_candles(price=300.0)
    monthly_day["high"] = monthly_day["low"] = 300.0
    monthly_day.loc[monthly_day.index[:3], ["open", "high", "low", "close"]] = bad_eve.close.iloc[
        -1
    ]
    monthly_day.loc[monthly_day.index[:3], "volume"] = 0.0
    fixed, notes = binance.repair(
        pd.concat([bad_eve, monthly_day]), "BTCUSDT", binance.Cache(Path("/x")), repairs
    )
    # Los minutos sin operaciones de DAY, al cierre bueno de la víspera (243.9), no al malo.
    assert (fixed.loc[DAY : DAY + pd.Timedelta("2min"), "close"] == 243.9).all()
    assert [n[:10] for n in notes] == ["2025-01-13", "2025-01-14"]


def less_volume(daily: pd.DataFrame) -> pd.DataFrame:
    daily.loc[daily.index[7], "volume"] = 0.5
    return daily


def other_prices(daily: pd.DataFrame) -> pd.DataFrame:
    daily.loc[daily.index[7], "high"] = 150.0
    return daily


def missing_minute(daily: pd.DataFrame) -> pd.DataFrame:
    return daily.drop(index=daily.index[7])


@pytest.mark.parametrize(
    ("spoil", "error"),
    [
        (less_volume, "less volume"),
        (other_prices, "the volume of the monthly one but other prices"),
        (missing_minute, "the same 1440 minutes"),
    ],
)
def test_repair_refuses_a_daily_file_that_takes_something_away(
    spoil: Callable[[pd.DataFrame], pd.DataFrame],
    error: str,
    daily_files: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = binance.DAILY_KEYS["klines"].format(symbol="BTCUSDT", day="2025-01-14")
    daily_files[key] = klines_zip(spoil(day_candles()))
    with pytest.raises(ValueError, match=error):
        binance.repair(
            history(day_candles()), "BTCUSDT", binance.Cache(Path("/x")), {"2025-01-14": "klines"}
        )


def test_load_1m_repairs_the_named_days(monkeypatch: pytest.MonkeyPatch) -> None:
    good = day_candles()
    good["open"] = good["close"] = pd.Series(range(1000, 2440), index=good.index) / 10
    monthly_key = "data/futures/um/monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-01.zip"
    daily_key = binance.DAILY_KEYS["klines"].format(symbol="BTCUSDT", day="2025-01-14")
    files = {
        monthly_key: klines_zip(history(monthly_with_a_hole(good))),
        daily_key: klines_zip(good),
    }
    monkeypatch.setattr(binance.Cache, "fetch", lambda _, key: files[key])
    cache = binance.Cache(Path("/nonexistent"))
    candles, notes = binance.load_1m("BTCUSDT", [monthly_key], cache, {"2025-01-14": "klines"})
    pd.testing.assert_frame_equal(candles.loc[DAY:], good, check_freq=False, check_names=False)
    assert len(notes) == 1 and notes[0].startswith("2025-01-14 rebuilt")


def test_check_repair_wants_the_whole_day() -> None:
    old = day_candles()
    short = old.drop(index=old.index[-1])
    with pytest.raises(ValueError, match="the same 1440 minutes"):
        binance.check_repair(short, short.copy(), "BTCUSDT 2025-01-14")


def test_check_repair_wants_the_same_minutes() -> None:
    old = day_candles()
    shifted = old.copy()
    shifted.index = pd.DatetimeIndex(shifted.index) + pd.Timedelta("1min")
    with pytest.raises(ValueError, match="the same 1440 minutes"):
        binance.check_repair(old, shifted, "BTCUSDT 2025-01-14")


def test_check_repair_wants_every_value() -> None:
    old = day_candles()
    new = old.copy()
    new.loc[new.index[5], "close"] = float("nan")
    with pytest.raises(ValueError, match="the same 1440 minutes"):
        binance.check_repair(old, new, "BTCUSDT 2025-01-14")


def test_a_quiet_minute_must_be_flat() -> None:
    old = day_candles(volume=0.0)
    new = old.copy()
    new.loc[new.index[3], "high"] = 120.0
    with pytest.raises(ValueError, match="no volume and a price that moves"):
        binance.check_repair(old, new, "BTCUSDT 2025-01-14")


def test_the_repaired_days_are_the_measured_ones() -> None:
    # Medidos el 2026-11-23 y el 2026-11-26 (docs/datos.md, "Días rehechos"): cambiarlos cambia el
    # catálogo. La ingesta puede añadir días (con un commit, que pone este test al día).
    state = binance_state.State.load(Path(__file__).resolve().parents[1] / "binance-state")
    assert all(r.why.strip() for days in state.repairs.values() for r in days.values())
    assert {symbol: state.repairs_of(symbol) for symbol in state.repairs} == {
        "BTCUSDT": {
            **{
                day: "trades"
                for day in (
                    "2021-01-12",
                    "2021-05-15",
                    "2022-06-18",
                    "2022-06-22",
                    "2022-06-23",
                    "2022-06-24",
                    "2022-07-04",
                    "2022-07-16",
                    "2022-08-19",
                    "2022-08-21",
                    "2023-08-16",
                )
            },
            "2023-11-10": "klines",
            "2024-10-28": "trades",
            "2025-01-14": "trades",
            "2025-01-29": "trades",
        },
        "BTCUSDC": {"2024-10-28": "trades", "2025-01-14": "trades", "2025-01-29": "trades"},
    }
