"""La reconstrucción del 1m con trades de CHD: archivos raros fuera, velas exactas, nada pisado."""

import io
import json
import os
from decimal import Decimal
from pathlib import Path
from typing import NoReturn

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from nautilus_trader.model.data import Bar
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.data import binance, chd, ledger, reconstruct
from cayiforge.data import catalog as cat
from cayiforge.data.bars import INTERVALS, candles_to_bars
from cayiforge.data.catalog import (
    finish_pending,
    remove_bars,
    replace_instrument,
    replace_series,
    upsert,
)
from cayiforge.data.chd import HOUR, MINUTE, Trades, Unusable
from cayiforge.data.recorded import Candle

H0 = int(pd.Timestamp("2026-11-07 15:00", tz="UTC").timestamp() * 1000)


def trade(
    ms: int, price: str = "100.0", size: str = "0.1", trade_id: int = 0, **kw: object
) -> dict:
    """Un trade de CHD con trade_time `ms`, recibido 300 ms después."""
    row = {"received_time": (ms + 300) * 1_000_000, "event_time": ms, "symbol": "BTC",
           "trade_id": trade_id or ms, "price": price, "quantity": size, "trade_time": ms,
           "is_buyer_maker": False, "order_type": "market"}  # fmt: skip
    return row | kw


def write(folder: Path, hour: int, rows: list[dict], schema: pa.Schema = chd.SCHEMA) -> Path:
    """Escribe un parquet de CHD de la hora `hour` (en ms), con nombre <día>_<hora>.parquet."""
    path = folder / f"{pd.Timestamp(hour, unit='ms', tz='UTC'):%Y-%m-%d_%H}.parquet"
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), path)
    return path


def hour_of_trades(hour: int, minutes: range = range(60)) -> list[dict]:
    """Dos trades por minuto de la hora `hour`, a los 1 y 30 s: a 100 + m más 0,1 y 0,3."""
    return [
        trade(hour + m * MINUTE + s * 1000, f"{100 + m}.{s}", "0.25", hour + m * MINUTE + s)
        for m in minutes
        for s in (1, 30)
    ]


def test_file_hour_comes_from_either_name() -> None:
    """La hora sale del nombre de CHD (<día>/<hora>/BTC_trades.parquet) o del de las muestras."""
    assert chd.file_hour(Path("x/2026-11-07/15/BTC_trades.parquet")) == H0
    assert chd.file_hour(Path("/tmp/2026-11-07_15.parquet")) == H0
    assert chd.file_hour(Path("dl/2026-11-07_15.bin")) == H0
    for bad in ("2026-11-07_24.parquet", "2026-13-07_15.parquet", "trades.parquet"):
        with pytest.raises(Unusable):
            chd.file_hour(Path(bad))


def test_reads_a_good_file_and_counts_a_repeated_trade_once(tmp_path: Path) -> None:
    """Un trade repetido idéntico (aunque se recibiera otra vez) cuenta una vez."""
    rows = hour_of_trades(H0, range(2))
    again = rows[0] | {"received_time": rows[0]["received_time"] + 5_000_000}
    f = chd.read_file(write(tmp_path, H0, [*rows, again]))
    assert f.hour == H0
    assert len(f.trades) == 4
    assert f.trades[0] == (H0 + 1000, Decimal("100.1"), Decimal("0.25"))


@pytest.mark.parametrize(
    "change",
    [
        {"symbol": "ETH"},
        {"price": "1e5"},
        {"price": "-1"},
        {"price": "0.0"},
        {"price": "١٠٠"},  # dígitos que no son ASCII
        {"price": "1" * 40},
        {"quantity": ""},
        {"quantity": "0"},
        {"event_time": H0 + 1},
        {"received_time": (H0 - 1) * 1_000_000},  # recibido antes de la hora del archivo
        {"received_time": (H0 + HOUR) * 1_000_000},  # o después
        {"trade_time": H0 + 1000 - chd.MAX_LAG_MS - 1, "event_time": H0 + 1000 - 120_001},
        {"trade_time": H0 + 30_000, "event_time": H0 + 30_000},  # posterior a recibirlo
    ],
)
def test_rejects_an_impossible_trade(tmp_path: Path, change: dict) -> None:
    """Un solo trade imposible deja fuera el archivo entero."""
    rows = [trade(H0 + 1000) | {"received_time": (H0 + 1000) * 1_000_000}, trade(H0 + 2000)]
    rows[0] |= change
    with pytest.raises(Unusable):
        chd.read_file(write(tmp_path, H0, rows))


def test_rejects_a_trade_id_repeated_with_other_data(tmp_path: Path) -> None:
    """El mismo trade_id con otro precio: no se sabe cuál es el bueno."""
    rows = [trade(H0 + 1000, trade_id=7), trade(H0 + 1000, "100.5", trade_id=7)]
    with pytest.raises(Unusable, match="twice"):
        chd.read_file(write(tmp_path, H0, rows))


def test_rejects_other_schemas_other_files_and_big_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otro esquema, un archivo que no es parquet o uno que pasa los topes no se leen."""
    other = pa.schema([f.with_type(pa.float64()) if f.name == "price" else f
                       for f in chd.SCHEMA])  # fmt: skip
    rows = [trade(H0 + 1000) | {"price": 100.0}]
    with pytest.raises(Unusable, match="schema"):
        chd.read_file(write(tmp_path, H0, rows, other))
    junk = tmp_path / "2026-11-07_16.parquet"
    junk.write_bytes(b"PAR1 not really")
    with pytest.raises(Unusable, match="parquet"):
        chd.read_file(junk)
    wide = pa.schema([pa.field(f"column_{i:04}_" + "x" * 50, pa.int64()) for i in range(200)])
    with pytest.raises(Unusable, match="schema") as wide_error:
        chd.read_file(write(tmp_path, H0 + HOUR, [], wide))
    assert len(str(wide_error.value)) < 400  # va al registro: un esquema hostil no lo infla
    path = write(tmp_path, H0, hour_of_trades(H0, range(3)))
    monkeypatch.setattr(chd, "MAX_ROWS", 5)
    with pytest.raises(Unusable, match="too big"):
        chd.read_file(path)
    monkeypatch.setattr(chd, "MAX_FILE_BYTES", 100)
    with pytest.raises(Unusable, match="bytes"):
        chd.read_file(path)


def test_load_drops_clashing_files_and_keeps_the_rest(tmp_path: Path) -> None:
    """Dos archivos con un trade_id distinto se descartan los dos; uno idéntico cuenta una vez."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first = hour_of_trades(H0)
    late = trade(H0 + HOUR - 100, "200.0", trade_id=99) | {
        "received_time": (H0 + HOUR + 200) * 1_000_000
    }
    second = [late, *hour_of_trades(H0 + HOUR)]
    paths = [write(tmp_path / "a", H0, first), write(tmp_path / "a", H0 + HOUR, second)]
    trades = chd.load(paths)
    assert not trades.rejected
    assert trades.hours == {H0, H0 + HOUR}
    assert trades.trades[120].price == Decimal("200.0")  # el del último ms de la primera hora
    clash = [trade(H0 + 2 * HOUR + 1000, trade_id=first[0]["trade_id"])]
    paths.append(write(tmp_path / "a", H0 + 2 * HOUR, clash))
    trades = chd.load(paths)
    assert set(trades.rejected) == {paths[0], paths[2]}
    assert trades.hours == {H0 + HOUR}
    same = [trade(H0 + 2 * HOUR + 1000)]
    twin = write(tmp_path / "b", H0 + 2 * HOUR, same)
    trades = chd.load([paths[1], twin, write(tmp_path / "a", H0 + 2 * HOUR, same)])
    assert set(trades.rejected) == {twin, tmp_path / "a" / twin.name}  # la misma hora dos veces
    trades = chd.load([paths[1], paths[1]])  # el mismo archivo dos veces: se lee una
    assert (len(trades.used), trades.rejected) == (1, {})


def test_load_counts_a_trade_repeated_across_files_once(tmp_path: Path) -> None:
    """Un trade igual en el archivo de su hora y en el de la siguiente cuenta una vez."""
    t = trade(H0 + HOUR - 100) | {"received_time": (H0 + HOUR - 50) * 1_000_000}
    again = t | {"received_time": (H0 + HOUR + 50) * 1_000_000}
    trades = chd.load([write(tmp_path, H0, [t]), write(tmp_path, H0 + HOUR, [again])])
    assert (len(trades.trades), trades.repeated) == (1, 1)


def test_covered_needs_every_file_a_trade_can_be_in() -> None:
    """Un minuto está entero solo con todos los archivos donde pueden estar sus trades."""
    trades = Trades([], {H0, H0 + HOUR})
    assert not trades.covered(H0)  # sus trades pueden haberse recibido en la hora anterior
    assert trades.covered(H0 + MINUTE)
    assert trades.covered(H0 + HOUR + 57 * MINUTE)
    assert not trades.covered(H0 + HOUR + 58 * MINUTE)  # o en la siguiente


def test_minutes_follow_the_file_order_within_a_millisecond() -> None:
    """Con varios trades en el mismo ms, la apertura y el cierre los da el orden del archivo."""
    trades = [
        chd.Trade(H0, Decimal("101"), Decimal("0.1")),
        chd.Trade(H0, Decimal("100"), Decimal("0.2")),
        chd.Trade(H0 + 59_999, Decimal("103"), Decimal("0.3")),
        chd.Trade(H0 + 59_999, Decimal("102"), Decimal("0.00001")),
        chd.Trade(H0 + MINUTE, Decimal("104"), Decimal("1")),
    ]
    minutes = chd.build_minutes(trades)
    assert minutes[H0] == Candle("101", "103", "100", "102", "0.60001", 4)
    assert minutes[H0 + MINUTE] == Candle("104", "104", "104", "104", "1", 1)
    assert chd.ambiguous_minutes(trades) == {H0}


def test_load_keeps_the_file_order_within_a_millisecond(tmp_path: Path) -> None:
    """Dentro del mismo ms manda el orden del archivo, y entre archivos, la hora del archivo.

    En el archivo suben y entre archivos bajan: ordenar por precio, en cualquier sentido, se nota.
    """
    ms = H0 + HOUR - 100
    rows = [trade(ms - 1000, "100", trade_id=1), trade(ms - 1000, "101", trade_id=2)]
    early = trade(ms, "103", trade_id=3) | {"received_time": (H0 + HOUR - 50) * 1_000_000}
    late = trade(ms, "102", trade_id=4) | {"received_time": (H0 + HOUR + 50) * 1_000_000}
    # En orden inverso: el de la hora lo pone load, no quien lo llama.
    trades = chd.load([write(tmp_path, H0 + HOUR, [late]), write(tmp_path, H0, [*rows, early])])
    assert [t.price for t in trades.trades] == [Decimal(p) for p in ("100", "101", "103", "102")]
    minute = chd.build_minutes(trades.trades)[ms // MINUTE * MINUTE]
    assert (minute.open, minute.close) == ("100", "102")


def candles_of(trades: Trades) -> dict[int, Candle]:
    """Las velas de 1m de esos trades: las que tendría el catálogo si no le faltara nada."""
    return chd.build_minutes(trades.trades)


def official_5m(minutes: dict[int, Candle]) -> dict[int, dict]:
    """Las 5m de la API que salen de esos minutos, calculadas aparte del módulo."""
    spans: dict[int, list[Candle]] = {}
    for t in sorted(minutes):
        spans.setdefault(t // (5 * MINUTE) * 5 * MINUTE, []).append(minutes[t])
    return {
        t: {"t": t, "o": ms[0].open, "h": str(max(Decimal(m.high) for m in ms)),
            "l": str(min(Decimal(m.low) for m in ms)), "c": ms[-1].close,
            "v": str(sum(Decimal(m.volume) for m in ms)), "n": sum(m.trades for m in ms)}
        for t, ms in spans.items()
    }  # fmt: skip


@pytest.fixture
def two_hours(tmp_path: Path) -> Trades:
    """Dos horas de trades sintéticos, de las 15:00 a las 17:00 del 2026-11-07."""
    return chd.load(
        [
            write(tmp_path, H0, hour_of_trades(H0)),
            write(tmp_path, H0 + HOUR, hour_of_trades(H0 + HOUR)),
        ]
    )


def test_reconstruct_only_fills_what_is_missing_and_checks_every_span(two_hours: Trades) -> None:
    """Los minutos que faltan salen de CHD; los del catálogo no cambian; cada 5m se compara."""
    truth = candles_of(two_hours)
    api = official_5m(truth)
    catalog_5m = {t: Candle(c["o"], c["h"], c["l"], c["c"], c["v"], 0) for t, c in api.items()}
    hole = range(H0 + 18 * MINUTE, H0 + 33 * MINUTE, MINUTE)  # de 15:18 a 15:32
    catalog_1m = {t: c for t, c in truth.items() if t not in hole}
    stored = H0 + 40 * MINUTE  # una vela del catálogo distinta de la de CHD: se queda
    catalog_1m[stored] = catalog_1m[stored]._replace(volume="9")
    report = reconstruct.reconstruct(two_hours, catalog_1m, catalog_5m, api)
    assert set(report.candidates) == set(hole)
    assert report.gaps == [[hole[0], hole[-1]]]
    assert report.uncovered == 0
    assert list(report.differ) == [stored]
    assert len(report.spans) == 4  # 15:15, 15:20, 15:25 y 15:30
    for span in report.spans:
        assert all(reconstruct.acceptable(c) for c in span.comparisons)
        assert [c.against for c in span.comparisons] == ["API", "catalog"]
    edge = report.spans[0]  # 15:15: tres minutos del catálogo y dos de CHD
    assert (edge.from_catalog, edge.from_trades, edge.empty) == (3, 2, 0)
    assert edge.comparisons[0].trades_checked is True
    lines = reconstruct.report_lines(report)
    assert any("4 of 4 spans, 15 minutes" in line for line in lines)


def test_reconstruct_says_which_field_differs_and_by_how_much(two_hours: Trades) -> None:
    """Un tramo con trades de menos en CHD: volumen y operaciones, con su diferencia."""
    truth = candles_of(two_hours)
    api = official_5m(truth)
    hole = H0 + 20 * MINUTE
    api[hole] |= {"v": str(Decimal(api[hole]["v"]) + Decimal("0.5")), "n": api[hole]["n"] + 2}
    catalog_1m = {t: c for t, c in truth.items() if not hole <= t < hole + 5 * MINUTE}
    report = reconstruct.reconstruct(two_hours, catalog_1m, {}, api)
    (span,) = report.spans
    (cmp,) = span.comparisons
    assert cmp.diffs == {"volume": (Decimal("2.50"), Decimal("3.00")), "trades": (10, 12)}
    assert not reconstruct.acceptable(cmp)
    assert span.missing == ["catalog"]
    assert str(cmp) == "API: volume 2.50 vs 3.00 (-0.50), trades 10 vs 12 (-2)"


def test_reconstruct_warns_when_the_officials_disagree(two_hours: Trades) -> None:
    """Si la 5m de la API y la del catálogo difieren, se avisa aparte."""
    truth = candles_of(two_hours)
    api = official_5m(truth)
    catalog_5m = {t: Candle(c["o"], c["h"], c["l"], c["c"], c["v"], 0) for t, c in api.items()}
    hole = H0 + 20 * MINUTE
    catalog_5m[hole] = catalog_5m[hole]._replace(high="999")
    catalog_1m = {t: c for t, c in truth.items() if t != hole}
    (span,) = reconstruct.reconstruct(two_hours, catalog_1m, catalog_5m, api).spans
    assert span.officials_differ is not None
    assert list(span.officials_differ.diffs) == ["high"]


def test_trades_of_a_catalog_minute_are_unknown_if_chd_disagrees(two_hours: Trades) -> None:
    """Las operaciones de un minuto del catálogo son las de CHD solo si su vela coincide."""
    truth = candles_of(two_hours)
    hole = H0 + 22 * MINUTE
    catalog_1m = {t: c for t, c in truth.items() if t != hole}
    catalog_1m[hole - MINUTE] = catalog_1m[hole - MINUTE]._replace(close="100.0")
    (span,) = reconstruct.reconstruct(two_hours, catalog_1m, {}, official_5m(truth)).spans
    (cmp,) = span.comparisons
    assert cmp.trades_checked is False
    assert "trades" not in cmp.diffs


def test_a_span_with_only_the_volume_wrong_is_not_filled(two_hours: Trades) -> None:
    """El volumen cuenta como los precios: el tramo real de 01:15 solo fallaba en él."""
    truth = candles_of(two_hours)
    api = official_5m(truth)
    hole = H0 + 20 * MINUTE
    api[hole]["v"] = str(Decimal(api[hole]["v"]) + Decimal("0.00001"))
    catalog_5m = {t: Candle(c["o"], c["h"], c["l"], c["c"], c["v"], 0) for t, c in api.items()}
    catalog_1m = {t: c for t, c in truth.items() if t != hole}
    report = reconstruct.reconstruct(two_hours, catalog_1m, catalog_5m, api)
    (span,) = report.spans
    assert [list(c.diffs) for c in span.comparisons] == [["volume"], ["volume"]]
    assert not reconstruct.fillable(span)
    assert reconstruct.to_fill(report) == {}


def test_a_span_whose_trades_are_unknown_is_not_filled(two_hours: Trades) -> None:
    """Si CHD da mal un minuto del catálogo del tramo, su n no se sabe: no se rellena.

    Aunque precios y volumen cuadren (los de ese minuto salen del catálogo), a ese archivo le
    pueden faltar trades también en los minutos que se rellenarían.
    """
    real = candles_of(two_hours)
    hole = H0 + 22 * MINUTE
    wrong = hole - MINUTE  # en el catálogo, con más volumen que en CHD
    real[wrong] = real[wrong]._replace(volume=str(Decimal(real[wrong].volume) + 1))
    api = official_5m(real)
    catalog_5m = {t: Candle(c["o"], c["h"], c["l"], c["c"], c["v"], 0) for t, c in api.items()}
    catalog_1m = {t: c for t, c in real.items() if t != hole}
    report = reconstruct.reconstruct(two_hours, catalog_1m, catalog_5m, api)
    (span,) = report.spans
    assert [c.diffs for c in span.comparisons] == [{}, {}]
    assert span.comparisons[0].trades_checked is False
    assert not reconstruct.fillable(span)
    assert reconstruct.to_fill(report) == {}


def test_fillable_needs_the_officials_to_agree() -> None:
    """Exacto contra las dos no basta si ellas dos difieren (la regla, aunque hoy no se dé).

    Con las comparaciones de `reconstruct` no puede pasar: si el tramo da exacto las dos, las
    dos coinciden. Se comprueba con un tramo hecho a mano, por si cambia cómo se comparan.
    """
    exact = [reconstruct.Comparison("API", {}, True), reconstruct.Comparison("catalog", {}, None)]
    good = reconstruct.Span(H0, 0, 5, 0, exact, [], None)
    assert reconstruct.fillable(good)
    differ = reconstruct.Comparison("API vs catalog", {"high": (Decimal(1), Decimal(2))}, None)
    assert not reconstruct.fillable(reconstruct.Span(H0, 0, 5, 0, exact, [], differ))


def test_only_minutes_inside_the_catalog_series_are_candidates(two_hours: Trades) -> None:
    """Antes de la primera vela del catálogo o tras la última no falta nada: no se inventa."""
    truth = candles_of(two_hours)
    inside = range(H0 + 10 * MINUTE, H0 + 100 * MINUTE)
    hole = range(H0 + 40 * MINUTE, H0 + 45 * MINUTE, MINUTE)
    catalog_1m = {t: c for t, c in truth.items() if t in inside and t not in hole}
    report = reconstruct.reconstruct(two_hours, catalog_1m, {}, official_5m(truth))
    assert set(report.candidates) == set(hole)


def test_api_candles_drops_the_ones_not_settled_yet() -> None:
    """Una 5m de la API cerrada hace menos de `SETTLE` aún puede cambiar: no se valida con ella."""
    now = pd.Timestamp(H0 + HOUR, unit="ms", tz="UTC")
    settled = int((now - reconstruct.SETTLE).timestamp() * 1000) - 5 * MINUTE
    response = json.dumps([{"t": settled}, {"t": settled + 5 * MINUTE}]).encode()
    assert list(reconstruct.api_candles(response, INTERVALS["5m"], now)) == [settled]


def test_minutes_without_trades_are_reported_and_left_empty(tmp_path: Path) -> None:
    """Un minuto que falta y sin trades en CHD no se inventa: el tramo lo dice."""
    rows = hour_of_trades(H0, range(10)) + hour_of_trades(H0, range(11, 60))
    trades = chd.load([write(tmp_path, H0, rows), write(tmp_path, H0 + HOUR, [])])
    report = reconstruct.reconstruct(trades, candles_of(trades), {}, None)
    assert report.no_trades == [H0 + 10 * MINUTE]
    assert report.uncovered == 0
    assert not report.spans


def test_catalog_candles_reads_bars_by_opening(tmp_path: Path) -> None:
    """Las barras del catálogo (marcadas al cierre) vuelven como velas por apertura."""
    inst = binance.instrument("BTCUSDC")
    interval = INTERVALS["1m"]
    df = pd.DataFrame(
        {"open": [100.1, 101.0], "high": [102.0, 103.0], "low": [99.5, 100.0],
         "close": [101.0, 102.5], "volume": [1.5, 0.25]},
        index=pd.DatetimeIndex([pd.Timestamp(H0, unit="ms", tz="UTC"),
                                pd.Timestamp(H0 + MINUTE, unit="ms", tz="UTC")]),
    )  # fmt: skip
    catalog = ParquetDataCatalog(str(tmp_path))
    upsert(catalog, Bar, str(candles_to_bars(df, inst, interval)[0].bar_type),
           candles_to_bars(df, inst, interval))  # fmt: skip
    found = reconstruct.catalog_candles(catalog, str(inst.id), interval)
    assert list(found) == [H0, H0 + MINUTE]
    assert reconstruct.same(found[H0], Candle("100.1", "102", "99.5", "101", "1.5", 0))
    assert reconstruct.same(found[H0 + MINUTE], Candle("101", "103", "100", "102.5", "0.25", 0))
    assert {c.trades for c in found.values()} == {0}


def test_main_needs_a_mode(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Sin --dry-run, --apply ni --revoke-reconstructed, o con --offline sin --dry-run, nada."""
    monkeypatch.setattr("sys.argv", ["reconstruct", str(tmp_path / "2026-11-07_15.parquet")])
    with pytest.raises(SystemExit) as exit_info:
        reconstruct.main()
    assert exit_info.value.code == 2
    monkeypatch.setattr("sys.argv", ["reconstruct", "--apply", "--offline", "x_00.bin"])
    with pytest.raises(SystemExit) as exit_info:
        reconstruct.main()
    assert exit_info.value.code == 2  # --apply siempre valida con la API


def test_main_takes_at_most_max_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Más de `chd.MAX_FILES` archivos no se leen: cada uno puede retener decenas de MB."""
    hours = range(H0, H0 + (chd.MAX_FILES + 1) * HOUR, HOUR)
    files = [str(tmp_path / f"{pd.Timestamp(h, unit='ms', tz='UTC'):%Y-%m-%d_%H}.parquet")
             for h in hours]  # fmt: skip
    monkeypatch.setattr("sys.argv", ["reconstruct", "--dry-run", "--offline", *files])
    with pytest.raises(SystemExit) as exit_info:
        reconstruct.main()
    assert exit_info.value.code == 2


def test_main_dry_run_offline_prints_the_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """En seco y sin red: informa y no escribe nada en el catálogo."""
    path = write(tmp_path, H0, hour_of_trades(H0))
    catalog = tmp_path / "catalog"
    catalog.mkdir()
    monkeypatch.setattr(
        "sys.argv",
        ["reconstruct", "--dry-run", "--offline", "--catalog", str(catalog), str(path)],
    )
    reconstruct.main()
    out = capsys.readouterr().out
    assert "files: 1 used, 0 rejected" in out
    assert "--apply would not refuse; what it would write needs the API's 5m" in out
    assert out.endswith("DRY RUN: nothing written\n")
    assert list(catalog.iterdir()) == []


def test_minutes_without_all_their_files_are_not_candidates(
    tmp_path: Path, two_hours: Trades
) -> None:
    """Sin el archivo de la hora siguiente, los últimos minutos de una hora no se reconstruyen."""
    hole = range(H0 + 56 * MINUTE, H0 + HOUR + 4 * MINUTE, MINUTE)  # de 15:56 a 16:03
    catalog_1m = {t: c for t, c in candles_of(two_hours).items() if t not in hole}
    (tmp_path / "alone").mkdir()
    first_hour = chd.load([write(tmp_path / "alone", H0, hour_of_trades(H0))])
    report = reconstruct.reconstruct(first_hour, catalog_1m, {}, None)
    # Un trade de las 15:58 pudo recibirse a las 16:00, en el archivo que falta.
    assert list(report.candidates) == [H0 + 56 * MINUTE, H0 + 57 * MINUTE]
    assert report.uncovered == len(hole) - 2


INST = binance.instrument("BTCUSDC")  # el de Hyperliquid se pide a la red
NOW = pd.Timestamp(H0 + 24 * HOUR, unit="ms", tz="UTC")


def write_series(catalog: ParquetDataCatalog, candles: dict[int, Candle], interval: str) -> None:
    """Guarda velas en el catálogo como barras del instrumento de prueba."""
    bars = candles_to_bars(reconstruct.candles_frame(candles), INST, INTERVALS[interval])
    upsert(catalog, Bar, str(bars[0].bar_type), bars)


@pytest.fixture
def setup(
    tmp_path: Path, two_hours: Trades, monkeypatch: pytest.MonkeyPatch
) -> tuple[ParquetDataCatalog, Path, dict[int, Candle], bytes, range]:
    """Un catálogo con un hueco de 15:18 a 15:32, sus 5m oficiales y la respuesta de la API.

    En la API, la 5m de 15:25 trae una operación de más: ese tramo no cuadra.
    """
    monkeypatch.setattr(reconstruct, "INSTRUMENT_ID", str(INST.id))
    truth = candles_of(two_hours)
    hole = range(H0 + 18 * MINUTE, H0 + 33 * MINUTE, MINUTE)
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    replace_instrument(catalog, INST)
    write_series(catalog, {t: c for t, c in truth.items() if t not in hole}, "1m")
    api = official_5m(truth)
    write_series(
        catalog,
        {t: Candle(c["o"], c["h"], c["l"], c["c"], c["v"], 0) for t, c in api.items()},
        "5m",
    )
    api[H0 + 25 * MINUTE]["n"] += 1
    response = json.dumps(list(api.values())).encode()
    return catalog, tmp_path / "raw" / "hyperliquid", truth, response, hole


def apply_now(
    catalog: ParquetDataCatalog, archive: Path, files: list[Path], response: bytes
) -> list[int]:
    """Lo que hace `--apply`: el informe con el catálogo de ahora, y escribir."""
    trades, report = reconstruct.build(catalog, files, response, NOW)
    return reconstruct.apply(catalog, archive, trades, report, response, NOW)


def stored_1m(catalog: ParquetDataCatalog) -> dict[int, Candle]:
    """Las velas de 1m del catálogo de prueba."""
    return reconstruct.catalog_candles(catalog, str(INST.id), INTERVALS["1m"])


def test_apply_fills_only_exact_spans_once_and_revoke_undoes_it(
    setup: tuple[ParquetDataCatalog, Path, dict[int, Candle], bytes, range], tmp_path: Path
) -> None:
    """Rellena los tramos que cuadran con las dos 5m, deja el otro como hueco, y se revoca."""
    catalog, archive, truth, response, hole = setup
    files = sorted(tmp_path.glob("*.parquet"))
    before = stored_1m(catalog)
    filled = apply_now(catalog, archive, files, response)
    bad = set(range(H0 + 25 * MINUTE, H0 + 30 * MINUTE, MINUTE))
    assert set(filled) == set(hole) - bad
    after = stored_1m(catalog)
    assert set(after) == set(before) | set(filled)
    assert all(reconstruct.same(after[t], truth[t]) for t in filled)
    assert all(after[t] == before[t] for t in before)  # nada de lo que estaba cambia
    (record,) = ledger.read(archive / reconstruct.LOG)
    assert record["event"] == "filled"
    assert record["filled"] == ledger.ranges(filled, MINUTE)
    assert [s["filled"] for s in record["spans"]] == [True, True, False, True]
    assert record["spans"][2]["against"]["API"]["diffs"] == {"trades": ["10", "11"]}
    evidence = sorted(p.name for p in (archive / reconstruct.EVIDENCE).iterdir())
    assert [f[0] for f in record["files"]] + [record["official"]["api"][0]] == evidence
    assert all(not os.access(archive / reconstruct.EVIDENCE / n, os.W_OK) for n in evidence)
    # Otra vez: nada que escribir, ni evidencia ni registro nuevos.
    assert apply_now(catalog, archive, files, response) == []
    assert len(ledger.read(archive / reconstruct.LOG)) == 1
    # Revocar deja el catálogo como estaba, y se puede volver a rellenar.
    answers = iter(["REVOKE", "a test"])
    assert reconstruct.revoke(catalog, archive, NOW, lambda _: next(answers))
    assert stored_1m(catalog) == before
    assert (
        reconstruct.reconstructed(archive, str(reconstruct.bar_type(INST, INTERVALS["1m"]))) == {}
    )
    assert set(apply_now(catalog, archive, files, response)) == set(filled)
    assert len(ledger.read(archive / reconstruct.LOG)) == 3


class Cut(Exception):
    """Un corte provocado en mitad de una escritura."""


def cut(*_args: object, **_kwargs: object) -> NoReturn:
    """Corta: sustituye a la función tras la que se quiere el corte."""
    raise Cut


def main_with(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, args: list[str], response: bytes
) -> None:
    """Lanza reconstruct.main sobre el catálogo de `setup`, con `response` como 5m de la API."""
    monkeypatch.setattr(reconstruct.hyperliquid, "candle_snapshot", lambda *_: response)
    where = ["--catalog", str(tmp_path / "catalog"), "--raw", str(tmp_path / "raw")]
    monkeypatch.setattr("sys.argv", ["reconstruct", *args, *where])
    reconstruct.main()


def confirm_unfinished(catalog: ParquetDataCatalog, series: list[Bar]) -> None:
    """Deja `series` confirmada (su .new) pero sin terminar, como tras un corte."""
    with pytest.MonkeyPatch.context() as m:
        m.setattr(cat, "finish", cut)
        with pytest.raises(Cut):
            replace_series(catalog, series)


def test_apply_keeps_what_another_write_confirmed(
    setup: tuple[ParquetDataCatalog, Path, dict[int, Candle], bytes, range],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Con un .new pendiente, --apply decide con él: no borra la barra que trae."""
    catalog, _, _, response, hole = setup
    later = H0 + 3 * HOUR
    extra = Candle("150", "151", "149", "150", "1", 0)
    new = candles_to_bars(reconstruct.candles_frame({later: extra}), INST, INTERVALS["1m"])
    identifier = str(reconstruct.bar_type(INST, INTERVALS["1m"]))
    confirm_unfinished(catalog, [*catalog.bars(bar_types=[identifier]), *new])
    files = [str(p) for p in sorted(tmp_path.glob("*.parquet"))]
    main_with(monkeypatch, tmp_path, ["--apply", *files], response)
    stored = stored_1m(catalog)
    assert later in stored
    assert set(hole) - set(range(H0 + 25 * MINUTE, H0 + 30 * MINUTE, MINUTE)) <= set(stored)


def test_revoke_after_a_cut_apply_removes_what_it_wrote(
    setup: tuple[ParquetDataCatalog, Path, dict[int, Candle], bytes, range],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Un --apply cortado tras confirmar: revocar ve sus barras en el catálogo y las quita."""
    catalog, archive, _, response, _ = setup
    before = stored_1m(catalog)
    with monkeypatch.context() as m:
        m.setattr(cat, "finish", cut)
        with pytest.raises(Cut):
            apply_now(catalog, archive, sorted(tmp_path.glob("*.parquet")), response)
    (filled,) = ledger.read(archive / reconstruct.LOG)
    monkeypatch.setattr("sys.stdin", io.StringIO("REVOKE\na test\n"))
    main_with(monkeypatch, tmp_path, ["--revoke-reconstructed"], response)
    revoked = ledger.read(archive / reconstruct.LOG)[-1]
    assert (revoked["removed"], revoked["gone"]) == (filled["filled"], [])
    finish_pending(catalog)
    assert stored_1m(catalog) == before


def test_main_says_why_there_is_nothing_to_fill(
    setup: tuple[ParquetDataCatalog, Path, dict[int, Candle], bytes, range],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Si nada cuadra, o si se repite tras rellenar, lo dice sin dar a entender otra cosa."""
    _, _, _, response, _ = setup
    files = [str(p) for p in sorted(tmp_path.glob("*.parquet"))]
    wrong = json.dumps([c | {"n": c["n"] + 1} for c in json.loads(response)]).encode()
    main_with(monkeypatch, tmp_path, ["--apply", *files], wrong)
    nothing = "nothing to fill: no missing minute is in a span that passes the check\n"
    assert capsys.readouterr().out.endswith(nothing)
    main_with(monkeypatch, tmp_path, ["--apply", *files], response)
    assert "FILLED 10 bars" in capsys.readouterr().out
    main_with(monkeypatch, tmp_path, ["--apply", *files], response)
    assert capsys.readouterr().out.endswith(nothing)


def test_dry_run_says_what_apply_would_do(
    setup: tuple[ParquetDataCatalog, Path, dict[int, Candle], bytes, range],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """El dry-run dice si --apply se negaría, y si no, cuántos minutos escribiría."""
    _, archive, _, response, _ = setup
    files = [str(p) for p in sorted(tmp_path.glob("*.parquet"))]
    main_with(monkeypatch, tmp_path, ["--dry-run", *files], response)
    assert "\n--apply would write 10 minutes\nDRY RUN" in capsys.readouterr().out
    (tmp_path / "junk").mkdir()
    junk = tmp_path / "junk" / "2026-11-07_17.parquet"
    junk.write_bytes(b"PAR1 not really")
    main_with(monkeypatch, tmp_path, ["--dry-run", *files, str(junk)], response)
    out = capsys.readouterr().out
    assert "\n--apply would refuse: 1 CHD files rejected (REJECTED above)\nDRY RUN" in out
    assert not archive.exists()


def test_reconstructed_until_gives_the_record_as_it_was_then(
    setup: tuple[ParquetDataCatalog, Path, dict[int, Candle], bytes, range], tmp_path: Path
) -> None:
    """Con `until`, solo lo anotado hasta ese instante, incluido; sin él, lo de hoy."""
    catalog, archive, _, response, _ = setup
    filled = apply_now(catalog, archive, sorted(tmp_path.glob("*.parquet")), response)
    later = NOW + pd.Timedelta(hours=1)
    answers = iter(["REVOKE", "a test"])
    assert reconstruct.revoke(catalog, archive, later, lambda _: next(answers))
    identifier = str(reconstruct.bar_type(INST, INTERVALS["1m"]))
    second = pd.Timedelta(seconds=1)

    def seen_at(t: pd.Timestamp) -> set[int]:
        return set(reconstruct.reconstructed(archive, identifier, until=t))

    assert seen_at(NOW - second) == set()  # antes del relleno
    assert seen_at(NOW) == seen_at(later - second) == set(filled)  # la revocación, aún no
    assert seen_at(later) == set()
    assert reconstruct.reconstructed(archive, identifier) == {}


def test_revoke_leaves_a_bar_that_changed_and_needs_the_word(
    setup: tuple[ParquetDataCatalog, Path, dict[int, Candle], bytes, range], tmp_path: Path
) -> None:
    """Una barra reconstruida que ha cambiado no se quita; sin la palabra, nada."""
    catalog, archive, _, response, hole = setup
    filled = apply_now(catalog, archive, sorted(tmp_path.glob("*.parquet")), response)
    identifier = str(reconstruct.bar_type(INST, INTERVALS["1m"]))
    assert not reconstruct.revoke(catalog, archive, NOW, lambda _: "no")
    assert len(stored_1m(catalog)) == len(filled) + 120 - len(hole)
    moved = filled[0]
    old = stored_1m(catalog)[moved]
    remove_bars(catalog, identifier, {(moved + MINUTE) * 1_000_000})
    write_series(catalog, {moved: old._replace(close=old.low)}, "1m")
    answers = iter(["REVOKE", "a test"])
    assert reconstruct.revoke(catalog, archive, NOW, lambda _: next(answers))
    assert set(stored_1m(catalog)) & set(filled) == {moved}
    assert list(reconstruct.reconstructed(archive, identifier)) == [moved]
    assert ledger.read(archive / reconstruct.LOG)[-1]["changed"] == [[moved, moved]]


def test_apply_needs_both_officials(
    setup: tuple[ParquetDataCatalog, Path, dict[int, Candle], bytes, range], tmp_path: Path
) -> None:
    """Sin la 5m de la API de un tramo, ese tramo no se rellena."""
    catalog, archive, _, response, _ = setup
    api = [c for c in json.loads(response) if c["t"] != H0 + 15 * MINUTE]
    filled = apply_now(
        catalog, archive, sorted(tmp_path.glob("*.parquet")), json.dumps(api).encode()
    )
    assert min(filled) == H0 + 20 * MINUTE


def nothing_written(catalog: ParquetDataCatalog, archive: Path, before: dict[int, Candle]) -> bool:
    """Dice si el catálogo sigue como `before` y no hay ni registro ni evidencia."""
    return stored_1m(catalog) == before and not archive.exists()


def test_apply_writes_nothing_if_chd_contradicts_the_catalog(
    setup: tuple[ParquetDataCatalog, Path, dict[int, Candle], bytes, range], tmp_path: Path
) -> None:
    """Un minuto del catálogo que CHD da distinto, aunque sea lejos del hueco: nada."""
    catalog, archive, _, response, _ = setup
    moved = H0 + 50 * MINUTE
    old = stored_1m(catalog)[moved]
    identifier = str(reconstruct.bar_type(INST, INTERVALS["1m"]))
    remove_bars(catalog, identifier, {(moved + MINUTE) * 1_000_000})
    write_series(catalog, {moved: old._replace(volume=str(Decimal(old.volume) * 2))}, "1m")
    before = stored_1m(catalog)
    with pytest.raises(SystemExit, match="NOT APPLIED: CHD differs from the catalog in 1 min"):
        apply_now(catalog, archive, sorted(tmp_path.glob("*.parquet")), response)
    assert nothing_written(catalog, archive, before)


def test_apply_writes_nothing_if_a_file_is_rejected(
    setup: tuple[ParquetDataCatalog, Path, dict[int, Candle], bytes, range], tmp_path: Path
) -> None:
    """Un archivo de la tanda que no pasa, aunque los demás basten: nada."""
    catalog, archive, _, response, _ = setup
    (tmp_path / "junk").mkdir()
    junk = tmp_path / "junk" / "2026-11-07_17.parquet"
    junk.write_bytes(b"PAR1 not really")
    before = stored_1m(catalog)
    with pytest.raises(SystemExit, match="NOT APPLIED: 1 CHD files rejected"):
        apply_now(catalog, archive, [*sorted(tmp_path.glob("*.parquet")), junk], response)
    assert nothing_written(catalog, archive, before)


@pytest.mark.parametrize("zero_volume", [False, True])
def test_apply_refuses_if_chd_lacks_a_minute_the_catalog_has(
    setup: tuple[ParquetDataCatalog, Path, dict[int, Candle], bytes, range],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    zero_volume: bool,
) -> None:
    """Un minuto del catálogo sin ningún trade en CHD, con todos sus archivos: nada.

    Salvo si en el catálogo tiene volumen 0: entonces CHD no lo contradice.
    """
    catalog, archive, _, response, hole = setup
    lost = H0 + 50 * MINUTE  # lejos del hueco
    if zero_volume:
        old = stored_1m(catalog)[lost]
        identifier = str(reconstruct.bar_type(INST, INTERVALS["1m"]))
        remove_bars(catalog, identifier, {(lost + MINUTE) * 1_000_000})
        write_series(catalog, {lost: old._replace(volume="0")}, "1m")
    (tmp_path / "cut").mkdir()
    first = [r for r in hour_of_trades(H0) if not lost <= r["trade_time"] < lost + MINUTE]
    files = [write(tmp_path / "cut", H0, first),
             write(tmp_path / "cut", H0 + HOUR, hour_of_trades(H0 + HOUR))]  # fmt: skip
    before = stored_1m(catalog)
    args = ["--apply", *map(str, files)]
    if zero_volume:
        main_with(monkeypatch, tmp_path, args, response)
        assert set(stored_1m(catalog)) == set(before) | (set(hole) - set(range(
            H0 + 25 * MINUTE, H0 + 30 * MINUTE, MINUTE)))  # fmt: skip
        return
    with pytest.raises(SystemExit, match="NOT APPLIED: CHD has no trades in 1 minutes"):
        main_with(monkeypatch, tmp_path, args, response)
    assert f"ABSENT {reconstruct.when(lost)}" in capsys.readouterr().out
    assert nothing_written(catalog, archive, before)


@pytest.mark.parametrize(
    "change, refuses",
    [
        ({1: None}, False),  # le falta un trade: lo explica un archivo que falta
        ({0: {"price": "99"}}, True),  # mínimo más bajo que el del catálogo
        ({1: {"price": "101"}}, True),  # máximo más alto
        ({1: {"quantity": "0.3"}}, True),  # más volumen
        ({0: {"price": "100.2"}, 1: {"price": "100.2"}}, False),  # dentro: o y c pueden diferir
    ],
)
def test_apply_refuses_an_edge_minute_beyond_the_catalog(
    setup: tuple[ParquetDataCatalog, Path, dict[int, Candle], bytes, range],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[int, dict | None],
    refuses: bool,
) -> None:
    """Al primer minuto (15:00) le falta el archivo de la hora anterior: es de borde.

    Le pueden faltar trades, pero no tener más de lo que da el catálogo (100.1/100.3/100.1/100.3,
    V0.50): eso es que el archivo miente.
    """
    catalog, archive, _, response, _ = setup
    rows = hour_of_trades(H0)
    for i, kw in sorted(change.items(), reverse=True):
        if kw is None:
            del rows[i]
        else:
            rows[i] |= kw
    (tmp_path / "edge").mkdir()
    files = [write(tmp_path / "edge", H0, rows),
             write(tmp_path / "edge", H0 + HOUR, hour_of_trades(H0 + HOUR))]  # fmt: skip
    before = stored_1m(catalog)
    args = ["--apply", *map(str, files)]
    if not refuses:
        main_with(monkeypatch, tmp_path, args, response)
        assert len(stored_1m(catalog)) == len(before) + 10
        return
    with pytest.raises(SystemExit, match="NOT APPLIED: CHD has more than the catalog in 1 edge"):
        main_with(monkeypatch, tmp_path, args, response)
    assert nothing_written(catalog, archive, before)


SPAN_20 = H0 + 20 * MINUTE  # 15:20, dentro del hueco: 120.1/124.3/120.1/124.3, V2.50, n 10


@pytest.mark.parametrize(
    "official, lie, refuses",
    [
        ({"l": "120.2"}, None, True),  # la oficial no baja tanto: CHD tiene un mínimo de más
        ({"h": "124.2"}, None, True),  # ni sube tanto
        ({"v": "2.4"}, None, True),  # CHD con más volumen
        ({"n": 9}, None, True),  # CHD con más operaciones
        ({}, {"price": "1"}, True),  # un trade falso en CHD (contradice a las dos)
        ({"v": "2.6", "n": 11}, None, False),  # menos: como 01:15, solo se queda como hueco
        ({"l": "120.0", "h": "124.4"}, None, False),  # CHD sin los extremos: también menos
        ({"o": "120.0", "c": "124.0"}, None, False),  # otra apertura y cierre: hueco
    ],
)
def test_apply_refuses_a_span_beyond_the_official_5m(
    setup: tuple[ParquetDataCatalog, Path, dict[int, Candle], bytes, range],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    official: dict,
    lie: dict | None,
    refuses: bool,
) -> None:
    """Un tramo con más que la 5m oficial lo para todo; uno con menos o distinto, solo es hueco."""
    catalog, archive, _, response, _ = setup
    api = json.loads(response)
    next(c for c in api if c["t"] == SPAN_20).update(official)
    rows = hour_of_trades(H0)
    if lie:
        rows[44] |= lie  # el de las 15:22:01
    (tmp_path / "span").mkdir()
    files = [write(tmp_path / "span", H0, rows),
             write(tmp_path / "span", H0 + HOUR, hour_of_trades(H0 + HOUR))]  # fmt: skip
    before = stored_1m(catalog)
    args = ["--apply", *map(str, files)]
    if not refuses:
        main_with(monkeypatch, tmp_path, args, json.dumps(api).encode())
        assert len(stored_1m(catalog)) == len(before) + 5  # sin el de 15:20 ni el de 15:25
        return
    with pytest.raises(SystemExit, match="NOT APPLIED: CHD has more than the official 5m in 1"):
        main_with(monkeypatch, tmp_path, args, json.dumps(api).encode())
    assert "BEYOND 2026-11-07 15:20 (5m)" in capsys.readouterr().out
    assert nothing_written(catalog, archive, before)


def test_keep_never_overwrites_evidence(tmp_path: Path) -> None:
    """La evidencia se guarda en solo lectura; otro contenido con su nombre lo para todo."""
    target = tmp_path / "e" / "x.json"
    reconstruct.keep(b"[]", target)
    target.chmod(0o644)  # como tras un corte entre guardarla y el chmod
    reconstruct.keep(b"[]", target)
    assert target.read_bytes() == b"[]"
    assert not os.access(target, os.W_OK)
    with pytest.raises(SystemExit, match="another content"):
        reconstruct.keep(b"[1]", target)


def test_main_refuses_to_write_through_a_symlink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Como la ingesta: si --catalog o --raw pasan por un symlink no escribe nada."""
    (tmp_path / "real").mkdir()
    (tmp_path / "data").symlink_to(tmp_path / "real")
    linked, plain = str(tmp_path / "data"), str(tmp_path / "plain")
    for where in (["--catalog", f"{linked}/catalog", "--raw", f"{plain}/raw"],
                  ["--catalog", f"{plain}/catalog", "--raw", f"{linked}/raw"]):  # fmt: skip
        monkeypatch.setattr("sys.argv", ["reconstruct", "--revoke-reconstructed", *where])
        with pytest.raises(SystemExit, match="symlink"):
            reconstruct.main()
        assert list((tmp_path / "real").iterdir()) == []
        assert not (tmp_path / "plain").exists()
