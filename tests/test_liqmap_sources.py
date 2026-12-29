"""Tests sin red de la lectura y la limpieza de las fuentes del mapa de liquidaciones."""

import gzip
import io
import zipfile

import pandas as pd
import pytest

from cayiforge.liqmap import sources

HEAD = (
    "create_time,symbol,sum_open_interest,sum_open_interest_value,"
    "count_toptrader_long_short_ratio,sum_toptrader_long_short_ratio,count_long_short_ratio,"
    "sum_taker_long_short_vol_ratio\n"
)


def zipped(name: str, csv: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, csv)
    return buf.getvalue()


def metrics_zip(day: str, rows: list[tuple[str, float]]) -> bytes:
    """Un zip de metrics: (HH:MM, interés abierto) en el orden dado."""
    lines = [f"{day} {hm}:00,BTCUSDT,{oi:.8f},{oi * 50000:.8f},1,1,1,1" for hm, oi in rows]
    return zipped(f"BTCUSDT-metrics-{day}.csv", HEAD + "\n".join(lines) + "\n")


def rows_of(*zips: bytes) -> pd.DataFrame:
    return pd.concat([sources.parse_metrics(z) for z in zips], ignore_index=True)


def test_clean_metrics_drops_exact_duplicates_and_sorts() -> None:
    z = metrics_zip("2021-05-19", [("00:10", 3.0), ("00:00", 1.0), ("00:00", 1.0), ("00:05", 2.0)])
    df, report = sources.clean_metrics(rows_of(z))
    assert list(df.oi) == [1.0, 2.0, 3.0]
    assert df.index.is_monotonic_increasing and df.index.is_unique
    assert report.exact_duplicates == 1
    assert report.unordered_files == ["BTCUSDT-metrics-2021-05-19.csv"]
    assert report.gaps == []


def test_clean_metrics_keeps_gaps_as_gaps() -> None:
    z = metrics_zip("2021-05-19", [("11:25", 1.0), ("11:40", 2.0), ("11:45", 2.5)])
    df, report = sources.clean_metrics(rows_of(z))
    assert len(df) == 3  # nada inventado
    start = pd.Timestamp("2021-05-19 11:30", tz="UTC")
    assert report.gaps == [(start, start + pd.Timedelta("5min"), 2)]
    assert "2 missing rows" in report.lines()[0]


def test_clean_metrics_refuses_contradictory_duplicates() -> None:
    z = metrics_zip("2021-05-19", [("00:00", 1.0), ("00:00", 1.5)])
    with pytest.raises(ValueError, match="share a time with different values"):
        sources.clean_metrics(rows_of(z))


def test_clean_metrics_refuses_rows_off_the_grid() -> None:
    z = metrics_zip("2021-05-19", [("00:00", 1.0), ("00:07", 1.5)])
    with pytest.raises(ValueError, match="off the 5 min grid"):
        sources.clean_metrics(rows_of(z))


def test_clean_metrics_joins_days_across_files() -> None:
    a = metrics_zip("2021-05-19", [("23:55", 1.0)])
    b = metrics_zip("2021-05-20", [("00:00", 2.0)])
    df, report = sources.clean_metrics(rows_of(b, a))
    assert list(df.oi) == [1.0, 2.0] and report.gaps == []


def test_cm_liquidations_drop_the_repeated_rows() -> None:
    csv = (
        "time,side,order_type,time_in_force,original_quantity,price,average_price,order_status,"
        "last_fill_quantity,accumulated_fill_quantity\n"
        "1722816530063,SELL,LIMIT,IOC,2452,57704.5,57908.9,FILLED,180,2452\n"
        "1722816530063,SELL,LIMIT,IOC,2452,57704.5,57908.9,FILLED,180,2452\n"
        "1722816539029,SELL,LIMIT,IOC,1,57676.2,57902.0,FILLED,1,1\n"
    )
    df = sources.parse_cm_liquidations(zipped("x.csv", csv))
    assert len(df) == 2 and df.side.tolist() == ["sell", "sell"]
    assert df.amount.tolist() == [2452.0, 1.0]


def test_parse_tardis_reads_time_side_and_price() -> None:
    # Una fila inventada: los términos de Tardis no dejan meter sus datos en git.
    csv = (
        "exchange,symbol,timestamp,local_timestamp,id,side,price,amount\n"
        "binance-futures,BTCUSDT,1601510400500000,1601510400512000,,buy,10000.50,0.1\n"
    )
    df = sources.parse_tardis(gzip.compress(csv.encode()))
    assert df.side.tolist() == ["buy"] and df.price.tolist() == [10000.50]
    assert df.time.iloc[0] == pd.Timestamp("2020-10-01 00:00:00.5", tz="UTC")


def test_clean_metrics_drops_empty_rows_and_leaves_a_gap() -> None:
    z = metrics_zip("2022-03-07", [("15:20", 5.0), ("15:25", 0.0), ("15:30", 0.0), ("15:35", 6.0)])
    df, report = sources.clean_metrics(rows_of(z))
    assert list(df.oi) == [5.0, 6.0] and report.empty_rows == 2
    assert report.gaps[0][2] == 2


def test_parse_tardis_reads_an_empty_day_as_an_empty_table() -> None:
    df = sources.parse_tardis(gzip.compress(b""))
    assert df.empty and list(df.columns) == ["time", "side", "price", "amount"]


def real_rows_and_mark() -> tuple[pd.DataFrame, pd.DataFrame]:
    """Una fila real de cada época de BTCUSDT, con el cierre del mark de 1m de sus minutos.

    El 2024-05-11 12:00, el precio implícito (valor / OI) casa con el minuto que cierra a las
    12:00; el 2024-05-12 12:00, con el que cierra a las 12:05 (el sello pasó a ser el inicio).
    """
    rows = pd.DataFrame(
        {
            "time": pd.to_datetime(["2024-05-11 12:00", "2024-05-12 12:00"], utc=True),
            "oi": [70817.501, 69981.671],
            "oi_value": [4295613982.73772, 4277349832.308902],
            "file": ["BTCUSDT-metrics-2024-05-11.csv", "BTCUSDT-metrics-2024-05-12.csv"],
        }
    )
    closes = {
        "2024-05-11 11:59": 60657.51999266,
        "2024-05-11 12:04": 60716.25494326,
        "2024-05-12 11:59": 61120.0,
        "2024-05-12 12:04": 61121.00170213,
    }
    idx = pd.to_datetime(list(closes), utc=True)
    mark = pd.DataFrame({"close": list(closes.values())}, index=idx)
    return rows, mark


def test_align_stamps_moves_only_the_rows_stamped_at_the_start() -> None:
    rows, mark = real_rows_and_mark()
    aligned, spans = sources.align_stamps(rows, mark, "BTCUSDT")
    assert aligned.time.tolist() == [
        pd.Timestamp("2024-05-11 12:00", tz="UTC"),
        pd.Timestamp("2024-05-12 12:05", tz="UTC"),
    ]
    assert [how for _, _, how in spans] == ["end", "start"]


def test_align_stamps_carries_the_last_known_rule_over_days_without_evidence() -> None:
    rows, mark = real_rows_and_mark()
    blind = pd.DataFrame(
        {
            "time": pd.to_datetime(["2024-05-13 12:00", "2024-05-10 08:00"], utc=True),
            "oi": [1.0, 1.0],
            "oi_value": [1.0, 1.0],
            "file": ["c", "d"],
        }
    )
    aligned, spans = sources.align_stamps(pd.concat([rows, blind]), mark, "BTCUSDT")
    # Sin mark: el 13 sigue al 12 (inicio) y el 10, al primero conocido (final).
    assert aligned.time.tolist()[2:] == [
        pd.Timestamp("2024-05-13 12:05", tz="UTC"),
        pd.Timestamp("2024-05-10 08:00", tz="UTC"),
    ]
    assert [(a.day, b.day, how) for a, b, how in spans] == [(10, 11, "end"), (12, 13, "start")]


def test_implied_price_of_an_inverse_contract() -> None:
    rows = pd.DataFrame({"oi": [16437041.0], "oi_value": [28279.89924763]})
    assert sources.implied_price(rows, "BTCUSD_PERP").iloc[0] == pytest.approx(58122.7, abs=0.01)


def test_parse_tardis_drops_rows_without_a_price() -> None:
    csv = (
        "exchange,symbol,timestamp,local_timestamp,id,side,price,amount\n"
        "binance-futures,BTCUSDT,1601510400500000,1601510400512000,,buy,0,0.1\n"
        "binance-futures,BTCUSDT,1601510401500000,1601510401512000,,buy,10001.50,0.2\n"
    )
    df = sources.parse_tardis(gzip.compress(csv.encode()))
    assert df.price.tolist() == [10001.50]
