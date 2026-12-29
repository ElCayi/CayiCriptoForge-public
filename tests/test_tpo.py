"""El TPO del panel (panel/tpo.py): la regla de ATAS, la fila, los periodos y los POC desnudos."""

import json
import random
from fractions import Fraction
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.data import binance
from cayiforge.data.bars import INTERVALS, candles_to_bars
from cayiforge.panel import tpo
from cayiforge.panel.api import create_app

INST = binance.instrument("BTCUSDT")
CATALOG = Path(__file__).resolve().parents[1] / "data" / "catalog"
BINANCE_30M = "BTCUSDT-PERP.BINANCE-30-MINUTE-LAST-EXTERNAL"
HL_30M = "BTC-USD-PERP.HYPERLIQUID-30-MINUTE-LAST-EXTERNAL"


def utc(text: str) -> pd.Timestamp:
    return pd.Timestamp(text, tz="UTC")


def epoch(text: str) -> int:
    """El instante `text` en segundos UTC, como los manda la API."""
    return utc(text).value // 10**9


def panel(root: Path) -> TestClient:
    """La API del panel sobre los runs de `root`."""
    return TestClient(create_app(root), base_url="http://127.0.0.1:5173")


# Los 5 casos del informe de Mejora Continua (run 23): marcas por fila, de abajo arriba, y (POC,
# VAL, VAH) con la regla del código de ATAS.
ATAS_CASES = [
    ([1, 6, 1, 4, 8, 5, 5, 1, 1, 1], (4, 0, 6)),
    ([1, 5, 3, 5, 1], (3, 1, 3)),
    ([2, 5, 9, 8, 8, 5, 1, 1], (2, 0, 4)),
    ([3, 3, 3, 3], (2, 0, 2)),
    ([9, 4, 3, 2, 1, 1], (0, 0, 2)),
]


@pytest.mark.parametrize(("counts", "expected"), ATAS_CASES)
def test_poc_and_value_area_follow_the_atas_rule(
    counts: list[int], expected: tuple[int, int, int]
) -> None:
    assert tpo.value_area(counts) == expected
    assert tpo.poc(counts) == expected[0]


def reference_rule(counts: list[int], percent: int = 70) -> tuple[int, int, int]:
    """La regla de DynamicLevels.cs de ATAS (modo TPO) escrita aparte, como la de atas_rule.py.

    POC: más marcas; si empatan, la más cercana al centro (`middle`, en fracción); si sigue, la de
    arriba. VA: de dos en dos filas, el lado mayor y arriba si empatan, hasta `percent`.
    """
    middle = Fraction(len(counts) - 1, 2)
    best: tuple[int, Fraction, int] | None = None  # (marcas, distancia al centro, fila)
    for i, n in enumerate(counts):
        distance = abs(i - middle)
        if best is None or n > best[0]:
            best = (n, distance, i)
        elif n == best[0] and (distance < best[1] or (distance == best[1] and i > best[2])):
            best = (n, distance, i)
    assert best is not None
    poc = best[2]

    def next_two(edge: int, step: int) -> tuple[int, int, int]:
        """Las dos filas tras `edge` hacia `step` (±1): la última, sus marcas y cuántas hay."""
        marks = taken = 0
        row = edge
        for _ in range(2):
            if not 0 <= row + step < len(counts):
                break
            row += step
            taken += 1
            marks += counts[row]
        return row, marks, taken

    inside, high, low = counts[poc], poc, poc
    while inside * 100 < sum(counts) * percent and (high < len(counts) - 1 or low > 0):
        up, down = next_two(high, 1), next_two(low, -1)
        if up[1] >= down[1] and up[2] > 0:
            inside += up[1]
            high = up[0]
        elif down[2] > 0:
            inside += down[1]
            low = down[0]
        else:
            break
    return poc, low, high


def test_the_rule_matches_its_reference_copy_on_random_profiles() -> None:
    for counts, expected in ATAS_CASES:
        assert reference_rule(counts) == expected
    rng = random.Random(23)
    for _ in range(20_000):
        counts = [rng.randint(0, 9) for _ in range(rng.randint(1, 40))]
        if sum(counts) == 0:
            continue
        assert tpo.value_area(counts) == reference_rule(counts), counts


def test_the_row_is_the_nearest_of_the_1_2_5_ladder() -> None:
    assert tpo.row_size(55_000) == 10  # 11,8 $
    assert tpo.row_size(70_000) == 20  # 15 $: 20 queda más cerca que 10 en escala logarítmica
    assert tpo.row_size(70_700) == 20
    # El salto de 10 a 20 está en √200 × 70.000/15 ≈ 65.997 $, no en 70.700.
    assert tpo.row_size(65_990) == 10
    assert tpo.row_size(66_000) == 20
    assert tpo.row_size(147_500) == 20
    assert tpo.row_size(147_600) == 50
    assert tpo.row_size(4_000) == 1
    assert tpo.row_size(2_000) == 0.5


def test_periods_are_utc_days_weeks_from_monday_and_calendar_months() -> None:
    opens = pd.DatetimeIndex(
        [utc("2024-09-01 23:30"), utc("2024-09-02 00:00"), utc("2024-02-29 23:30")]
    )
    assert list(tpo.period_start(opens, "day")) == [
        utc("2024-09-01"),
        utc("2024-09-02"),
        utc("2024-02-29"),
    ]
    # El 2024-09-01 fue domingo: es de la semana del lunes 26 de agosto.
    assert list(tpo.period_start(opens, "week")) == [
        utc("2024-08-26"),
        utc("2024-09-02"),
        utc("2024-02-26"),
    ]
    assert list(tpo.period_start(opens, "month")) == [
        utc("2024-09-01"),
        utc("2024-09-01"),
        utc("2024-02-01"),
    ]
    assert tpo.period_end(utc("2024-02-01"), "month") == utc("2024-03-01")
    assert tpo.period_end(utc("2024-08-26"), "week") == utc("2024-09-02")
    assert tpo.period_end(utc("2024-09-01"), "day") == utc("2024-09-02")
    with pytest.raises(ValueError, match="unknown period"):
        tpo.period_start(opens, "year")


def candles(rows: list[tuple[str, float, float, float, float, float]]) -> pd.DataFrame:
    """Velas de 30m: (apertura, open, high, low, close, volume)."""
    return pd.DataFrame(
        [r[1:] for r in rows],
        index=pd.DatetimeIndex([utc(r[0]) for r in rows]),
        columns=["open", "high", "low", "close", "volume"],
    )


def test_each_30m_candle_marks_its_rows_and_one_without_volume_none() -> None:
    day = candles(
        [
            ("2024-09-02 00:00", 100, 129.9, 100, 120, 1),  # filas 10 a 12 (de 10 $)
            ("2024-09-02 00:30", 120, 130, 110, 110, 1),  # 11 a 13
            ("2024-09-02 01:00", 110, 190, 90, 110, 0),  # volumen 0: no marca (Pl-a)
            ("2024-09-02 03:00", 110, 115, 110, 112, 2),  # 11, tramo 6
        ]
    )
    [p] = tpo.profiles(day, "day", row=10)
    assert (p.start, p.end, p.row, p.base) == (utc("2024-09-02"), utc("2024-09-03"), 10, 10)
    assert p.counts.tolist() == [1, 3, 2, 1]
    assert p.slot.tolist() == [0, 1, 6]
    assert (p.low.tolist(), p.high.tolist()) == ([0, 1, 1], [2, 3, 1])
    assert (p.poc, p.open_row, p.close_row) == (1, 0, 1)
    assert p.slots == 48
    assert p.poc_price == 110


def test_each_profile_takes_its_row_from_its_own_open() -> None:
    days = candles(
        [
            ("2026-08-19 00:00", 64_696, 64_800, 64_600, 64_700, 1),
            ("2026-08-20 00:00", 69_323, 69_400, 69_300, 69_350, 1),
        ]
    )
    assert [p.row for p in tpo.profiles(days, "day")] == [10, 20]
    assert [p.row for p in tpo.profiles(days, "day", row=50)] == [50, 50]


def test_a_poc_is_touched_by_the_wick_of_a_later_candle() -> None:
    history = candles(
        [
            ("2024-09-02 00:00", 100, 105, 100, 101, 1),  # POC del 2 en la fila 100-110
            ("2024-09-03 00:00", 120, 130, 110.5, 125, 1),  # no llega a 110
            ("2024-09-03 00:30", 125, 125, 108, 120, 0),  # la pisa, pero sin volumen
            ("2024-09-03 01:00", 120, 121, 109.99, 120, 1),  # su mecha la pisa
            ("2024-09-04 00:00", 200, 205, 200, 205, 1),  # POC del 4: nadie lo pisa
        ]
    )
    profiles = tpo.profiles(history, "day", row=10)
    assert [p.poc_price for p in profiles] == [100, 120, 200]
    touched = tpo.first_touches(history, profiles, utc("2024-09-04 00:00"))
    assert touched == [utc("2024-09-03 01:00"), None, None]
    # Lo que pasa después de `until` no cuenta, pero la vela que abre en `until` sí.
    assert tpo.first_touches(history, profiles[:1], utc("2024-09-03 00:30")) == [None]
    assert tpo.first_touches(history, profiles[:1], utc("2024-09-03 01:00")) == [
        utc("2024-09-03 01:00")
    ]


def test_a_poc_is_touched_by_the_first_candle_of_the_next_period_with_its_high_on_the_row() -> None:
    # Un high justo en el borde de abajo de la fila del POC la marcaría (la fila k empieza en
    # k·row), así que la pisa; y la vela que abre justo al cierre del perfil ya cuenta.
    history = candles(
        [
            ("2024-09-02 00:00", 100, 105, 100, 101, 1),  # POC del 2 en la fila 100-110
            ("2024-09-03 00:00", 95, 100, 90, 95, 1),  # su high, justo en 100
        ]
    )
    profiles = tpo.profiles(history, "day", row=10)
    assert tpo.first_touches(history, profiles[:1], utc("2024-09-03 00:00")) == [
        utc("2024-09-03 00:00")
    ]


def write_catalog(path: Path, frame: pd.DataFrame) -> Path:
    """Un catálogo en `path` con las velas de 30m de `frame` (OHLCV indexadas por su apertura)."""
    catalog = ParquetDataCatalog(str(path))
    catalog.write_data([INST])
    catalog.write_data(candles_to_bars(frame, INST, INTERVALS["30m"]))
    return path


def write_run(root: Path, catalog: Path, instrument: str, first: str, last: str) -> str:
    """Un run de `instrument` sobre `catalog` cuya curva va de `first` a `last`."""
    run_id = "20260102-000000-tpo-ab12"
    run = root / "runs" / run_id
    run.mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({"run_id": run_id, "created_at": "2026-01-02"}))
    data = {"instrument": instrument, "bar": "1h", "catalog": str(catalog)}
    (run / "config.json").write_text(json.dumps({"data": data}))
    pd.DataFrame({"ts": [utc(first), utc(last)], "equity": [1.0, 1.0]}).to_parquet(
        run / "equity.parquet"
    )
    return run_id


@pytest.fixture
def synthetic(tmp_path: Path) -> tuple[TestClient, str]:
    """Velas de 30m del 2026-01-04 al 06 y un run del 5 a las 10:15 al 6 a las 12:00.

    Cada vela abarca 2 $. El 5, cada una sube 1 $ desde 100; el 6, cada una baja 2 $ desde 160. El
    4 tiene una sola vela, a 50 $, que nadie vuelve a pisar.
    """
    opens = pd.date_range(utc("2026-01-05"), utc("2026-01-06 23:30"), freq="30min")
    low = np.r_[100.0 + np.arange(48), 160.0 - 2 * np.arange(48)]
    frame = pd.DataFrame(
        {"open": low, "high": low + 2, "low": low, "close": low + 1, "volume": 1.0}, index=opens
    )
    old = pd.DataFrame(
        {"open": 50.0, "high": 50.0, "low": 50.0, "close": 50.0, "volume": 1.0},
        index=pd.DatetimeIndex([utc("2026-01-04 12:00")]),
    )
    write_catalog(tmp_path / "catalog", pd.concat([old, frame]))
    run_id = write_run(
        tmp_path, tmp_path / "catalog", str(INST.id), "2026-01-05 10:15", "2026-01-06 12:00"
    )
    return panel(tmp_path), run_id


def test_endpoint_gives_the_profiles_of_the_run_and_the_pocs_still_naked(
    synthetic: tuple[TestClient, str],
) -> None:
    client, run_id = synthetic
    got = client.get(f"/api/runs/{run_id}/tpo", params={"period": "day", "row": 10}).json()
    keys = {"instrument", "period", "source", "first", "end", "profiles", "pocs", "warnings"}
    assert set(got) == keys | {"quote_currency"}
    # La fila, en la moneda de cotización del instrumento según el catálogo (api.quote_of).
    assert got["quote_currency"] == "USDT"
    assert (got["period"], got["source"], got["warnings"]) == ("day", "30m", [])
    # El run va de la vela de 30m de las 10:00 del 5 a la de las 11:30 del 6 (contiene las 12:00),
    # pero el primer perfil va entero (Pr-a): `first` es la apertura de su día.
    assert got["first"] == epoch("2026-01-05")
    assert got["end"] == epoch("2026-01-06 12:00")
    first, second = got["profiles"]
    assert set(first) == {
        *("start", "end", "row", "base", "rows", "poc", "val", "vah", "open_row", "close_row"),
        *("slots", "cut", "missing", "marks", "joined", "ib", "singles", "tails"),
    }
    assert first["start"] == epoch("2026-01-05")
    assert (first["slots"], first["cut"], first["missing"]) == (48, False, 0)
    # Se dibuja desde el tramo 0 (las 00:00), con la apertura del día (100 $, fila 10)...
    assert first["marks"]["slot"] == list(range(48))
    assert (first["row"], first["base"], first["rows"]) == (10, 10, 5)
    assert (first["open_row"], first["close_row"]) == (0, 4)
    # ...y sus números son del día entero: 48 velas de 100 a 151 marcan 10, 12, 12, 12 y 10 veces
    # las filas 10 a 14, y el POC es la del centro, 120 $ (desde las 10:00 habría sido 130 $).
    assert (first["poc"], first["val"], first["vah"]) == (2, 0, 4)
    assert len(second["marks"]["slot"]) == 24  # hasta la vela de las 11:30
    assert second["cut"] is True
    pocs = got["pocs"]
    # El del día 4 (50 $) sigue desnudo; el del 5 (120-130 $) lo pisa la vela de las 08:00 del 6
    # (128-130 $); el del 6, que nadie pisa antes del fin del run, sigue desnudo.
    days = ("2026-01-04", "2026-01-05", "2026-01-06")
    assert pocs["start"] == [epoch(d) for d in days]
    assert pocs["price"][:2] == [50, 120]
    assert pocs["touched"] == [None, epoch("2026-01-06 08:00"), None]


def test_endpoint_takes_each_row_from_its_open_and_rejects_bad_params(
    synthetic: tuple[TestClient, str],
) -> None:
    client, run_id = synthetic
    auto = client.get(f"/api/runs/{run_id}/tpo").json()
    # De la apertura de cada uno: 120 × 15/70.000 ≈ 0,026 y 160 × 15/70.000 ≈ 0,034.
    assert [p["row"] for p in auto["profiles"]] == [0.02, 0.05]
    assert client.get(f"/api/runs/{run_id}/tpo", params={"period": "year"}).status_code == 400
    assert client.get(f"/api/runs/{run_id}/tpo", params={"row": 0.5}).status_code == 400
    assert client.get(f"/api/runs/{run_id}/tpo", params={"row": 20_000}).status_code == 400
    assert client.get("/api/runs/nope/tpo").status_code == 404
    week = client.get(f"/api/runs/{run_id}/tpo", params={"period": "week", "row": 5}).json()
    assert [p["start"] for p in week["profiles"]] == [epoch("2026-01-05")]


needs_catalog = pytest.mark.skipif(
    not all((CATALOG / "data" / "bar" / bars).exists() for bars in (BINANCE_30M, HL_30M)),
    reason="sin catálogo local de 30m",
)


@needs_catalog
def test_scene_4_of_the_mockup_on_hyperliquid(tmp_path: Path) -> None:
    # El 2026-08-27 empatan como POC las filas de 78.760, 78.780 y 78.800 (fila de 20 $): la regla
    # toma la más cercana al centro del día. Así salió en la maqueta que vio Cayi.
    run_id = write_run(
        tmp_path, CATALOG, "BTC-USD-PERP.HYPERLIQUID", "2026-04-13 10:00", "2026-11-07 20:00"
    )
    client = panel(tmp_path)
    got = client.get(f"/api/runs/{run_id}/tpo").json()
    assert got["warnings"] == [
        "the catalog has 30m candles of BTC-USD-PERP.HYPERLIQUID from 2026-07-26 13:00 UTC: "
        "no TPO before"
    ]
    by_day = {p["start"]: p for p in got["profiles"]}
    day = by_day[epoch("2026-08-27")]
    row, base = day["row"], day["base"]
    assert (row, day["rows"], day["cut"], day["missing"]) == (20, 114, False, 0)
    assert (base + day["poc"]) * row == 78_800
    assert ((base + day["val"]) * row, (base + day["vah"] + 1) * row) == (78_600, 80_180)
    counts = np.zeros(day["rows"], dtype=int)
    for low, high in zip(day["marks"]["low"], day["marks"]["high"], strict=True):
        counts[low : high + 1] += 1
    tied = [(base + i) * row for i in np.flatnonzero(counts == counts.max())]
    assert tied == [78_760, 78_780, 78_800]
    nov_3 = by_day[epoch("2026-11-03")]
    assert (nov_3["base"] + nov_3["poc"]) * nov_3["row"] == 77_760
    # El primero, el 2026-07-26, va desde las 13:00: el catálogo empieza ahí.
    assert got["profiles"][0]["missing"] == 26


@needs_catalog
def test_binance_weeks_of_the_mockup_with_their_naked_pocs(tmp_path: Path) -> None:
    run_id = write_run(
        tmp_path, CATALOG, "BTCUSDT-PERP.BINANCE", "2024-09-01 00:01", "2024-10-01 00:00"
    )
    client = panel(tmp_path)
    got = client.get(f"/api/runs/{run_id}/tpo", params={"period": "week"}).json()
    by_week = {p["start"]: p for p in got["profiles"]}
    for start, poc, val, vah in [
        ("2024-09-02", 54_340, 53_220, 57_670),
        ("2024-09-09", 58_020, 55_060, 58_470),
        ("2024-09-16", 62_980, 59_940, 64_130),
        ("2024-09-23", 65_700, 63_520, 66_170),
    ]:
        week = by_week[epoch(start)]
        row, base = week["row"], week["base"]
        assert row == 10
        assert (base + week["poc"]) * row == poc
        assert ((base + week["val"]) * row, (base + week["vah"] + 1) * row) == (val, vah)
    # La del 26 de agosto va entera aunque el run empiece el domingo 1 a las 00:01 (Pr-a): desde
    # su lunes, y con el POC y la VA de la semana entera (no 58.110, el de su domingo).
    first_week = by_week[epoch("2024-08-26")]
    assert got["first"] == epoch("2024-08-26")
    assert (first_week["cut"], first_week["missing"]) == (False, 0)
    assert (first_week["marks"]["slot"][0], len(first_week["marks"]["slot"])) == (0, 7 * 48)
    # Igual si empieza justo a las 00:00 del domingo.
    midnight = write_run(
        tmp_path / "midnight", CATALOG, "BTCUSDT-PERP.BINANCE", "2024-09-01", "2024-10-01"
    )
    week_from_midnight = (
        panel(tmp_path / "midnight")
        .get(f"/api/runs/{midnight}/tpo", params={"period": "week"})
        .json()
    )
    assert week_from_midnight["first"] == epoch("2024-08-26")
    assert week_from_midnight["profiles"][0] == first_week
    row, base = first_week["row"], first_week["base"]
    assert (base + first_week["poc"]) * row == 59_130
    assert ((base + first_week["val"]) * row, (base + first_week["vah"] + 1) * row) == (
        57_710,
        60_540,
    )
    pocs = got["pocs"]
    first = got["first"]
    # Los de antes del run que llegan son los que seguían desnudos al empezar.
    for start, touched in zip(pocs["start"], pocs["touched"], strict=True):
        assert start >= epoch("2024-08-26") or touched is None or touched >= first
    assert len(pocs["start"]) > len(got["profiles"])


@pytest.fixture
def run_start(tmp_path: Path) -> Path:
    """Velas de 30m del sábado 2026-01-03 al martes 6, para ver dónde empieza un run.

    El 3, una vela a 70 $. El 4 (domingo), velas a 50 $ hasta las 23:00 y la de las 23:30, a 80 $.
    El 5, la de las 00:00 pisa los 70 $; luego 27 velas a 200 $ hasta las 13:30 y 20 a 300 $ hasta
    el final: el POC del día entero es 200, y desde las 10:00 sería 300. El 6, dos velas a 400 $.
    """
    rows = [("2026-01-03 12:00", 70.0)]
    rows += [(f"2026-01-04 {h:02}:{m:02}", 50.0) for h in range(24) for m in (0, 30)][:-1]
    rows += [("2026-01-04 23:30", 80.0), ("2026-01-05 00:00", 65.0)]
    day = pd.date_range(utc("2026-01-05 00:30"), utc("2026-01-05 23:30"), freq="30min")
    rows += [(str(t), 200.0 if t < utc("2026-01-05 14:00") else 300.0) for t in day]
    rows += [("2026-01-06 00:00", 400.0), ("2026-01-06 00:30", 400.0)]
    low = np.array([price for _, price in rows])
    high = np.where(low == 65.0, 75.0, low + 1)
    frame = pd.DataFrame(
        {"open": low, "high": high, "low": low, "close": low, "volume": 1.0},
        index=pd.DatetimeIndex([utc(t) for t, _ in rows]),
    )
    return write_catalog(tmp_path / "catalog", frame)


def tpo_of_run(root: Path, catalog: Path, first: str, last: str) -> dict:
    """El TPO por días (fila de 10 $) de un run sobre `catalog` de `first` a `last`."""
    run = root / f"run-{len(list(root.glob('run-*')))}"
    run_id = write_run(run, catalog, str(INST.id), first, last)
    return panel(run).get(f"/api/runs/{run_id}/tpo", params={"period": "day", "row": 10}).json()


def test_a_run_from_midnight_starts_with_its_own_day(run_start: Path, tmp_path: Path) -> None:
    got = tpo_of_run(tmp_path, run_start, "2026-01-05 00:00", "2026-01-06 01:00")
    # El primer instante (las 00:00) es del día 5: la vela de las 23:30 del 4 no se dibuja sola.
    assert got["first"] == epoch("2026-01-05")
    first = got["profiles"][0]
    assert (first["start"], first["marks"]["slot"][0]) == (epoch("2026-01-05"), 0)
    lines = got["pocs"]
    pocs = {
        start: (price, touched)
        for start, price, touched in zip(
            lines["start"], lines["price"], lines["touched"], strict=True
        )
    }
    # El día 4 entra entero como perfil anterior: su POC es 50 $, no los 80 $ de su última vela.
    assert pocs[epoch("2026-01-04")] == (50, None)
    # Y el del 3, pisado justo por la primera vela del run, llega prolongado hasta ella.
    assert pocs[epoch("2026-01-03")] == (70, epoch("2026-01-05"))


def test_the_first_profile_is_drawn_whole_whenever_the_run_starts(
    run_start: Path, tmp_path: Path
) -> None:
    at_midnight = tpo_of_run(tmp_path, run_start, "2026-01-05 00:00", "2026-01-06 01:00")
    midday = tpo_of_run(tmp_path, run_start, "2026-01-05 10:15", "2026-01-06 01:00")
    # Entero (Pr-a): el mismo perfil, marcas y apertura incluidas, empiece el run cuando empiece.
    full, midday_first = at_midnight["profiles"][0], midday["profiles"][0]
    assert full == midday_first
    assert midday["first"] == at_midnight["first"] == epoch("2026-01-05")
    assert (midday_first["marks"]["slot"][0], len(midday_first["marks"]["slot"])) == (0, 48)
    assert (full["base"] + full["poc"]) * full["row"] == 200
    assert at_midnight["pocs"]["price"][-2] == midday["pocs"]["price"][-2] == 200


def test_a_poc_touched_before_the_run_but_inside_its_first_period_is_drawn(
    run_start: Path, tmp_path: Path
) -> None:
    # El POC del 3 (70 $) lo pisa la vela de las 00:00 del 5: antes de un run de las 10:15, pero
    # dentro de su primer día, que se dibuja entero (Pr-a). Se ve llegar a esa vela.
    midday = tpo_of_run(tmp_path, run_start, "2026-01-05 10:15", "2026-01-06 01:00")
    lines = midday["pocs"]
    pairs = zip(lines["price"], lines["touched"], strict=True)
    pocs = dict(zip(lines["start"], pairs, strict=True))
    assert pocs[epoch("2026-01-03")] == (70, epoch("2026-01-05"))


def test_the_last_half_hour_does_not_count_if_the_run_ends_inside_it(tmp_path: Path) -> None:
    # El POC del día 4 (100 $) solo lo pisa la vela de las 12:00 del 5. Un run que acaba a las
    # 12:15 no ve esa vela entera: ni marca ni pisa, y el día queda cortado por el run, no con un
    # tramo que falta (P1 de revisor-9: como el perfil de volumen).
    rows = [("2026-01-04 00:00", 100.0)]
    rows += [(str(t), 200.0) for t in pd.date_range(utc("2026-01-05"), periods=24, freq="30min")]
    rows += [("2026-01-05 12:00", 95.0)]  # de 95 a 105 $
    low = np.array([price for _, price in rows])
    frame = pd.DataFrame(
        {
            "open": low,
            "high": np.where(low == 95, 105, low + 1),
            "low": low,
            "close": low,
            "volume": 1,
        },
        index=pd.DatetimeIndex([utc(t) for t, _ in rows]),
    )
    catalog = write_catalog(tmp_path / "catalog", frame)
    inside = tpo_of_run(tmp_path, catalog, "2026-01-05 00:00", "2026-01-05 12:15")
    [day] = inside["profiles"]
    assert (len(day["marks"]["slot"]), day["missing"], day["cut"]) == (24, 0, True)
    assert inside["end"] == epoch("2026-01-05 12:30")
    assert inside["pocs"]["touched"][0] is None
    # Si acaba a las 12:30, la vela es suya entera.
    whole = tpo_of_run(tmp_path, catalog, "2026-01-05 00:00", "2026-01-05 12:30")
    assert (len(whole["profiles"][0]["marks"]["slot"]), whole["profiles"][0]["missing"]) == (25, 0)
    assert whole["pocs"]["touched"][0] == epoch("2026-01-05 12:00")


def test_the_30m_candles_are_cached_until_a_file_of_the_catalog_changes(tmp_path: Path) -> None:
    opens = pd.date_range(utc("2026-01-05"), periods=4, freq="30min")
    frame = pd.DataFrame(
        {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1.0}, index=opens
    )
    path = write_catalog(tmp_path / "catalog", frame)
    catalog = ParquetDataCatalog(str(path))
    instrument = str(INST.id)
    cached = tpo._all_candles(catalog, instrument)
    assert tpo._all_candles(ParquetDataCatalog(str(path)), instrument) is cached
    assert len(tpo.history(catalog, instrument, utc("2026-01-05 00:30"))) == 2
    # Un archivo nuevo (como un --pull del grabador) se ve en la siguiente petición.
    later = frame.set_axis(opens + pd.Timedelta(1, "D"))
    catalog.write_data(candles_to_bars(later, INST, INTERVALS["30m"]))
    assert len(tpo.history(catalog, instrument, utc("2026-01-07"))) == 8
    # Y uno reescrito con el mismo nombre (como una reingesta), también.
    [old] = (path / "data" / "bar" / BINANCE_30M).glob("2026-01-05*.parquet")
    other = write_catalog(tmp_path / "other", frame * 2)
    [new] = (other / "data" / "bar" / BINANCE_30M).glob("2026-01-05*.parquet")
    assert new.name == old.name
    old.write_bytes(new.read_bytes())
    assert tpo.history(catalog, instrument, utc("2026-01-07")).low.tolist()[:4] == [198.0] * 4


# Single prints y colas, escritos a mano: marcas por fila (de abajo arriba), los tramos de single
# prints y las colas (vendedora, compradora) con un mínimo de filas.
TAIL_CASES = [
    # Cola vendedora de 5 filas arriba; abajo, 2 single prints, que no llegan a cola.
    ([1, 1, 3, 4, 2, 1, 1, 1, 1, 1], 5, [(0, 1), (5, 9)], ((5, 9), None)),
    # Con un mínimo de 2, la de abajo también es cola.
    ([1, 1, 3, 4, 2, 1, 1, 1, 1, 1], 2, [(0, 1), (5, 9)], ((5, 9), (0, 1))),
    # Una cola de una sola fila, con un mínimo de 1.
    ([1, 3, 2], 1, [(0, 0)], (None, (0, 0))),
    # Todo el perfil en single prints (una media hora): sin colas.
    ([1, 1, 1], 1, [(0, 2)], (None, None)),
    ([1], 1, [(0, 0)], (None, None)),
    # El POC en un extremo (abajo): ese extremo no tiene cola; arriba, sí.
    ([5, 2, 1, 1], 2, [(2, 3)], ((2, 3), None)),
    # Single prints solo por dentro: no son cola.
    ([2, 1, 1, 3], 1, [(1, 2)], (None, None)),
    # Sin single prints.
    ([2, 3, 2], 1, [], (None, None)),
    # Una fila vacía (un juntado con un hueco de precio) no es single print: corta el tramo.
    ([1, 0, 1, 3], 1, [(0, 0), (2, 2)], (None, (0, 0))),
]


@pytest.mark.parametrize(("counts", "min_rows", "singles", "expected"), TAIL_CASES)
def test_single_prints_and_tails_of_hand_written_profiles(
    counts: list[int],
    min_rows: int,
    singles: list[tuple[int, int]],
    expected: tuple[tuple[int, int] | None, tuple[int, int] | None],
) -> None:
    assert tpo.single_prints(np.array(counts)) == singles
    assert tpo.tails(np.array(counts), min_rows) == expected


def test_a_tail_has_five_rows_or_more_by_default() -> None:
    # De fábrica (lo que usa el servidor si la petición no trae `tail_rows`), 5 filas: una tira de
    # 4 single prints abajo no es cola; una de 5, sí.
    assert tpo.tails(np.array([1, 1, 1, 1, 3])) == (None, None)
    assert tpo.tails(np.array([1, 1, 1, 1, 1, 3])) == (None, (0, 4))


def test_the_initial_balance_is_the_first_hour_of_a_day() -> None:
    day = candles(
        [
            ("2024-09-02 00:00", 100, 129.9, 100, 120, 1),  # filas 10 a 12
            ("2024-09-02 00:30", 120, 135, 115, 130, 1),  # 11 a 13
            ("2024-09-02 01:00", 130, 190, 90, 110, 1),  # ya no es IB
            ("2024-09-03 00:30", 110, 115, 110, 112, 1),  # el 3, sin la media hora de las 00:00
            ("2024-09-04 00:00", 110, 115, 110, 112, 1),  # el 4, con la de las 00:00
            ("2024-09-04 01:00", 110, 190, 110, 112, 1),  # y la de la 01:00, sin la de las 00:30
        ]
    )
    first, second, third = tpo.profiles(day, "day", row=10)
    # En filas del perfil, cuya base es la 9 (90 $).
    assert first.base == 9
    assert first.ib == (1, 4)
    assert second.ib is None
    # Un IB a medias (un hueco del catálogo a las 00:30) no es IB, aunque tenga dos tramos.
    assert third.ib is None
    # En semana y en mes, nada (solo en perfiles de día).
    assert all(p.ib is None for p in tpo.profiles(day, "week", row=10))


def three_days() -> pd.DataFrame:
    """Tres días (2 al 4 de septiembre de 2024) y el 6, con el 5 vacío: velas que suben 10 $."""
    opens = [f"2024-09-0{d} {h:02d}:00" for d in (2, 3, 4, 6) for h in range(0, 24, 3)]
    rows = [
        (t, 100.0 + 10 * i, 115.0 + 10 * i, 100.0 + 10 * i, 110.0 + 10 * i, 1.0)
        for i, t in enumerate(opens)
    ]
    return candles(rows)


def test_a_joined_profile_is_counted_as_one_over_all_its_candles() -> None:
    history = three_days()
    joins = {utc("2024-09-03"), utc("2024-09-04")}
    merged, last = tpo.profiles(history, "day", row=10, joins=joins)
    assert (merged.start, merged.end, merged.slots) == (utc("2024-09-02"), utc("2024-09-05"), 144)
    # La cuenta a mano: todas las velas de los tres días, en un perfil, con la fila de la apertura.
    by_hand = history[history.index < utc("2024-09-05")]
    low = (by_hand.low.to_numpy() // 10).astype(int)
    high = (by_hand.high.to_numpy() // 10).astype(int)
    counts = tpo.marks_per_row(low - low.min(), high - low.min())
    assert merged.base == low.min()
    assert merged.counts.tolist() == counts.tolist()
    assert (merged.poc, merged.val, merged.vah) == tpo.value_area(counts.tolist())
    # Sus tramos se cuentan desde su apertura: el 4 a las 03:00 es el 48 × 2 + 6.
    assert merged.slot.tolist()[-7] == 96 + 6
    assert last.start == utc("2024-09-06")


def test_a_join_continues_with_the_next_period_that_has_candles() -> None:
    # El 5 no tiene velas: unir el 4 con lo siguiente se lleva el 6, con el 5 dentro.
    days = three_days()
    merged, *rest = tpo.profiles(
        days[days.index >= utc("2024-09-04")],
        "day",
        row=10,
        joins={utc("2024-09-05")},
    )
    assert (merged.start, merged.end, rest) == (utc("2024-09-04"), utc("2024-09-07"), [])
    # Una unión que no sigue a ningún perfil no hace nada.
    alone = tpo.profiles(days, "day", row=10, joins={utc("2024-09-07")})
    assert [p.start for p in alone] == [utc(f"2024-09-0{d}") for d in (2, 3, 4, 6)]


def test_a_join_at_the_open_or_the_close_of_a_profile_is_not_inside_it() -> None:
    # Las de otro run del mismo instrumento pueden caer justo en sus bordes: no lo juntan.
    p = tpo.Span(utc("2024-09-02"), utc("2024-09-05"))
    inside = utc("2024-09-03")
    assert tpo.joined_in(p, {p.start, inside, p.end}) == [inside.value // 10**9]


def test_endpoint_joins_profiles_and_says_which(
    synthetic: tuple[TestClient, str], tmp_path: Path
) -> None:
    client, run_id = synthetic
    url = f"/api/runs/{run_id}/tpo"
    params = {"period": "day", "row": 10, "joins": str(epoch("2026-01-06"))}
    got = client.get(url, params=params).json()
    [merged] = got["profiles"]
    assert (merged["start"], merged["end"]) == (epoch("2026-01-05"), epoch("2026-01-07"))
    assert merged["joined"] == [epoch("2026-01-06")]
    assert (merged["slots"], merged["cut"]) == (96, True)
    # Lo mismo que contar a mano las velas de los dos días que cuentan (hasta la de las 11:30).
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    history = tpo.history(catalog, str(INST.id), utc("2026-01-06 11:30"))
    two = history[history.index >= utc("2026-01-05")]
    [by_hand] = tpo.profiles(two, "day", row=10, joins={utc("2026-01-06")})
    assert (merged["poc"], merged["val"], merged["vah"]) == (by_hand.poc, by_hand.val, by_hand.vah)
    # Sus POC prolongados: el del 4 y el del juntado, no los del 5 y el 6.
    assert got["pocs"]["start"] == [epoch("2026-01-04"), epoch("2026-01-05")]
    assert got["pocs"]["end"][1] == epoch("2026-01-07")
    # El IB es el de su primer día; los single prints y las colas, del juntado.
    assert merged["ib"] is not None
    assert set(merged["tails"]) == {"sell", "buy"}


def test_endpoint_rejects_bad_joins_and_tail_rows_out_of_range(
    synthetic: tuple[TestClient, str],
) -> None:
    client, run_id = synthetic
    url = f"/api/runs/{run_id}/tpo"
    # A las 12:00 no empieza ningún día; un lunes sí empieza una semana.
    assert client.get(url, params={"joins": str(epoch("2026-01-06 12:00"))}).status_code == 400
    assert client.get(url, params={"joins": "mañana"}).status_code == 400
    monday = str(epoch("2026-01-05"))
    assert client.get(url, params={"period": "week", "joins": monday}).status_code == 200
    too_many = ",".join([monday] * (tpo.MAX_JOINS + 1))
    assert client.get(url, params={"joins": too_many}).status_code == 400
    assert client.get(url, params={"tail_rows": 0}).status_code == 400
    assert client.get(url, params={"tail_rows": 51}).status_code == 400
    # En milisegundos (un Date.now()), muy lejos o antes de 1970: 400 con su porqué, no 500, en el
    # TPO y en el de volumen.
    for path in ("tpo", "volume-profile"):
        for wrong in (str(epoch("2026-01-06") * 1000), "864000000000", "-86400"):
            got = client.get(f"/api/runs/{run_id}/{path}", params={"joins": wrong})
            assert (got.status_code, got.json()["detail"]) == (
                400,
                "joins must be seconds since 1970",
            )


def test_endpoint_tail_rows_sets_how_many_rows_make_a_tail(
    synthetic: tuple[TestClient, str],
) -> None:
    client, run_id = synthetic
    url = f"/api/runs/{run_id}/tpo"
    # Con filas de 1 $, el día 5 tiene una cola de una fila en cada extremo (una vela que sube 1 $
    # cada media hora deja un single print en cada borde): salen con un mínimo de 1, no con 50.
    few = client.get(url, params={"row": 1, "tail_rows": 1}).json()["profiles"][0]["tails"]
    many = client.get(url, params={"row": 1, "tail_rows": 50}).json()["profiles"][0]["tails"]
    assert few != many
    assert many == {"sell": None, "buy": None}
