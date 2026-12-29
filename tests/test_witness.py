"""Tests sin red del testigo (`witness.py`): el 1m agregado frente al 1h y el 1d de Binance."""

import io
import zipfile
from pathlib import Path

import pandas as pd
import pytest
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from binance_fakes import empty_state
from cayiforge.data import binance, binance_state, ingest, witness
from cayiforge.data.bars import INTERVALS, candles_to_bars
from cayiforge.data.catalog import replace_series

DAY = pd.Timestamp("2025-01-14", tz="UTC")
REPO_STATE = Path(__file__).resolve().parents[1] / "binance-state"
MONTHS = {"2025-01"}  # el mes de DAY, con su zip mensual de 1m


def minutes(days: int = 2, start: pd.Timestamp = DAY) -> pd.DataFrame:
    """Velas de 1m desde `start`, cada una a un precio distinto y con volumen de milésimas."""
    idx = pd.date_range(start, periods=days * 1440, freq="1min", name="open_time")
    close = pd.Series(range(10_000, 10_000 + len(idx)), index=idx) / 10
    return pd.DataFrame(
        {
            "open": close - 0.5,
            "high": close + 1,
            "low": close - 1,
            "close": close,
            "volume": pd.Series(range(len(idx)), index=idx) % 7 / 1000 + 0.001,
        }
    )


def klines_zip(candles: pd.DataFrame, step: pd.Timedelta) -> bytes:
    """Un zip de velas de Binance de `step`, con cabecera, como los de 1h y 1d."""
    ms = int(step / pd.Timedelta("1ms"))
    opens = pd.DatetimeIndex(candles.index).as_unit("ms").asi8
    rows = [
        f"{t},{r.open:.2f},{r.high:.2f},{r.low:.2f},{r.close:.2f},{r.volume:.3f},{t + ms - 1},0,0"
        for t, r in zip(opens, candles.itertuples(), strict=True)
    ]
    head = "open_time,open,high,low,close,volume,close_time,quote_volume,count\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("BTCUSDT-1h-2025-01.csv", head + "\n".join(rows) + "\n")
    return buf.getvalue()


def check(
    symbol: str,
    candles_1m: pd.DataFrame,
    months: set[str],
    exceptions: dict[tuple[str, str, str], dict[str, str]] | None = None,
) -> tuple[list[str], str]:
    """`witness.check` con lo publicado en `publish` y sin excepciones, salvo `exceptions`."""
    return witness.check(
        symbol, candles_1m, months, binance.Cache(Path("/nonexistent")), exceptions or {}
    )


def binance_candles(candles_1m: pd.DataFrame, freq: str) -> pd.DataFrame:
    """Las velas que publicaría Binance: los precios, solo de los minutos con operaciones."""
    agg = witness.AGGREGATE
    traded = candles_1m[candles_1m.volume > 0]
    out = traded.resample(freq).agg({c: agg[c] for c in witness.PRICES})
    return out.assign(volume=candles_1m.volume.resample(freq).sum())


@pytest.fixture
def publish(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    """Sustituye el listado y la descarga por los zips de este dict (clave -> bytes)."""
    files: dict[str, bytes] = {}

    def list_keys(prefix: str) -> list[str]:
        return sorted(k for k in files if k.startswith(prefix))

    monkeypatch.setattr(binance, "list_keys", list_keys)

    def fetch(_: binance.Cache, key: str) -> bytes:
        if key not in files:
            raise OSError(f"{key} is not published")
        return files[key]

    monkeypatch.setattr(binance.Cache, "fetch", fetch)
    return files


def put(files: dict[str, bytes], candles_1m: pd.DataFrame, symbol: str = "BTCUSDT") -> None:
    """Publica el 1h y el 1d de `candles_1m`, bien hechos."""
    for interval, freq in witness.FREQS.items():
        key = witness.KLINES_PREFIX.format(symbol=symbol, interval=interval) + "2025-01.zip"
        files[key] = klines_zip(binance_candles(candles_1m, freq), pd.Timedelta(freq))


def put_by_month(files: dict[str, bytes], candles_1m: pd.DataFrame) -> None:
    """Publica el 1h y el 1d de `candles_1m` como Binance, un zip por mes."""
    for interval, freq in witness.FREQS.items():
        published = binance_candles(candles_1m, freq)
        for month, candles in published.groupby(
            pd.DatetimeIndex(published.index).strftime("%Y-%m")
        ):
            key = witness.KLINES_PREFIX.format(symbol="BTCUSDT", interval=interval)
            files[f"{key}{month}.zip"] = klines_zip(candles, pd.Timedelta(freq))


TWO_MONTHS = minutes(2, pd.Timestamp("2025-01-31", tz="UTC"))
FEBRUARY_1H = witness.KLINES_PREFIX.format(symbol="BTCUSDT", interval="1h") + "2025-02.zip"
NOT_COMPARED = "candles the 1m covers were not compared, because Binance's monthly"


def test_a_month_missing_from_binance_listing_is_a_problem(publish: dict[str, bytes]) -> None:
    put_by_month(publish, TWO_MONTHS)
    del publish[FEBRUARY_1H]
    months = {"2025-01", "2025-02"}
    problems, summary = check("BTCUSDT", TWO_MONTHS, months)
    assert problems == [
        f"BTCUSDT 1h of 2025-02: 24 {NOT_COMPARED} 1h zip is missing from its listing or incomplete"
    ]
    assert summary.startswith("witness: 24 1h and 2 1d candles")


def test_a_month_the_1m_takes_from_daily_zips_need_not_be_compared(
    publish: dict[str, bytes],
) -> None:
    # Como el mes en curso: Binance aún no publica su mensual de 1m, ni de 1h ni de 1d.
    put_by_month(publish, TWO_MONTHS)
    del publish[FEBRUARY_1H]
    del publish[FEBRUARY_1H.replace("1h", "1d")]
    months = {"2025-01"}
    problems, summary = check("BTCUSDT", TWO_MONTHS, months)
    assert problems == []
    assert summary.startswith("witness: 24 1h and 1 1d candles")


def test_a_monthly_zip_that_comes_halfway_is_a_problem(publish: dict[str, bytes]) -> None:
    m = minutes()
    put(publish, m)
    key = witness.KLINES_PREFIX.format(symbol="BTCUSDT", interval="1h") + "2025-01.zip"
    publish[key] = klines_zip(binance_candles(m, "1h").iloc[:30], pd.Timedelta("1h"))
    problems, _ = check("BTCUSDT", m, MONTHS)
    assert problems == [
        f"BTCUSDT 1h of 2025-01: 18 {NOT_COMPARED} 1h zip is missing from its listing or incomplete"
    ]


def test_without_any_zip_the_witness_says_so(publish: dict[str, bytes]) -> None:
    m = minutes()
    put(publish, m)
    del publish[witness.KLINES_PREFIX.format(symbol="BTCUSDT", interval="1d") + "2025-01.zip"]
    with pytest.raises(ValueError, match="lists no monthly 1d zips of BTCUSDT"):
        check("BTCUSDT", m, MONTHS)


def test_a_price_finer_than_a_cent_is_not_rounded_away() -> None:
    m = minutes(1)
    assert witness.to_units(m).close.iloc[5] == round(m.close.iloc[5] * 100)
    m.loc[m.index[5], "close"] = 1000.005
    with pytest.raises(
        ValueError, match=r"close: 1000\.005 at 2025-01-14 00:05 is finer than 1/100"
    ):
        witness.to_units(m)


def test_prices_come_from_the_minutes_with_trades_as_binance_does() -> None:
    m = minutes(1)
    m.loc[m.index[:3], "volume"] = 0.0  # la hora abre con 3 minutos sin operaciones...
    m.loc[m.index[:3], "low"] = 1.0  # ...y precios que nadie operó
    m.loc[m.index[60:120], "volume"] = 0.0  # y una hora entera sin ninguna
    hours = witness.aggregate_like_binance(witness.to_units(m), "1h")
    assert hours.open.iloc[0] == round(m.open.iloc[3] * 100)
    assert hours.low.iloc[0] == round(m.low.iloc[3:60].min() * 100)
    assert hours.volume.iloc[0] == round(m.volume.iloc[:60].sum() * 1000)
    quiet = hours.iloc[1]
    assert (quiet.open, quiet.close, quiet.volume) == (
        round(m.open.iloc[60] * 100),
        round(m.close.iloc[119] * 100),
        0,
    )


def test_a_1m_that_agrees_gives_no_problems(publish: dict[str, bytes]) -> None:
    m = minutes()
    put(publish, m)
    problems, summary = check("BTCUSDT", m, MONTHS)
    assert problems == []
    assert summary == "witness: 48 1h and 2 1d candles from Binance, 0 known exceptions"


def test_a_cut_minute_is_found(publish: dict[str, bytes]) -> None:
    m = minutes()
    put(publish, m)
    cut = m.copy()
    cut.loc[DAY + pd.Timedelta("05:59:00"), ["close", "volume"]] = (99.0, 0.001)
    problems, _ = check("BTCUSDT", cut, MONTHS)
    good = m.loc[DAY + pd.Timedelta("05:59:00")]
    close = f"{(99.0 - good.close):+.2f}"
    volume = f"{(0.001 - good.volume):+.3f}"
    assert problems == [
        f"BTCUSDT 1d opening 2025-01-14 00:00: the 1m minus Binance's gives volume {volume}",
        f"BTCUSDT 1h opening 2025-01-14 05:00: the 1m minus Binance's gives close {close}, "
        f"volume {volume}",
    ]


def test_only_candles_the_1m_covers_whole_are_compared(publish: dict[str, bytes]) -> None:
    m = minutes(3)
    put(publish, m)
    # El 1m empieza a las 00:30 del primero y acaba a las 12:00 del último: esas horas y esos dos
    # días no se miran.
    part = m.loc[DAY + pd.Timedelta("30min") : DAY + pd.Timedelta("2D 11:59:00")]
    problems, summary = check("BTCUSDT", part, MONTHS)
    assert problems == []
    assert summary.startswith("witness: 59 1h and 1 1d candles")


def test_a_missing_minute_is_found(publish: dict[str, bytes]) -> None:
    m = minutes()
    put(publish, m)
    dropped = m.drop(index=m.index[100])
    problems, _ = check("BTCUSDT", dropped, MONTHS)
    assert [p.split(":")[0] for p in problems] == [
        "BTCUSDT 1d opening 2025-01-14 00",
        "BTCUSDT 1h opening 2025-01-14 01",
    ]


def spoil_binance_hour(files: dict[str, bytes], m: pd.DataFrame) -> None:
    """Publica un 1h de Binance que se equivoca a las 05:00: 1,5 BTC de menos y un mínimo alto."""
    hours = binance_candles(m, "1h")
    at = DAY + pd.Timedelta("5h")
    hours.loc[at, ["volume", "low"]] = hours.loc[at, ["volume", "low"]] + [-1.5, 0.3]
    key = witness.KLINES_PREFIX.format(symbol="BTCUSDT", interval="1h") + "2025-01.zip"
    files[key] = klines_zip(hours, pd.Timedelta("1h"))


EXCEPTION = ("BTCUSDT", "1h", "2025-01-14 05:00")


@pytest.mark.parametrize(
    ("known", "spoiled", "problem"),
    [
        ({"low": "-0.30", "volume": "+1.500"}, True, None),
        ({"volume": "+1.5", "low": "-0.3"}, True, None),  # el orden y los ceros no importan
        (
            {"volume": "+1.400"},
            True,
            "gives low -0.30, volume +1.500, but the known exception says volume +1.400",
        ),
        (
            {"low": "-0.30", "volume": "+1.500"},
            False,
            "gives nothing (they agree), but the known exception says low -0.30, volume +1.500",
        ),
    ],
)
def test_a_known_exception_must_stay_exactly_as_measured(
    publish: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    known: dict[str, str],
    spoiled: bool,
    problem: str | None,
) -> None:
    m = minutes()
    put(publish, m)
    if spoiled:
        spoil_binance_hour(publish, m)
    # La de otro par no cuenta, ni se llega a leer (su apertura no es una fecha).
    exceptions = {EXCEPTION: known, ("BTCUSDC", "1d", "x"): {}}
    problems, summary = check("BTCUSDT", m, MONTHS, exceptions)
    where = "BTCUSDT 1h opening 2025-01-14 05:00: the 1m minus Binance's "
    assert problems == ([] if problem is None else [where + problem])
    assert summary.endswith("1 known exceptions")


def test_a_known_exception_that_is_not_compared_is_a_problem(
    publish: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    m = minutes()
    put(publish, m)
    exceptions = {("BTCUSDT", "1d", "2025-02-01 00:00"): {"volume": "+1"}}
    problems, _ = check("BTCUSDT", m, MONTHS, exceptions)
    assert problems == [
        "BTCUSDT 1d opening 2025-02-01 00:00: a known exception (volume +1.000), but it was not "
        "compared"
    ]


def test_the_ingest_writes_nothing_of_a_pair_the_witness_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, publish: dict[str, bytes]
) -> None:
    m = minutes()
    put(publish, m)
    spoil_binance_hour(publish, m)
    monkeypatch.setattr(binance, "available_zips", lambda _: [])
    monkeypatch.setattr(binance, "load_1m", lambda *_: (m, []))
    monkeypatch.setattr(binance, "funding_updates", lambda *_: [])
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    warning = ingest.ingest_binance(catalog, "BTCUSDT", tmp_path / "raw", empty_state(tmp_path))
    assert warning is not None
    # Primero intenta arreglarlo con los trades del día (aquí no los hay), y para.
    assert warning.startswith(
        "STOPPED: the ingest of BTCUSDT found 1 thing it cannot check on its own"
    )
    assert "the witness does not agree on 2025-01-14 and its trades do not fix it" in warning
    assert "the 1m minus Binance's: 1h 2025-01-14 05:00 low -0.30, volume +1.500" in warning
    assert "its trades do not rebuild it: OSError" in warning
    assert not (tmp_path / "catalog").exists()


def test_every_exception_is_on_a_day_rebuilt_from_its_trades() -> None:
    # Solo ahí el 1m es la suma exacta de las operaciones, y se sabe que el que falla es Binance.
    state = binance_state.State.load(REPO_STATE)
    for symbol, _, when in state.exceptions:
        assert state.repairs_of(symbol)[when[:10]] == "trades", (symbol, when)


def test_the_exceptions_are_the_measured_ones() -> None:
    # Medidas el 2026-11-23 y el 2026-11-26 (docs/datos.md, "El testigo"), enteras: una errata en
    # una hora o en una diferencia la ve check.sh, no la ingesta. La ingesta puede quitar una que
    # Binance corrija (con un commit, que pone este test al día).
    state = binance_state.State.load(REPO_STATE)
    assert all(e.why.strip() for e in state.exceptions.values())
    assert state.witness_exceptions() == {
        ("BTCUSDT", "1h", "2022-07-16 05:00"): {"close": "-7.30", "volume": "+28.044"},
        ("BTCUSDT", "1h", "2023-08-16 15:00"): {"volume": "+1.662"},
        ("BTCUSDT", "1d", "2023-08-16 00:00"): {"volume": "+8521.476"},
        ("BTCUSDT", "1h", "2024-10-28 19:00"): {"close": "+39.90", "volume": "+610.549"},
        ("BTCUSDT", "1h", "2024-10-28 20:00"): {
            "open": "+39.70",
            "high": "+125.00",
            "low": "-177.10",
            "close": "+56.90",
            "volume": "+6427.855",
        },
        ("BTCUSDT", "1h", "2024-10-28 21:00"): {"open": "-27.00", "volume": "+1395.289"},
        ("BTCUSDT", "1d", "2024-10-28 00:00"): {"volume": "+8433.693"},
        ("BTCUSDC", "1h", "2024-10-28 19:00"): {"close": "+35.80", "volume": "+22.244"},
        ("BTCUSDC", "1h", "2024-10-28 20:00"): {
            "open": "+28.00",
            "high": "+122.90",
            "low": "-168.90",
            "close": "+51.60",
            "volume": "+271.785",
        },
        ("BTCUSDC", "1h", "2024-10-28 21:00"): {
            "open": "-29.30",
            "high": "+0.10",
            "volume": "+53.826",
        },
        ("BTCUSDC", "1d", "2024-10-28 00:00"): {"volume": "+347.855"},
        ("BTCUSDT", "1h", "2025-01-14 13:00"): {"volume": "+1973.131"},
        ("BTCUSDT", "1h", "2025-01-14 15:00"): {"low": "-109.80", "volume": "+623.365"},
        ("BTCUSDT", "1d", "2025-01-14 00:00"): {"volume": "+2596.496"},
        ("BTCUSDC", "1h", "2025-01-14 13:00"): {"volume": "+53.540"},
        ("BTCUSDC", "1h", "2025-01-14 15:00"): {"low": "-116.50", "volume": "+30.682"},
        ("BTCUSDC", "1d", "2025-01-14 00:00"): {"volume": "+84.222"},
    }


@pytest.mark.parametrize(
    ("keep", "lost"),
    [
        (slice(None, -60), "60 minutes the catalog already has (opening 2025-01-15 23:00 to "),
        (slice(60, None), "60 minutes the catalog already has (opening 2025-01-14 00:00 to "),
    ],
)
def test_a_shorter_1m_does_not_replace_the_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keep: slice, lost: str
) -> None:
    m = minutes()
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    inst = binance.instrument("BTCUSDT")
    replace_series(catalog, candles_to_bars(m, inst, INTERVALS["1m"]))
    before = sorted((p, p.read_bytes()) for p in (tmp_path / "catalog").rglob("*") if p.is_file())
    monkeypatch.setattr(binance, "available_zips", lambda _: [])
    monkeypatch.setattr(binance, "load_1m", lambda *_: (m.iloc[keep], []))
    monkeypatch.setattr(binance, "funding_updates", lambda *_: [])
    monkeypatch.setattr(witness, "published", lambda *_: {})
    monkeypatch.setattr(witness, "compare", lambda *_: ({}, set(), {}))
    warning = ingest.ingest_binance(catalog, "BTCUSDT", tmp_path / "raw", empty_state(tmp_path))
    assert warning is not None
    assert warning.startswith(f"STOPPED: the new 1m of BTCUSDT lacks {lost}")
    after = sorted((p, p.read_bytes()) for p in (tmp_path / "catalog").rglob("*") if p.is_file())
    assert after == before


def test_a_1m_with_every_stored_minute_loses_none(tmp_path: Path) -> None:
    m = minutes()
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    inst = binance.instrument("BTCUSDT")
    assert len(ingest.lost_minutes(catalog, inst, m)) == 0  # sin nada guardado
    replace_series(catalog, candles_to_bars(m.iloc[100:], inst, INTERVALS["1m"]))
    assert len(ingest.lost_minutes(catalog, inst, m)) == 0  # más largo que lo guardado
    lost = ingest.lost_minutes(catalog, inst, m.drop(index=m.index[500]))
    assert lost.tolist() == [(m.index[500] + pd.Timedelta("1min")).value]
