"""El perfil de volumen ≈ del panel (panel/volprofile.py).

El reparto, la fila, el POC y la VA con pesos, sus POC prolongados, la caché y el endpoint.
"""

from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.data.bars import INTERVALS, candles_to_bars
from cayiforge.panel import tpo, volprofile
from test_tpo import CATALOG, INST, epoch, panel, tpo_of_run, utc, write_run

BINANCE_1M = "BTCUSDT-PERP.BINANCE-1-MINUTE-LAST-EXTERNAL"


def test_each_1m_candle_spreads_its_volume_evenly_over_its_rows() -> None:
    # Una vela de las filas 0 a 2 da un tercio a cada una; una de high = low, todo a la suya.
    got = volprofile.spread(np.array([0, 4]), np.array([2, 4]), np.array([3.0, 2.0]))
    assert got.tolist() == [1.0, 1.0, 1.0, 0.0, 2.0]
    thirds = volprofile.spread(np.array([0]), np.array([2]), np.array([1.0]))
    assert thirds.tolist() == [0.333333] * 3
    # Las tres empatan, sin ruido de coma flotante: el POC es la del centro (Reg-a).
    assert tpo.poc(thirds.tolist()) == 1


def test_the_row_is_the_first_step_of_the_ladder_not_below_5_bp() -> None:
    assert volprofile.row_size(70_000) == (50, False)
    assert volprofile.row_size(29_188.9) == (20, False)  # 14,6 $ → 20
    assert volprofile.row_size(40_000) == (20, False)  # justo 20 $
    assert volprofile.row_size(40_001) == (50, False)
    assert volprofile.row_size(100_000) == (50, False)
    assert volprofile.row_size(100_001) == (100, False)
    assert volprofile.row_size(200_000) == (100, False)
    assert volprofile.row_size(200_001) == (200, False)
    assert volprofile.row_size(20_000) == (10, False)
    assert volprofile.row_size(5_000) == (5, False)  # 2,5 $ → 5
    # A mano, también con el mínimo (Fm-a): una menor sube a él, y lo dice.
    assert volprofile.row_size(70_000, manual=10) == (50, True)
    assert volprofile.row_size(70_000, manual=50) == (50, False)
    assert volprofile.row_size(70_000, manual=100) == (100, False)


def test_poc_and_value_area_take_weights() -> None:
    # Con volúmenes, la misma regla que con marcas: POC en la mayor y VA de dos en dos.
    assert tpo.value_area([0.5, 2.5, 1.25, 1.25, 0.1]) == (1, 1, 3)
    assert tpo.value_area([0.2, 0.2, 3.0, 0.1, 0.1, 0.4]) == (2, 2, 2)
    assert tpo.value_area([1.5, 1.5]) == (1, 0, 1)


def test_profiles_follow_the_periods_of_the_tpo() -> None:
    # Dos meses, cada uno con su volumen y cuántas velas tiene (también la de volumen 0); y una
    # sola semana, la del lunes 26 de enero, que acaba el domingo 1 de febrero.
    rows = [("2026-01-31 23:59", 100, 100, 1), ("2026-02-01 00:00", 200, 200, 2)]
    rows += [("2026-02-01 00:01", 200, 200, 0)]
    mins = minutes_of(rows)
    months = volprofile.profiles(mins, "month")
    assert [(p.start, p.minutes, p.poc_price) for p in months] == [
        (utc("2026-01-01"), 1, 100),
        (utc("2026-02-01"), 2, 200),
    ]
    [week] = volprofile.profiles(mins, "week")
    assert (week.start, week.minutes, week.poc_price) == (utc("2026-01-26"), 3, 200)


def test_the_row_comes_from_the_open_of_the_first_candle_with_volume() -> None:
    # Un día que abre a 39.990 $ (filas de 20 $) y sube a 40.100 (de 50 $) lleva la de 20 $; la
    # vela de volumen 0 de antes, a 45.000 $, no cuenta.
    rows = [("2026-01-05 00:00", 45_000, 45_000, 0), ("2026-01-05 00:01", 39_990, 39_990, 1)]
    rows += [("2026-01-05 00:02", 40_100, 40_100, 1)]
    [day] = volprofile.profiles(minutes_of(rows), "day")
    assert (day.row, day.base * day.row) == (20, 39_980)


def minutes_of(rows: Sequence[tuple[str, float, float, float]]) -> volprofile.Minutes:
    """Las velas de 1m de `minute_frame`, como las lee `volprofile.minutes`."""
    frame = minute_frame(rows)
    return volprofile.Minutes(
        pd.DatetimeIndex(frame.index).as_unit("ns").asi8,
        *(frame[c].to_numpy(dtype=float) for c in volprofile.COLUMNS),
    )


def minute_frame(rows: Sequence[tuple[str, float, float, float]]) -> pd.DataFrame:
    """Velas de 1m (apertura, low, high, volumen), con open = low y close = high."""
    low = np.array([r[1] for r in rows])
    high = np.array([r[2] for r in rows])
    return pd.DataFrame(
        {"open": low, "high": high, "low": low, "close": high, "volume": [r[3] for r in rows]},
        index=pd.DatetimeIndex([utc(r[0]) for r in rows]),
    )


def write_catalog(path: Path, minutes: pd.DataFrame) -> Path:
    """Un catálogo en `path` con esas velas de 1m y las de 30m que salen de ellas."""
    catalog = ParquetDataCatalog(str(path))
    catalog.write_data([INST])
    catalog.write_data(candles_to_bars(minutes, INST, INTERVALS["1m"]))
    half = minutes.resample("30min").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    )
    catalog.write_data(candles_to_bars(half.dropna(), INST, INTERVALS["30m"]))
    return path


@pytest.fixture
def synthetic(tmp_path: Path) -> tuple[TestClient, str]:
    """Velas de 1m del 2026-01-03 al 06, con fila a mano de 10 $ (el mínimo, a 100 $, es 0,05 $).

    El 3, una a 50 $, que nadie vuelve a pisar. El 4, una a 60 $ con 3 BTC y otra a 70 $ con 1: su
    POC, 60 $, lo pisa a las 00:00 del 5 (antes del run, justo al abrir su primer día) una vela
    de 60 a 65 $. El 5, el POC está en 120-130 $ (dos velas de 6 BTC) y lo pisa a las 08:00 del 6
    una de 128 a 129 $. El 6, el POC está en 160-170 $, y tras el run, a las 12:00 y a las 13:00,
    dos velas a 400 y 300 $ con mucho volumen. El run va del 5 a las 10:15 al 6 a las 12:00.
    """
    rows = [("2026-01-03 06:00", 50, 50, 3)]
    rows += [("2026-01-04 06:00", 60, 60, 3), ("2026-01-04 07:00", 70, 70, 1)]
    rows += [("2026-01-05 00:00", 60, 65, 0.5), ("2026-01-05 03:00", 100, 119, 1)]
    rows += [("2026-01-05 05:00", 120, 125, 6), ("2026-01-05 06:00", 121, 129, 6)]
    rows += [("2026-01-05 20:00", 140, 149, 2)]
    rows += [("2026-01-06 08:00", 128, 129, 0.5), ("2026-01-06 09:00", 160, 165, 9)]
    rows += [("2026-01-06 11:00", 150, 159, 1), ("2026-01-06 12:00", 400, 400, 20)]
    rows += [("2026-01-06 13:00", 300, 300, 50)]
    path = write_catalog(tmp_path / "catalog", minute_frame(rows))
    run_id = write_run(tmp_path, path, str(INST.id), "2026-01-05 10:15", "2026-01-06 12:00")
    return panel(tmp_path), run_id


def test_endpoint_gives_the_volume_profiles_of_the_run(synthetic: tuple[TestClient, str]) -> None:
    client, run_id = synthetic
    got = client.get(
        f"/api/runs/{run_id}/volume-profile", params={"period": "day", "row": 10}
    ).json()
    keys = {"instrument", "period", "source", "first", "end", "profiles", "pocs", "warnings"}
    assert set(got) == keys | {"quote_currency"}
    # La fila, en la moneda de cotización del instrumento según el catálogo (api.quote_of).
    assert got["quote_currency"] == "USDT"
    assert (got["period"], got["source"]) == ("day", "1m")
    # El primer día va entero (Pr-a); el run acaba a las 12:00, que cuenta hasta la de las 11:59.
    assert (got["first"], got["end"]) == (epoch("2026-01-05"), epoch("2026-01-06 12:00"))
    first, second = got["profiles"]
    assert set(first) == {
        *("start", "end", "row", "raised", "base", "volumes", "poc", "val", "vah"),
        *("cut", "missing", "joined"),
    }
    assert (first["row"], first["raised"], first["base"]) == (10, False, 6)
    # 60-65 $ (0,5) en la fila 6; 100-119 (1) en la 10 y la 11; 120-125 (6) y 121-129 (6) en la
    # 12; 140-149 (2) en la 14.
    assert first["volumes"] == [0.5, 0, 0, 0, 0.5, 0.5, 12, 0, 2]
    assert (first["poc"], first["val"], first["vah"]) == (6, 6, 6)
    assert (first["cut"], first["missing"]) == (False, 1440 - 5)
    # El segundo, cortado por el run: sin las velas de las 12:00 y las 13:00, que acaban después.
    assert second["cut"] is True
    # Le faltan los minutos hasta el final del run (12:00) sin vela, no los de todo el día: tiene
    # las de las 08:00, las 09:00 y las 11:00.
    assert second["missing"] == 720 - 3
    assert (second["base"] + len(second["volumes"])) * second["row"] == 170
    assert (second["base"] + second["poc"]) * second["row"] == 160
    # Sin pocs=true, sin POC prolongados (Mag-a: el interruptor, apagado de fábrica).
    assert got["pocs"]["start"] == []


def test_volume_pocs_run_until_a_wick_touches_them(synthetic: tuple[TestClient, str]) -> None:
    client, run_id = synthetic
    got = client.get(
        f"/api/runs/{run_id}/volume-profile", params={"period": "day", "row": 10, "pocs": True}
    ).json()
    pocs = got["pocs"]
    lines = dict(zip(pocs["start"], zip(pocs["price"], pocs["touched"], strict=True), strict=True))
    days = [epoch(d) for d in ("2026-01-03", "2026-01-04", "2026-01-05", "2026-01-06")]
    assert list(lines) == days
    # El del 3 (50 $) sigue desnudo. El del 4 (60 $) lo pisa la vela de las 00:00 del 5: antes del
    # run, pero dentro de su primer día, que se dibuja entero (Pr-a).
    assert lines[days[0]] == (50, None)
    assert lines[days[1]] == (60, epoch("2026-01-05"))
    # El del 5 (120 $) lo pisa la vela de 30m de las 08:00 del 6; el del 6, nadie hasta el final.
    assert lines[days[2]] == (120, epoch("2026-01-06 08:00"))
    assert lines[days[3]] == (160, None)


def volume_of_run(root: Path, catalog: Path, first: str, last: str, pocs: bool = False) -> dict:
    """El perfil por días (fila de 10 $) de un run sobre `catalog` que va de `first` a `last`."""
    run = root / f"run-{len(list(root.glob('run-*')))}"
    run_id = write_run(run, catalog, str(INST.id), first, last)
    url = f"/api/runs/{run_id}/volume-profile"
    return panel(run).get(url, params={"period": "day", "row": 10, "pocs": pocs}).json()


def test_the_last_half_hour_touches_nothing_if_the_run_ends_inside_it(tmp_path: Path) -> None:
    # El POC del día 4 (60 $) lo pisa una vela de 1m de las 12:10 del 5, que cierra dentro de un
    # run que acaba a las 12:15. Su vela de 30m acaba después: no pisa, como en el TPO.
    rows = [("2026-01-04 06:00", 60, 60, 3), ("2026-01-05 06:00", 200, 200, 5)]
    rows += [("2026-01-05 12:10", 55, 65, 1)]
    catalog = write_catalog(tmp_path / "catalog", minute_frame(rows))
    inside = volume_of_run(tmp_path, catalog, "2026-01-05 00:00", "2026-01-05 12:15", pocs=True)
    assert inside["pocs"]["touched"][0] is None
    # Si acaba a las 12:30, la vela de 30m es suya entera y la pisa.
    whole = volume_of_run(tmp_path, catalog, "2026-01-05 00:00", "2026-01-05 12:30", pocs=True)
    assert whole["pocs"]["touched"][0] == epoch("2026-01-05 12:00")


def test_a_run_that_ends_at_23_59_cuts_both_profiles_alike(tmp_path: Path) -> None:
    # Como 1a64: con todas las velas del día, el TPO y el de volumen lo dan cortado por el run y
    # sin nada que falte (P1 de revisor-9: el TPO decía "1 half hour without data").
    opens = pd.date_range(utc("2026-01-05"), periods=1440, freq="1min")
    rows = [(str(t), 100, 101, 1) for t in opens]
    catalog = write_catalog(tmp_path / "catalog", minute_frame(rows))
    volume = volume_of_run(tmp_path, catalog, "2026-01-05 00:00", "2026-01-05 23:59")
    tpo_day = tpo_of_run(tmp_path, catalog, "2026-01-05 00:00", "2026-01-05 23:59")
    [v], [t] = volume["profiles"], tpo_day["profiles"]
    assert (v["cut"], v["missing"]) == (t["cut"], t["missing"]) == (True, 0)


def test_1m_candles_that_start_late_are_warned(tmp_path: Path) -> None:
    # Como Hyperliquid, cuyo 1m empieza el 2026-11-04 a las 05:24: un run que empieza antes lo
    # avisa con esa fecha, y uno que acaba antes, que no tiene ninguna.
    rows = [("2026-01-05 05:24", 100, 100, 1), ("2026-01-06 08:00", 100, 100, 1)]
    catalog = write_catalog(tmp_path / "catalog", minute_frame(rows))
    late = volume_of_run(tmp_path, catalog, "2026-01-05 00:00", "2026-01-06 12:00")
    assert late["warnings"] == [
        f"the catalog has 1m candles of {INST.id} from 2026-01-05 05:24 UTC: no volume profile "
        "before"
    ]
    early = volume_of_run(tmp_path, catalog, "2026-01-03 00:00", "2026-01-04 12:00")
    assert early["warnings"] == [f"the catalog has no 1m candles of {INST.id} in this run"]


def test_1m_files_need_not_be_in_order(tmp_path: Path) -> None:
    # Un archivo de 1m con una vela por row group y desordenadas: la primera (05:24 del 5) no va ni
    # en el primero ni en el último. El aviso la encuentra, y los perfiles salen igual.
    rows = [("2026-01-05 05:24", 100, 100, 1), ("2026-01-05 06:00", 110, 110, 2)]
    rows += [("2026-01-06 08:00", 120, 120, 3), ("2026-01-06 09:00", 130, 130, 4)]
    catalog = write_catalog(tmp_path / "catalog", minute_frame(rows))
    [file] = (catalog / "data" / "bar" / BINANCE_1M).glob("*.parquet")
    pq.write_table(pq.read_table(file).take([2, 0, 3, 1]), file, row_group_size=1)
    assert pq.read_metadata(file).num_row_groups == 4
    got = volume_of_run(tmp_path, catalog, "2026-01-05 00:00", "2026-01-06 12:00")
    assert got["warnings"] == [
        f"the catalog has 1m candles of {INST.id} from 2026-01-05 05:24 UTC: no volume profile "
        "before"
    ]
    assert [sum(p["volumes"]) for p in got["profiles"]] == [3, 7]


def test_a_manual_row_below_the_minimum_rises_to_it(tmp_path: Path) -> None:
    rows = [("2026-01-05 00:00", 70_000, 70_120, 1), ("2026-01-05 00:01", 70_050, 70_050, 1)]
    path = write_catalog(tmp_path / "catalog", minute_frame(rows))
    run_id = write_run(tmp_path, path, str(INST.id), "2026-01-05 00:00", "2026-01-05 00:02")
    client = panel(tmp_path)
    url = f"/api/runs/{run_id}/volume-profile"
    [low] = client.get(url, params={"row": 10}).json()["profiles"]
    assert (low["row"], low["raised"]) == (50, True)
    [auto] = client.get(url).json()["profiles"]
    assert (auto["row"], auto["raised"]) == (50, False)
    # 70.000-70.120 $ cae en 3 filas de 50 $ (1/3 cada una); 70.050, en la de en medio.
    assert auto["volumes"] == [0.3333, 1.3333, 0.3333]


def test_endpoint_rejects_a_bad_period_or_row_and_an_unknown_run(
    synthetic: tuple[TestClient, str],
) -> None:
    client, run_id = synthetic
    url = f"/api/runs/{run_id}/volume-profile"
    assert client.get(url, params={"period": "year"}).status_code == 400
    assert client.get(url, params={"row": 0.5}).status_code == 400
    assert client.get("/api/runs/nope/volume-profile").status_code == 404


def test_without_1m_candles_the_endpoint_says_so(tmp_path: Path) -> None:
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    catalog.write_data([INST])
    run_id = write_run(tmp_path, tmp_path / "catalog", str(INST.id), "2026-01-05", "2026-01-06")
    got = panel(tmp_path).get(f"/api/runs/{run_id}/volume-profile").json()
    assert got["profiles"] == []
    assert got["warnings"] == [f"the catalog has no 1m candles of {INST.id} in this run"]


def test_the_profiles_are_cached_until_a_1m_file_changes(tmp_path: Path) -> None:
    rows = [("2026-01-05 00:00", 100, 100, 1), ("2026-01-05 00:01", 101, 101, 1)]
    path = write_catalog(tmp_path / "catalog", minute_frame(rows))
    catalog = ParquetDataCatalog(str(path))
    instrument = str(INST.id)
    cached = volprofile._all_profiles(catalog, instrument, "day", None)
    assert (
        volprofile._all_profiles(ParquetDataCatalog(str(path)), instrument, "day", None) is cached
    )
    # Otra fila u otro periodo, aparte.
    assert volprofile._all_profiles(catalog, instrument, "week", None) is not cached
    [other] = volprofile._all_profiles(catalog, instrument, "day", 100.0)
    assert (other.row, other.raised) == (100, False)
    # Un archivo nuevo (un --pull) se ve en la siguiente petición.
    later = minute_frame([("2026-01-06 00:00", 100, 100, 1)])
    catalog.write_data(candles_to_bars(later, INST, INTERVALS["1m"]))
    assert len(volprofile._all_profiles(catalog, instrument, "day", None)) == 2
    # Y uno reescrito con el mismo nombre (una reingesta), también.
    [old] = (path / "data" / "bar" / BINANCE_1M).glob("2026-01-05*.parquet")
    other = write_catalog(
        tmp_path / "other", minute_frame([(t, p * 2, h * 2, v) for t, p, h, v in rows])
    )
    [new] = (other / "data" / "bar" / BINANCE_1M).glob("2026-01-05*.parquet")
    assert new.name == old.name
    old.write_bytes(new.read_bytes())
    first = volprofile._all_profiles(catalog, instrument, "day", None)[0]
    assert first.base * first.row == 200


def test_rows_below_the_least_of_the_history_share_the_auto_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Un día a 70.000 $ (filas de 50 $ como poco) y otro a 40.000 (de 20 $): 7 y 9 $ suben en los
    # dos y salen de los de fábrica, sin leer otra vez las velas (P4 de revisor-9). 30 $ sube solo
    # en el primero: es otra cuenta.
    rows = [("2026-01-05 00:00", 70_000, 70_120, 1), ("2026-01-06 00:00", 40_000, 40_000, 1)]
    catalog = ParquetDataCatalog(str(write_catalog(tmp_path / "catalog", minute_frame(rows))))
    instrument = str(INST.id)
    auto = volprofile._all_profiles(catalog, instrument, "day", None)

    def unread(*_: object) -> None:
        raise AssertionError("read the 1m candles again")

    monkeypatch.setattr(volprofile, "minutes", unread)
    for row in (7.0, 9.0):
        got = volprofile._all_profiles(catalog, instrument, "day", row)
        assert [(p.row, p.raised) for p in got] == [(50, True), (20, True)]
        assert [p.volumes.tolist() for p in got] == [p.volumes.tolist() for p in auto]
    with pytest.raises(AssertionError, match="read the 1m candles again"):
        volprofile._all_profiles(catalog, instrument, "day", 30.0)


def test_making_a_cache_hands_the_freed_heap_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # malloc_trim(0) tras hacer cada caché (D2 de revisor-9): sin él, el panel se quedaba ~315 MiB
    # más grande. Una vez por caché hecha, nunca al servirla.
    rows = [("2026-01-05 00:00", 100, 100, 1)]
    catalog = ParquetDataCatalog(str(write_catalog(tmp_path / "catalog", minute_frame(rows))))
    calls: list[int] = []
    monkeypatch.setattr(volprofile, "_malloc_trim", calls.append)
    volprofile._all_profiles(catalog, str(INST.id), "day", None)
    volprofile._all_profiles(catalog, str(INST.id), "day", None)
    assert calls == [0]


@pytest.mark.skipif(
    not (CATALOG / "data" / "bar" / BINANCE_1M).exists()
    or not (CATALOG.parent / "raw" / "data" / "futures" / "um" / "daily" / "trades").exists(),
    reason="sin catálogo local de 1m",
)
@pytest.mark.parametrize(
    ("day", "row", "poc", "va"),
    [
        # De las operaciones de ese día (data/raw, trades de Binance), con la misma fila: sonda
        # fila_minima.py de forjador-12 (ronda 3b). El estimado desde 1m da lo mismo.
        ("2023-08-16", 20, 29_140, (28_980, 29_240)),
        ("2024-10-28", 50, 68_850, (68_250, 69_700)),
    ],
)
def test_real_days_match_the_profile_of_their_trades(
    day: str, row: float, poc: float, va: tuple[float, float]
) -> None:
    catalog = ParquetDataCatalog(str(CATALOG))
    start = utc(day)
    minutes = volprofile.minutes(
        catalog, "BTCUSDT-PERP.BINANCE", start, start + pd.Timedelta("1D") - pd.Timedelta("1min")
    )
    [p] = volprofile.profiles(minutes, "day")
    assert (p.row, p.raised, p.minutes) == (row, False, 1440)
    assert p.poc_price == poc
    assert ((p.base + p.val) * p.row, (p.base + p.vah + 1) * p.row) == va


def test_a_joined_volume_profile_is_counted_from_its_minutes(
    synthetic: tuple[TestClient, str], tmp_path: Path
) -> None:
    client, run_id = synthetic
    params = {"period": "day", "row": 10, "pocs": True, "joins": str(epoch("2026-01-06"))}
    got = client.get(f"/api/runs/{run_id}/volume-profile", params=params).json()
    [merged] = got["profiles"]
    assert (merged["start"], merged["end"]) == (epoch("2026-01-05"), epoch("2026-01-07"))
    assert (merged["joined"], merged["cut"]) == ([epoch("2026-01-06")], True)
    # La cuenta a mano: cada vela de 1m del 5 y del 6 hasta el final del run (las 11:59), repartida
    # a partes iguales por sus filas de 10 $, en un solo perfil.
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    mine = volprofile.minutes(catalog, str(INST.id), utc("2026-01-05"), utc("2026-01-06 11:59"))
    traded = mine.volume > 0
    low = (mine.low[traded] // 10).astype(int)
    high = (mine.high[traded] // 10).astype(int)
    by_hand = volprofile.spread(low - low.min(), high - low.min(), mine.volume[traded])
    assert merged["base"] == low.min()
    assert merged["volumes"] == np.round(by_hand, 4).tolist()
    assert (merged["poc"], merged["val"], merged["vah"]) == tpo.value_area(by_hand.tolist())
    # Faltan los minutos sin vela de los dos días hasta el final del run.
    assert merged["missing"] == 1440 + 720 - 8
    # Sus POC prolongados: los de antes del run y el del juntado, no los del 5 y el 6.
    assert got["pocs"]["start"] == [epoch(d) for d in ("2026-01-03", "2026-01-04", "2026-01-05")]
    assert got["pocs"]["end"][-1] == epoch("2026-01-07")


def test_joins_follow_the_periods_with_volume(tmp_path: Path) -> None:
    # Tres días con volumen; unir el 1 con el 2 y el 2 con el 3 los junta todos; quitar la del 2
    # deja el 3 aparte. El juntado lleva su fila de la apertura de su primera vela con volumen.
    rows = [("2026-02-01 05:00", 100, 104, 1), ("2026-02-02 05:00", 200, 204, 2)]
    rows += [("2026-02-03 05:00", 150, 154, 3)]
    mins = minutes_of(rows)
    joins = {utc("2026-02-02"), utc("2026-02-03")}
    [merged] = volprofile.profiles(mins, "day", 10, joins)
    assert (merged.start, merged.end, merged.minutes) == (utc("2026-02-01"), utc("2026-02-04"), 3)
    assert merged.volumes.sum() == 6
    two = volprofile.profiles(mins, "day", 10, {utc("2026-02-02")})
    assert [(p.start, p.end) for p in two] == [
        (utc("2026-02-01"), utc("2026-02-03")),
        (utc("2026-02-03"), utc("2026-02-04")),
    ]
    # Con los perfiles ya hechos (los de la caché), las mismas uniones los agrupan igual.
    days = volprofile.profiles(mins, "day", 10)
    assert [len(group) for group in tpo.chains(days, joins)] == [3]


def test_joined_profiles_read_the_1m_candles_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Siete días, cada uno con dos velas; el run acaba el 7 a las 12:00 (cortado). Tres juntados
    # (1 y 2, 3 y 4, 5 y 6) y el cortado se rehacen con una sola lectura de 1m, no con cuatro.
    rows = [
        (f"2026-02-0{d} {hour}", 100 + 10 * d + shift, 104 + 10 * d, float(d))
        for d in range(1, 8)
        for hour, shift in (("05:00", 0), ("15:00", 1))
    ]
    path = write_catalog(tmp_path / "catalog", minute_frame(rows))
    catalog = ParquetDataCatalog(str(path))
    args = (catalog, str(INST.id), "day", 10.0, utc("2026-02-01"), utc("2026-02-07 12:00"), False)
    joins = [utc(f"2026-02-0{d}") for d in (2, 4, 6)]
    volprofile.for_run(*args)  # hace la caché de toda la historia
    reads: list[tuple[pd.Timestamp | None, pd.Timestamp | None]] = []
    read = volprofile.minutes

    def counted(
        catalog: ParquetDataCatalog,
        instrument: str,
        first: pd.Timestamp | None = None,
        last: pd.Timestamp | None = None,
    ) -> volprofile.Minutes:
        reads.append((first, last))
        return read(catalog, instrument, first, last)

    monkeypatch.setattr(volprofile, "minutes", counted)
    got = volprofile.for_run(*args, joins)["profiles"]
    assert isinstance(got, list)
    assert reads == [(utc("2026-02-01"), utc("2026-02-07 11:59"))]
    assert [(p["start"], p["end"], p["cut"]) for p in got] == [
        (epoch("2026-02-01"), epoch("2026-02-03"), False),
        (epoch("2026-02-03"), epoch("2026-02-05"), False),
        (epoch("2026-02-05"), epoch("2026-02-07"), False),
        (epoch("2026-02-07"), epoch("2026-02-08"), True),
    ]
    # Cada uno, lo mismo que leer sus minutos aparte (como se hacía antes, uno a uno).
    for p, last in zip(
        got,
        ("2026-02-02 23:59", "2026-02-04 23:59", "2026-02-06 23:59", "2026-02-07 11:59"),
        strict=True,
    ):
        alone = read(catalog, str(INST.id), pd.Timestamp(p["start"], unit="s", tz="UTC"), utc(last))
        [by_hand] = volprofile.profiles(alone, "day", 10.0, joins)
        assert p["volumes"] == np.round(by_hand.volumes, 4).tolist()
        assert (p["base"], p["poc"], p["val"], p["vah"]) == (
            by_hand.base,
            by_hand.poc,
            by_hand.val,
            by_hand.vah,
        )


def test_repeated_joins_count_once_in_the_tpo_and_the_volume_profile(
    synthetic: tuple[TestClient, str],
) -> None:
    client, run_id = synthetic
    join = str(epoch("2026-01-06"))
    params = {"period": "day", "row": 10, "joins": ",".join([join] * 3)}
    by_tpo = client.get(f"/api/runs/{run_id}/tpo", params=params).json()["profiles"]
    volume = client.get(f"/api/runs/{run_id}/volume-profile", params=params).json()["profiles"]
    assert [p["joined"] for p in by_tpo] == [p["joined"] for p in volume] == [[int(join)]]
