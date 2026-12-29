"""Tests sin red de la ingesta: horas, lectura, checksums, limpieza e idempotencia."""

import asyncio
import hashlib
import io
import time
import urllib.error
import urllib.request
import zipfile
from email.message import Message
from pathlib import Path
from typing import NoReturn

import pandas as pd
import pytest
from nautilus_trader.model.data import Bar, BarType, FundingRateUpdate
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.data import binance, hyperliquid, ingest
from cayiforge.data import catalog as cat
from cayiforge.data.bars import INTERVALS, bar_type, candles_to_bars, gaps, resample
from cayiforge.data.catalog import upsert

INST = binance.instrument("BTCUSDC")
T0 = pd.Timestamp("2026-01-01", tz="UTC")


def candles(n: int, freq: str = "1min", start: pd.Timestamp = T0) -> pd.DataFrame:
    idx = pd.date_range(start, periods=n, freq=freq, name="open_time")
    price = [100.0 + i for i in range(n)]
    return pd.DataFrame(
        {"open": price, "high": [p + 5 for p in price], "low": [p - 5 for p in price],
         "close": [p + 1 for p in price], "volume": [1.0] * n},
        index=idx,
    )  # fmt: skip


@pytest.mark.parametrize("name", list(INTERVALS))
def test_bars_are_stamped_at_close(name: str) -> None:
    interval = INTERVALS[name]
    (bar,) = candles_to_bars(candles(1, interval.freq), INST, interval)
    close_ns = (T0 + interval.delta).value
    assert bar.ts_event == bar.ts_init == close_ns
    assert bar.bar_type == bar_type(INST, interval)


def test_resample_drops_incomplete_first_bucket() -> None:
    out = resample(candles(13, start=T0 + pd.Timedelta("2min")), INTERVALS["5m"])
    assert list(out.index) == [T0 + pd.Timedelta("5min"), T0 + pd.Timedelta("10min")]


def test_resample_aggregates_and_drops_incomplete_last_bucket() -> None:
    out = resample(candles(12), INTERVALS["5m"])  # 2 tramos completos + 2 minutos de un tercero
    assert list(out.index) == [T0, T0 + pd.Timedelta("5min")]
    first = out.iloc[0]
    assert (first.open, first.high, first.low, first.close, first.volume) == (100, 109, 95, 105, 5)
    bars = candles_to_bars(out, INST, INTERVALS["5m"])
    assert bars[-1].ts_event == (T0 + pd.Timedelta("10min")).value


def test_gaps_reports_missing_bars() -> None:
    idx = candles(10).drop(index=[T0 + pd.Timedelta("4min")]).index
    g = gaps(idx, INTERVALS["1m"])
    assert list(g) == [pd.Timedelta("2min")]


def make_zip(csv: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("BTCUSDC-1m-2026-01-01.csv", csv)
    return buf.getvalue()


ROWS = "1767225600000,1,2,0.5,1.5,10,1767225659999,15,3,5,7,0\n"
HEADER = "open_time,open,high,low,close,volume,close_time,quote_volume,count,"
HEADER += "taker_buy_volume,taker_buy_quote_volume,ignore\n"


@pytest.mark.parametrize("csv", [ROWS, HEADER + ROWS])
def test_parse_klines_with_and_without_header(csv: str) -> None:
    df = binance.parse_klines(make_zip(csv))
    assert list(df.index) == [pd.Timestamp(1767225600000, unit="ms", tz="UTC")]
    assert df.iloc[0].close == 1.5


def test_parse_klines_rejects_other_time_convention() -> None:
    with pytest.raises(ValueError, match="open_time/close_time"):
        binance.parse_klines(make_zip(ROWS.replace("1767225659999", "1767225660000")))


def test_parse_binance_funding() -> None:
    csv = "calc_time,funding_interval_hours,last_funding_rate\n1577836800000,8,-0.00012359\n"
    df = binance.parse_funding(make_zip(csv))
    assert list(df.index) == [pd.Timestamp("2020-01-01", tz="UTC")]
    assert (df.iloc[0].rate, df.iloc[0].interval_h) == (-0.00012359, 8)
    with pytest.raises(ValueError, match="columns"):
        binance.parse_funding(make_zip(csv.replace("calc_time", "time")))


def test_checksum() -> None:
    data = make_zip(ROWS)
    digest = hashlib.sha256(data).hexdigest()
    binance.verify(data, f"{digest}  BTCUSDC-1m-2026-01-01.zip\n")
    with pytest.raises(ValueError, match="mismatch"):
        binance.verify(data + b"x", f"{digest}  BTCUSDC-1m-2026-01-01.zip\n")


def test_available_zips_brackets_the_monthly_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = "data/futures/um/monthly/klines/BTCUSDT/1m/BTCUSDT-1m-"
    monthly = [f"{prefix}2020-01.zip", f"{prefix}2020-02.zip"]

    def list_zips(symbol: str, period: str, name_prefix: str = "") -> list[str]:
        return monthly if period == "monthly" else [f"daily/{name_prefix}"]

    monkeypatch.setattr(binance, "list_zips", list_zips)
    daily = ["daily/BTCUSDT-1m-2019-12", "daily/BTCUSDT-1m-2020-03"]
    assert binance.available_zips("BTCUSDT") == [daily[0], *monthly, daily[1]]
    monthly.append(f"{prefix}2020-03-01.zip")  # una clave que no es de un mensual
    with pytest.raises(ValueError, match="monthly zip"):
        binance.available_zips("BTCUSDT")


def test_hyperliquid_info_retries_on_429_and_always_tries_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors: list[int] = []  # los códigos HTTP con que fallará urlopen antes de responder

    def urlopen(req: urllib.request.Request, timeout: float) -> io.BytesIO:
        assert timeout == hyperliquid.TIMEOUT_S  # sin él, una conexión colgada no acaba nunca
        if errors:
            raise urllib.error.HTTPError(hyperliquid.INFO_URL, errors.pop(), "", Message(), None)
        return io.BytesIO(b"[1]")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    errors[:] = [429, 429]
    assert hyperliquid.info({}, attempts=3) == [1]
    errors[:] = [429, 429]
    with pytest.raises(urllib.error.HTTPError):
        hyperliquid.info({}, attempts=2)
    errors[:] = []
    assert hyperliquid.info({}, attempts=0) == [1]


def test_hyperliquid_instrument_says_why_it_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    class NoNetworkClient:  # lo que devuelve el de Nautilus 1.231.0 sin red: nada, sin error
        async def load_instrument_definitions(self, **_kwargs: bool) -> list:
            return []

    monkeypatch.setattr(hyperliquid.nautilus_pyo3, "HyperliquidHttpClient", NoNetworkClient)
    with pytest.raises(RuntimeError, match="no network"):
        asyncio.run(hyperliquid.instrument())


def test_hyperliquid_drops_synthetic_and_unfinished_candles() -> None:
    day = INTERVALS["1d"]

    def raw(date: str, v: str) -> dict:
        t = int(pd.Timestamp(date, tz="UTC").timestamp() * 1000)
        return {"t": t, "o": "1", "h": "2", "l": "0.5", "c": "1.5", "v": v}

    rows = [raw("2023-02-25", "0"), raw("2023-02-26", "0"), raw("2023-02-27", "3")]
    rows.append(raw("2026-01-01", "3"))  # aún abierta en `now`
    now = pd.Timestamp("2026-01-01 12:00", tz="UTC")
    df = hyperliquid.clean_candles(rows, day, now)
    # El volumen cero solo es sintético antes del corte; un día tranquilo después es real.
    assert [d.strftime("%F") for d in df.index] == ["2023-02-26", "2023-02-27"]


def test_funding_interval_comes_from_the_data() -> None:
    h = 3_600_000
    times = [0, 8 * h, 16 * h, 17 * h, 18 * h, 20 * h, 21 * h]  # 8 h, luego 1 h con un hueco
    records = [{"time": t, "fundingRate": "0.0001"} for t in times]
    updates = hyperliquid.funding_updates(records, INST)
    assert [u.interval for u in updates] == [480, 480, 480, 60, 60, 60, 60]
    assert updates[1].ts_event == updates[1].ts_init == 8 * h * 1_000_000


@pytest.mark.parametrize("cut_h", [43, 40])
def test_hyperliquid_funding_asks_only_for_what_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut_h: int
) -> None:
    # Pedir solo lo nuevo tiene que dejar el catálogo igual que pedir toda la historia, también el
    # intervalo deducido de los registros nuevos. Con el corte en 40 h, lo pedido empieza en el
    # pago de las 16 h, el último cada 8 h: su intervalo solo se sabe mirando el anterior.
    h = 3_600_000
    times = [0, 8 * h, 16 * h, *range(17 * h, 60 * h, h)]  # 8 h, luego 1 h
    times.remove(50 * h)  # un hueco
    history = [{"time": t, "fundingRate": f"0.000{t // h % 9}"} for t in times]
    published = [r for r in history if r["time"] <= cut_h * h]  # lo que ha publicado ya la API
    asked: list[int] = []

    def fake_history(start_ms: int = 0) -> list[dict]:
        asked.append(start_ms)
        return [r for r in published if r["time"] >= start_ms]

    monkeypatch.setattr(hyperliquid, "funding_history", fake_history)
    by_parts = ParquetDataCatalog(str(tmp_path / "by_parts"))
    ingest.ingest_hyperliquid_funding(by_parts, INST)
    ingest.ingest_hyperliquid_funding(by_parts, INST)
    published = history  # la API ha publicado los registros que faltaban
    series = ingest.ingest_hyperliquid_funding(by_parts, INST)
    start = (cut_h - 24) * h  # el último guardado menos un día
    assert asked == [0, start, start]
    whole = ingest.ingest_hyperliquid_funding(ParquetDataCatalog(str(tmp_path / "whole")), INST)
    stored = by_parts.query(FundingRateUpdate, identifiers=[INST.id.value])

    def fields(us: list[FundingRateUpdate]) -> list[tuple]:
        # Leída del catálogo, la tasa llega como texto y no como Decimal (Nautilus 1.231.0).
        return [(u.ts_event, u.ts_init, str(u.rate), u.interval) for u in us]

    assert fields(stored) == fields(series) == fields(whole)
    assert len(whole) == len(history)


def test_upsert_is_idempotent_and_merges(tmp_path: Path) -> None:
    catalog = ParquetDataCatalog(str(tmp_path))
    interval = INTERVALS["1m"]
    ident = str(bar_type(INST, interval))
    first = candles_to_bars(candles(10), INST, interval)
    upsert(catalog, Bar, ident, first)
    upsert(catalog, Bar, ident, first)
    assert len(catalog.bars(bar_types=[ident])) == 10

    later = candles_to_bars(candles(10, start=T0 + pd.Timedelta("5min")), INST, interval)
    upsert(catalog, Bar, ident, later)
    stored = catalog.bars(bar_types=[ident])
    assert len(stored) == 15
    assert [b.ts_event for b in stored] == sorted({b.ts_event for b in first + later})


class Crash(Exception):
    pass


def crash(*_args: object, **_kwargs: object) -> NoReturn:
    raise Crash


@pytest.mark.parametrize("where", ["staging", "after_commit"])
def test_upsert_survives_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    # La historia de Hyperliquid que sale de la ventana de la API no se puede volver a bajar: una
    # ejecución que muere a medias tiene que dejar la serie vieja o la nueva, nunca menos.
    catalog = ParquetDataCatalog(str(tmp_path))
    interval = INTERVALS["1m"]
    ident = str(bar_type(INST, interval))
    old = candles_to_bars(candles(10), INST, interval)
    new = candles_to_bars(candles(10, start=T0 + pd.Timedelta("5min")), INST, interval)
    upsert(catalog, Bar, ident, old)

    with monkeypatch.context() as m:
        if where == "staging":  # muere mientras escribe la serie combinada
            m.setattr(ParquetDataCatalog, "write_data", crash)
        else:  # muere justo tras el punto de commit, antes de borrar el archivo viejo
            m.setattr(cat, "finish", crash)
        with pytest.raises(Crash):
            upsert(catalog, Bar, ident, new)

    if where == "staging":
        assert len(ParquetDataCatalog(str(tmp_path)).bars(bar_types=[ident])) == 10
    upsert(catalog, Bar, ident, [])  # la siguiente ejecución completa lo confirmado
    stored = ParquetDataCatalog(str(tmp_path)).bars(bar_types=[ident])
    assert len(stored) == (10 if where == "staging" else 15)
    assert len(list(tmp_path.rglob("*.parquet*"))) == 1


def test_upsert_refuses_mixed_precision(tmp_path: Path) -> None:
    catalog = ParquetDataCatalog(str(tmp_path))
    interval = INTERVALS["1m"]
    ident = str(bar_type(INST, interval))
    upsert(catalog, Bar, ident, candles_to_bars(candles(3), INST, interval))
    later = candles(3, start=T0 + pd.Timedelta("3min"))
    ts = (later.index.as_unit("ns") + interval.delta).asi8.astype("uint64")
    cols = [later[c].to_numpy(copy=True) for c in ["open", "high", "low", "close", "volume"]]
    bars = Bar.from_raw_arrays_to_list(BarType.from_str(ident), 2, 3, *cols, ts, ts.copy())
    with pytest.raises(ValueError, match="precision"):
        upsert(catalog, Bar, ident, bars)
    assert len(catalog.bars(bar_types=[ident])) == 3


def test_second_ingest_is_locked_out(tmp_path: Path) -> None:
    catalog = ParquetDataCatalog(str(tmp_path))
    with cat.locked(catalog), pytest.raises(SystemExit, match="Another ingest or reconstruct"):
        with cat.locked(catalog):
            pass


def test_ingest_finishes_a_confirmed_rewrite_before_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Nautilus no lee el .new: una ingesta que decidiera con lo viejo borraría lo confirmado.
    catalog = ParquetDataCatalog(str(tmp_path / "data" / "catalog"))
    interval = INTERVALS["1m"]
    ident = str(bar_type(INST, interval))
    upsert(catalog, Bar, ident, candles_to_bars(candles(10), INST, interval))
    later = candles_to_bars(candles(10, start=T0 + pd.Timedelta("5min")), INST, interval)
    with monkeypatch.context() as m:
        m.setattr(cat, "finish", crash)
        with pytest.raises(Crash):
            upsert(catalog, Bar, ident, later)
    assert len(catalog.bars(bar_types=[ident])) == 10
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["ingest", "--source", "hyperliquid"])
    seen: list[int] = []
    monkeypatch.setattr(
        ingest, "ingest_hyperliquid", lambda c, *_: seen.append(len(c.bars(bar_types=[ident])))
    )
    ingest.main()
    assert seen == [15]


@pytest.mark.parametrize(
    "symlinked, allowed, writes",
    [(False, False, True), (True, False, False), (True, True, True)],
)
def test_ingest_refuses_a_symlinked_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, symlinked: bool, allowed: bool, writes: bool
) -> None:
    # Como en un worktree: data/ es un symlink a otro data/, el del principal.
    main_data = tmp_path / "main" / "data"
    main_data.mkdir(parents=True)
    copy = tmp_path / "copy"
    copy.mkdir()
    if symlinked:
        (copy / "data").symlink_to(main_data)
    else:
        (copy / "data").mkdir()
    monkeypatch.chdir(copy)
    argv = ["ingest", "--source", "hyperliquid"] + ["--allow-symlinked-data"] * allowed
    monkeypatch.setattr("sys.argv", argv)
    ingested: list[str] = []
    monkeypatch.setattr(ingest, "ingest_hyperliquid", lambda c, *_: ingested.append(c.path))
    if writes:
        ingest.main()
        assert ingested
        assert (copy / "data" / "catalog" / ".lock").exists()
    else:
        with pytest.raises(SystemExit, match="--allow-symlinked-data"):
            ingest.main()
        assert not ingested
        assert list(main_data.iterdir()) == []  # ni siquiera el .lock


def test_symlink_in_sees_through_dotdot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # mid/../catalog no es ./catalog: el .. sale del destino de mid, real/catalog.
    (tmp_path / "real" / "sub").mkdir(parents=True)
    (tmp_path / "copy").mkdir()
    (tmp_path / "copy" / "mid").symlink_to(tmp_path / "real" / "sub")
    monkeypatch.chdir(tmp_path / "copy")
    assert ingest.symlink_in(Path("mid/../catalog")) == tmp_path / "copy" / "mid"
    assert ingest.symlink_in(Path("catalog")) is None
