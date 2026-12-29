"""La API del panel sobre un run y un catálogo de prueba, con cifras que se cuentan a mano."""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.backtest import hold_ref, metric_help, store
from cayiforge.data import binance, ledger, reconstruct
from cayiforge.data.bars import INTERVALS, bar_type, candles_to_bars, resample
from cayiforge.panel import __main__ as cli
from cayiforge.panel import api, chart, freshness, glossary
from cayiforge.panel.api import create_app
from cayiforge.panel.chart import WEEK, bar_open

INST = binance.instrument("BTCUSDT")
T0 = pd.Timestamp("2026-01-01", tz="UTC")
RUN = "20260102-000000-test-ab12"
# El hash del <style> del logo de Lightweight Charts en la CSP (api.py), y de dónde se saca.
LOGO_STYLE_HASH = "3pRED1tOXas1FXFoPb9TGCjmYe9XQsmO9OV23khV2nY="
LWC = store.REPO / "web/node_modules/lightweight-charts/dist/lightweight-charts.production.mjs"


def minutes(*ms: float) -> list[pd.Timestamp]:
    return [T0 + pd.Timedelta(minutes=m) for m in ms]


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    """Un catálogo con 6 h de velas de 1m (y de 1h) y un run sobre él.

    El precio de cierre de cada vela de 1m es 100 + los minutos desde T0 a su apertura. La curva
    tiene un punto cada 30 minutos, de 00:30 a 05:00, con equity = minutos desde T0; en el último,
    liq_distance es NaN. Dos fills: justo al cierre de 01:00 y medio segundo después.
    """
    opens = pd.date_range(T0, periods=6 * 60, freq="1min")
    close = 100.0 + np.arange(len(opens))
    candles = pd.DataFrame(
        {"open": close, "high": close + 0.5, "low": close - 0.5, "close": close, "volume": 1.0},
        index=opens,
    )
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    catalog.write_data([INST])
    catalog.write_data(candles_to_bars(candles, INST, INTERVALS["1m"]))
    catalog.write_data(candles_to_bars(resample(candles, INTERVALS["1h"]), INST, INTERVALS["1h"]))

    run = tmp_path / "runs" / RUN
    run.mkdir(parents=True)
    (run / "run.json").write_text(
        json.dumps(
            {
                "run_id": RUN,
                "name": "test",
                "created_at": "2026-01-02T00:00:00+00:00",
                "git": {"commit": "abc", "dirty": False},
            }
        )
    )
    (run / "config.json").write_text(
        json.dumps(
            {
                "data": {"instrument": str(INST.id), "bar": "1m", "catalog": str(catalog.path)},
                "strategy": {"path": "x:Y", "params": {"levels": 3}},
            }
        )
    )
    (run / "metrics.json").write_text('{"total_return": 0.1, "profit_factor": NaN}')
    every_30 = range(30, 301, 30)
    pd.DataFrame(
        {
            "ts": minutes(*every_30),
            "equity": [float(m) for m in every_30],
            "liq_distance": [0.5] * (len(every_30) - 1) + [np.nan],
        }
    ).to_parquet(run / "equity.parquet")
    pd.DataFrame(
        {
            "ts_event": minutes(60, 60 + 0.5 / 60),
            "order_side": ["BUY", "SELL"],
            "price": [160.0, 161.0],
            "quantity": [0.1, 0.1],
        }
    ).to_parquet(run / "fills.parquet")
    pd.DataFrame({"level": [0, 1], "price": [150.0, 170.0]}).to_parquet(run / "levels.parquet")
    (tmp_path / "runs" / ".partial-run").mkdir()  # uno a medio escribir no cuenta
    return TestClient(create_app(tmp_path), base_url="http://127.0.0.1:5173")


def test_bar_open_puts_the_close_instant_in_the_bar_that_ends() -> None:
    one_hour = INTERVALS["1h"]
    assert bar_open(pd.Timestamp("2026-01-01 01:00", tz="UTC"), one_hour) == T0
    after = pd.Timestamp("2026-01-01 01:00:00.001", tz="UTC")
    assert bar_open(after, one_hour) == T0 + pd.Timedelta("1h")


def test_the_week_opens_on_monday_and_its_close_instant_is_of_the_week_that_ends() -> None:
    monday = pd.Timestamp("2026-01-05", tz="UTC")  # T0 es jueves, como la época de pandas
    week = pd.Timedelta(7, "D")
    assert bar_open(T0, WEEK) == monday - week
    assert bar_open(pd.Timestamp("2026-01-11 23:59", tz="UTC"), WEEK) == monday  # domingo
    assert bar_open(monday + week, WEEK) == monday  # el lunes 00:00 es su cierre
    assert bar_open(monday + week + pd.Timedelta(1, "ms"), WEEK) == monday + week
    assert bar_open(pd.Timestamp("1970-01-01", tz="UTC"), WEEK).day_name() == "Monday"
    opens = chart.candle_opens(T0, pd.Timestamp("2026-01-20", tz="UTC"), WEEK)
    assert opens.tolist() == [monday - week, monday, monday + week, monday + 2 * week]


def test_lists_runs_with_their_index_row(client: TestClient) -> None:
    (row,) = client.get("/api/runs").json()
    assert row["run_id"] == RUN
    assert row["param_levels"] == 3
    assert row["created_at"] == "2026-01-02T00:00:00+00:00"
    assert row["profit_factor"] is None  # NaN en metrics.json


def test_a_run_without_git_state_is_listed_and_shown(client: TestClient, tmp_path: Path) -> None:
    old = tmp_path / "runs" / "20250101-000000-old-0000"
    shutil.copytree(tmp_path / "runs" / RUN, old)
    run = json.loads((old / "run.json").read_text())
    del run["git"]
    (old / "run.json").write_text(json.dumps(run | {"run_id": old.name}))
    rows = client.get("/api/runs").json()
    assert [(r["run_id"], r["git_commit"], r["git_dirty"]) for r in rows] == [
        (RUN, "abc", False),
        (old.name, None, None),
    ]
    body = client.get(f"/api/runs/{old.name}").json()
    assert body["provenance"]["simulator_changes"] is None
    assert [w["code"] for w in body["provenance"]["warnings"]] == ["code_unknown"]


def test_run_detail(client: TestClient) -> None:
    body = client.get(f"/api/runs/{RUN}").json()
    hold = {k: body["metrics"].pop(k) for k in hold_ref.METRICS}
    assert body["metrics"] == {"total_return": 0.1, "profit_factor": None}
    # Su config de prueba no es la de un run: sin hold, y la ficha dice por qué.
    assert hold["hold_return"] == hold["excess_vs_hold"] == "not available"
    assert hold["hold_check"].startswith("not available: ")
    assert list(body["tables"]) == ["equity", "fills", "levels"]
    assert body["tables"]["equity"] == ["ts", "equity", "liq_distance"]
    assert body["config"]["strategy"]["params"] == {"levels": 3}
    assert body["provenance"] == {
        "simulator_changes": [],
        "simulator_untracked": [],
        "warnings": [],
    }


def test_help_says_how_to_show_each_metric(client: TestClient) -> None:
    body = client.get("/api/help").json()
    assert list(body["metrics"]) == list(metric_help.METRICS)  # en el orden en que se enseñan
    assert body["metrics"]["total_return"] | {"help": ""} == {
        "group": "Performance", "label": "Total return", "help": "", "kind": "pct", "signed": True,
        "glossary": "Nocional, margen y equity", "unit": "%", "scale": 100, "decimals": 2,
        "blocks": [], "warn": None, "related": None,
    }  # fmt: skip
    # Una ficha con el esquema (metric_help.Block) llega con sus bloques, como los lee help.ts.
    hold = body["metrics"]["hold_return"]
    assert hold["blocks"][0] == {
        "title": "Incluye", "text": metric_help.METRICS["hold_return"].blocks[0].text, "rows": [],
    }  # fmt: skip
    assert "No es la estrategia Hold" in hold["warn"]
    assert body["glossary"] == glossary.read(api.GLOSSARY)
    assert list(body["warnings"]) == [*metric_help.WARNINGS, *metric_help.PROVENANCE_WARNINGS]
    assert body["values"]["grid_stop_reason"]["out of range"]["label"] == "Out of range"
    assert list(body["provenance"]) == list(metric_help.PROVENANCE)
    assert list(body["trials"]) == list(metric_help.TRIALS)


def test_help_rows_carry_their_category_to_the_panel(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Comprueba que una fila con categoría llega por /api/help como la lee help.ts.

    `[etiqueta, significado, categoría]`, y la de dos, `[etiqueta, significado]` (P3 de
    revisor-15). El smoke pinta esta misma forma y mira que la categoría sale en negrita
    (`PYTHON_CARD`, web/smoke.mjs).
    """
    block = metric_help.Block(
        "Qué ves", rows=(("▲ ▼", "compras y ventas", "fills"), ("┈┈┈", "niveles del grid"))
    )
    cagr = metric_help.METRICS["cagr"]
    monkeypatch.setitem(metric_help.METRICS, "cagr", replace(cagr, blocks=(block,)))
    shown = client.get("/api/help").json()["metrics"]["cagr"]["blocks"]
    assert shown == [
        {
            "title": "Qué ves",
            "text": None,
            "rows": [["▲ ▼", "compras y ventas", "fills"], ["┈┈┈", "niveles del grid"]],
        }
    ]


def help_cards() -> list[metric_help.Metric | metric_help.Note]:
    """Las métricas y las notas de avisos, valores con código, procedencia y pruebas.

    Los valores con código (`VALUE_NOTES`: la comprobación del hold, el motivo de parada del grid,
    el cuadre de su reparto y FILO) también llegan por /api/help.
    """
    return [
        *metric_help.METRICS.values(),
        *metric_help.WARNINGS.values(),
        *(note for notes in metric_help.VALUE_NOTES.values() for note in notes.values()),
        *metric_help.PROVENANCE.values(),
        *metric_help.PROVENANCE_WARNINGS.values(),
        *metric_help.TRIALS.values(),
    ]


def test_help_blocks_are_well_formed() -> None:
    """Comprueba que cada bloque de una ficha tiene título y algo debajo, y cada fila, lo suyo.

    Y que el "Ojo" y las relacionadas, si están, no van vacíos. help.ts pinta lo que llegue: un
    bloque vacío sería una línea perdida del tope.
    """
    for item in help_cards():
        for block in item.blocks:
            assert block.title and (block.text or block.rows), item.label
            # Dos (etiqueta, significado) o tres (con la categoría), y ninguno vacío.
            assert all(len(row) in (2, 3) and all(row) for row in block.rows), item.label
        assert item.warn != "" and item.related != "", item.label


def test_the_ojo_starts_like_a_sentence() -> None:
    """Comprueba que el texto de cada "Ojo" empieza en mayúscula (Fi-11, docs/panel.md).

    Va debajo de su título, así que es el principio de una frase.
    """
    for item in help_cards():
        if item.warn:
            assert item.warn[0].isupper(), item.label


def test_hold_return_warns_its_pessimism_in_the_ojo() -> None:
    """Comprueba que el pesimismo del hold (hold_ref.py, Hd-7a) va entero en el "Ojo".

    Sus reajustes del funding van sin comisión ni deslizamiento: la vara queda más alta para el
    run, nunca más baja. Es una advertencia, así que va al "Ojo" (docs/panel.md, "Las fichas de
    ayuda"), con las dos cosas y quién sale ganando, y no en otro bloque.
    """
    hold = metric_help.METRICS["hold_return"]
    assert hold.warn is not None
    assert "sin comisión ni deslizamiento" in hold.warn and "la vara queda" in hold.warn
    assert not any("comisión" in (b.text or "") and "sin" in (b.text or "") for b in hold.blocks)


def test_every_glossary_term_the_help_cites_exists() -> None:
    terms = glossary.read(api.GLOSSARY)
    cited = {m.glossary for m in help_cards()} - {None}
    assert cited - set(terms) == set()


def test_glossary_entries_span_their_lines_and_drop_links(tmp_path: Path) -> None:
    path = tmp_path / "g.md"
    path.write_text(
        "# Título\n\n- **Run.** Una ejecución, en su carpeta de `runs/`.\n"
        "  [backtest.md](backtest.md).\n- **Hueco honesto.** No se rellena.\n\nOtra cosa.\n"
    )
    assert glossary.read(path) == {
        "Run": "Una ejecución, en su carpeta de `runs/`. backtest.md.",
        "Hueco honesto": "No se rellena.",
    }
    assert glossary.read(tmp_path / "no-existe.md") == {}


def test_reads_every_glossary_entry() -> None:
    bullets = re.findall(r"^- \*\*", api.GLOSSARY.read_text(encoding="utf-8"), re.MULTILINE)
    assert len(bullets) == len(glossary.read(api.GLOSSARY))


def test_the_run_says_how_many_positions_are_still_open(client: TestClient, tmp_path: Path) -> None:
    run = tmp_path / "runs" / RUN
    assert client.get(f"/api/runs/{RUN}").json()["open_positions"] is None  # sin trades.parquet
    pd.DataFrame({"net_pnl": [1.0, 2.0, 3.0], "closed": [True, False, True]}).to_parquet(
        run / "trades.parquet"
    )
    assert client.get(f"/api/runs/{RUN}").json()["open_positions"] == 1
    pd.DataFrame({"net_pnl": [], "closed": []}).to_parquet(run / "trades.parquet")
    assert client.get(f"/api/runs/{RUN}").json()["open_positions"] == 0


@pytest.mark.parametrize(
    "closed, still_open",
    [
        (pa.array([True, None, False], type=pa.bool_()), 2),
        (pa.array([None, None], type=pa.bool_()), 2),
        (pa.array([1.0, float("nan"), 0.0]), 3),
        (pa.array(["True", "False"]), 2),
    ],
)
def test_a_closed_that_is_not_true_counts_as_open(
    client: TestClient, tmp_path: Path, closed: pa.Array, still_open: int
) -> None:
    # runner.trades escribe siempre un booleano sin nulos. Si no, lo prudente es contar la fila
    # como abierta: así sale el aviso de que la tabla no suma el Net PnL (revisor, ronda 17, m-2).
    pq.write_table(pa.table({"closed": closed}), tmp_path / "runs" / RUN / "trades.parquet")
    assert client.get(f"/api/runs/{RUN}").json()["open_positions"] == still_open


def test_table_in_columns_with_ms_and_nulls(client: TestClient) -> None:
    body = client.get(f"/api/runs/{RUN}/tables/equity").json()
    assert body["ts"][0] == int((T0 + pd.Timedelta("30min")).timestamp() * 1000)
    assert body["liq_distance"][-2:] == [0.5, None]


def test_chart_hourly(client: TestClient) -> None:
    body = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1h"}).json()
    hour = 3600
    t0 = int(T0.timestamp())
    # De la vela que contiene 00:30 a la que contiene 05:00 (que es su cierre): 00:00 a 04:00.
    assert body["candles"]["time"] == [t0 + h * hour for h in range(5)]
    assert body["candles"]["close"] == [100.0 + 60 * h + 59 for h in range(5)]
    # Cada vela, con el último punto de la curva a su cierre.
    assert body["series"]["equity"] == [60.0, 120.0, 180.0, 240.0, 300.0]
    assert body["series"]["liq_distance"][-1] is None
    # El fill justo a la 01:00 es de la vela que cierra entonces; el de después, de la siguiente.
    assert body["fills"]["time"] == [t0, t0 + hour]
    assert body["fills"]["order_side"] == ["BUY", "SELL"]
    assert body["levels"] == [150.0, 170.0]
    assert body["warnings"] == []
    assert body["gaps"] == {"time": [], "missing": []}


def test_chart_by_minute_holds_the_last_known_value(client: TestClient) -> None:
    body = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1m", "series": "equity"}).json()
    t0 = int(T0.timestamp())
    times = body["candles"]["time"]
    assert times[0] == t0 + 29 * 60 and times[-1] == t0 + 299 * 60
    assert len(times) == 271
    equity = dict(zip(times, body["series"]["equity"], strict=True))
    assert equity[t0 + 29 * 60] == 30.0  # cierra a las 00:30, con el primer punto
    assert equity[t0 + 58 * 60] == 30.0  # cierra a las 00:59: aún no hay otro
    assert equity[t0 + 59 * 60] == 60.0
    assert list(body["series"]) == ["equity"]
    assert body["fills"]["time"] == [t0 + 59 * 60, t0 + 60 * 60]


def test_chart_leaves_the_entry_price_null_without_a_position(
    client: TestClient, tmp_path: Path
) -> None:
    # Como las guarda el simulador: sin posición, avg_px 0 y liq_price NaN; la última fila es la
    # de una liquidación (posición 0, avg_px 0). La 6.ª y la 7.ª, un corto abierto sin liq_price,
    # como en d4e2: ningún precio positivo lo liquida, y ese hueco se queda.
    nan = np.nan
    pd.DataFrame(
        {
            "ts": minutes(*range(30, 301, 30)),
            "position": [0.0, 1.0, 1.0, 1.0, 1.0, -1.0, -1.0, -1.0, -1.0, 0.0],
            "avg_px": [0.0, 150.0, 150.0, 160.0, 160.0, 200.0, 200.0, 210.0, 210.0, 0.0],
            "liq_price": [nan, 120.0, 120.0, 130.0, 130.0, nan, nan, 250.0, 250.0, nan],
        }
    ).to_parquet(tmp_path / "runs" / RUN / "equity.parquet")
    url = f"/api/runs/{RUN}/chart"
    body = client.get(url, params={"tf": "1h"}).json()
    assert body["series"]["avg_px"] == [150.0, 160.0, 200.0, 210.0, None]
    assert body["series"]["liq_price"] == [120.0, 130.0, None, 250.0, None]
    assert body["series"]["position"][-1] == 0.0
    # Sin pedir `position`, la regla la lee igual.
    body = client.get(url, params={"tf": "1h", "series": "avg_px"}).json()
    assert body["series"] == {"avg_px": [150.0, 160.0, 200.0, 210.0, None]}
    # En 1m, de la vela de 00:29 a la de 00:58 cierran con la primera fila, aún sin posición.
    minute = client.get(url, params={"tf": "1m", "series": "avg_px"}).json()["series"]["avg_px"]
    assert minute[:30] == [None] * 30 and minute[30] == 150.0


def test_the_worst_liquidation_distance_takes_the_minimum_of_each_candle() -> None:
    # Filas cada 30 min. En la 1.ª hora, un roce (0.01) que cierra lejos (0.4); la 2.ª, sin
    # posición; la 3.ª, una fila con posición y otra sin ella. En 1m, las velas sin filas toman la
    # siguiente, la del tramo de 30 min que las contiene: la de 01:00 a 01:01, la de 01:30 (sin
    # posición), y la de 02:15 a 02:16, la de 02:30.
    curve = pd.DataFrame(
        {
            "ts": minutes(30, 60, 90, 120, 150, 180),
            "liq_distance": [0.3, 0.4, np.nan, np.nan, 0.2, np.nan],
            "liq_distance_worst": [0.01, 0.4, np.nan, np.nan, 0.2, np.nan],
        }
    )
    hours = pd.date_range(T0, periods=3, freq="1h")
    by_hour = chart.series_at_candles(curve, hours, INTERVALS["1h"])
    assert by_hour.liq_distance.tolist() == pytest.approx([0.4, np.nan, np.nan], nan_ok=True)
    assert by_hour.liq_distance_worst.tolist() == pytest.approx([0.01, np.nan, 0.2], nan_ok=True)
    opens = pd.DatetimeIndex(minutes(29, 59, 60, 135))
    by_minute = chart.series_at_candles(curve, opens, INTERVALS["1m"])
    worst = by_minute.liq_distance_worst.tolist()
    assert worst == pytest.approx([0.01, 0.4, np.nan, 0.2], nan_ok=True)
    assert by_minute.liq_distance.tolist() == pytest.approx([0.3, 0.4, 0.4, np.nan], nan_ok=True)


def test_chart_sends_the_position_of_each_fill_in_fills_parquet(
    client: TestClient, tmp_path: Path
) -> None:
    # fills.parquet al revés y con un fill fuera de las velas del catálogo delante: cada fill
    # lleva su posición en la tabla tal como está, no la de los que se enseñan.
    run = tmp_path / "runs" / RUN
    fills = pd.read_parquet(run / "fills.parquet")
    late = fills.iloc[[0]].assign(ts_event=minutes(390))
    stored = pd.concat([late, fills.iloc[::-1]], ignore_index=True)
    stored.to_parquet(run / "fills.parquet")
    body = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1h"}).json()
    t0 = int(T0.timestamp())
    assert body["fills"]["fill"] == [1, 2]
    assert body["fills"]["time"] == [t0 + 3600, t0]
    sent = body["fills"]["ts_event"]
    assert sent == [stored.ts_event[i].value // 10**6 for i in body["fills"]["fill"]]


def test_chart_keeps_the_columns_of_a_fills_table_without_rows(
    client: TestClient, tmp_path: Path
) -> None:
    run = tmp_path / "runs" / RUN
    fills = pd.read_parquet(run / "fills.parquet").iloc[:0]
    fills.to_parquet(run / "fills.parquet")
    body = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1h"}).json()
    assert body["fills"] == {"time": [], "fill": [], **{c: [] for c in fills.columns}}


def test_chart_marks_an_old_liquidation_with_null_for_what_it_did_not_keep(
    client: TestClient, tmp_path: Path
) -> None:
    # Como d1ee y 8c40: run.json sin `after_fills`. La tabla de fills, sin `order_type` ni el fill
    # de la liquidación, es la de un run anterior a runner.fills: sintética, ningún run guardado es
    # así (d1ee tiene los dos). Lo que falta llega null, nunca false; sin reparto (no es un grid),
    # tampoco Liquidation loss ni forfeit. El precio es el de la liquidación, aun sin fill.
    run = tmp_path / "runs" / RUN
    meta = json.loads((run / "run.json").read_text())
    at = T0 + pd.Timedelta("05:00:00")
    liq = {"ts": at.value, "price": 99.5, "backstop": True, "position": 1.0, "avg_px": 120.0}
    (run / "run.json").write_text(json.dumps(meta | {"liquidation": liq}))
    body = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1h"}).json()
    assert body["events"] == [
        {"kind": "liquidation", "time": int((at - pd.Timedelta("1h")).timestamp()),
         "ts": at.value // 10**6, "fill": None, "fills": [], "price": 99.5, "backstop": True,
         "after_fills": None, "liquidation_loss": None, "forfeit": None, "forfeit_reason": None},
    ]  # fmt: skip
    # Ningún run guardado sale sin `backstop`, pero tampoco sería false.
    del liq["backstop"]
    (run / "run.json").write_text(json.dumps(meta | {"liquidation": liq}))
    (event,) = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1h"}).json()["events"]
    assert event["backstop"] is None


def test_chart_sends_the_marks_in_time_order(client: TestClient, tmp_path: Path) -> None:
    # La liquidación se construye antes que el stop, pero aquí llega después: van por su instante.
    run = tmp_path / "runs" / RUN
    meta = json.loads((run / "run.json").read_text())
    at = T0 + pd.Timedelta("05:00:00")
    liq = {"ts": at.value, "price": 99.5, "backstop": False, "position": 1.0, "avg_px": 120.0}
    (run / "run.json").write_text(json.dumps(meta | {"liquidation": liq}))
    metrics = {"grid_stop_ts": "2026-01-01T02:00:00+00:00", "grid_stop_reason": "out of range"}
    (run / "metrics.json").write_text(json.dumps(metrics))
    marks = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1h"}).json()["events"]
    assert [m["kind"] for m in marks] == ["stop", "liquidation"]


def test_chart_marks_a_stop_without_a_fill_with_its_reason(
    client: TestClient, tmp_path: Path
) -> None:
    # Un grid parado sin posición no deja fill: la marca sale de las métricas. Justo a las 02:00,
    # el cierre de la vela de la 01:00.
    metrics = {"grid_stop_ts": "2026-01-01T02:00:00+00:00", "grid_stop_reason": "order denied: x"}
    (tmp_path / "runs" / RUN / "metrics.json").write_text(json.dumps(metrics))
    body = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1h"}).json()
    (stop,) = body["events"]
    assert stop["kind"] == "stop" and stop["time"] == int(T0.timestamp()) + 3600
    seen = (stop["reason"], stop["detail"], stop["fill"], stop["fills"], stop["price"])
    assert seen == ("order denied", "x", None, [], None)
    assert stop["reason"] in metric_help.STOP_REASONS
    # Fuera de las velas del catálogo, como un fill, no sale.
    metrics["grid_stop_ts"] = "2026-01-01T07:00:00+00:00"
    (tmp_path / "runs" / RUN / "metrics.json").write_text(json.dumps(metrics))
    assert client.get(f"/api/runs/{RUN}/chart", params={"tf": "1h"}).json()["events"] == []


def test_chart_puts_a_mark_in_the_candle_of_its_instant_in_ns_like_the_fills(
    client: TestClient, tmp_path: Path
) -> None:
    # Medio microsegundo tras el cierre de la vela de la 01:00 ya es la de las 02:00: con el
    # instante truncado a ms, la marca caería una vela antes que un fill del mismo instante.
    run = tmp_path / "runs" / RUN
    at = pd.Timestamp("2026-01-01 02:00:00.0000005", tz="UTC")
    metrics = {"grid_stop_ts": at.isoformat(), "grid_stop_reason": "out of range"}
    (run / "metrics.json").write_text(json.dumps(metrics))
    fills = pd.read_parquet(run / "fills.parquet")
    fills.assign(ts_event=[fills.ts_event[0], at]).to_parquet(run / "fills.parquet")
    body = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1h"}).json()
    (stop,) = body["events"]
    assert stop["time"] == body["fills"]["time"][1] == int(T0.timestamp()) + 2 * 3600
    assert stop["ts"] == at.value // 10**6


def test_chart_does_not_mark_the_last_close_of_a_run_that_is_not_a_grid(
    client: TestClient, tmp_path: Path
) -> None:
    # Sin las tablas de un grid, todos los fills son a mercado y nada distingue el cierre al
    # acabar los datos de una señal.
    run = tmp_path / "runs" / RUN
    fills = pd.read_parquet(run / "fills.parquet").assign(order_type="MARKET")
    fills.to_parquet(run / "fills.parquet")
    assert client.get(f"/api/runs/{RUN}/chart", params={"tf": "1h"}).json()["events"] == []


def test_chart_says_what_the_catalog_does_not_cover(client: TestClient, tmp_path: Path) -> None:
    # El run sigue hasta las 07:00 con un fill a las 06:30, pero el catálogo acaba a las 06:00.
    run = tmp_path / "runs" / RUN
    equity = pd.read_parquet(run / "equity.parquet")
    later = pd.DataFrame({"ts": minutes(420), "equity": [420.0], "liq_distance": [0.5]})
    pd.concat([equity, later]).to_parquet(run / "equity.parquet")
    fills = pd.read_parquet(run / "fills.parquet")
    late_fill = fills.iloc[[0]].assign(ts_event=minutes(390))
    pd.concat([fills, late_fill]).to_parquet(run / "fills.parquet")

    body = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1h"}).json()
    assert len(body["candles"]["time"]) == 6  # de 00:00 a 05:00; la de 06:00 no está
    assert len(body["fills"]["time"]) == 2  # el de las 06:30 no tiene vela donde ir
    assert body["warnings"] == [
        "the catalog lacks 1 of the 7 1h candles (it has 2026-01-01 00:00 to 2026-01-01 05:00 UTC)",
        "fills outside those candles, not shown: 1",
    ]


def test_chart_marks_the_candles_missing_inside_the_run(client: TestClient, tmp_path: Path) -> None:
    # Otro catálogo, sin las velas de 1m de 01:00 a 01:09 ni de 02:00 a 02:02, ni la de 1h de
    # 02:00.
    opens = pd.date_range(T0, periods=6 * 60, freq="1min")
    candles = pd.DataFrame(
        {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}, index=opens
    )
    hourly = resample(candles, INTERVALS["1h"])
    holed = ParquetDataCatalog(str(tmp_path / "holed"))
    holed.write_data([INST])
    minute_hole = ((opens >= minutes(60)[0]) & (opens < minutes(70)[0])) | (
        (opens >= minutes(120)[0]) & (opens < minutes(123)[0])
    )
    holed.write_data(candles_to_bars(candles[~minute_hole], INST, INTERVALS["1m"]))
    hour_hole = hourly.index == minutes(120)[0]
    holed.write_data(candles_to_bars(hourly[~hour_hole], INST, INTERVALS["1h"]))
    config = tmp_path / "runs" / RUN / "config.json"
    data = json.loads(config.read_text())
    data["data"]["catalog"] = str(holed.path)
    config.write_text(json.dumps(data))

    t0 = int(T0.timestamp())
    by_minute = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1m"}).json()
    # Cada hueco, por la primera vela que hay tras él.
    assert by_minute["gaps"] == {"time": [t0 + 70 * 60, t0 + 123 * 60], "missing": [10, 3]}
    by_hour = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1h"}).json()
    assert by_hour["gaps"] == {"time": [t0 + 3 * 3600], "missing": [1]}


def test_chart_warms_up_with_the_closes_before_the_run(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # En 1m, el run empieza en la vela de 00:29 y el catálogo a las 00:00: calienta con lo que hay.
    t0 = int(T0.timestamp())
    body = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1m"}).json()
    assert body["warmup"] == {
        "time": [t0 + m * 60 for m in range(29)],
        "close": [100.0 + m for m in range(29)],
        "volume": [1.0] * 29,
    }
    # En 1h, el run empieza en la primera vela del catálogo: nada antes.
    by_hour = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1h"}).json()
    assert by_hour["warmup"] == {"time": [], "close": [], "volume": []}
    # Como mucho, WARMUP velas: las de justo antes.
    monkeypatch.setattr(chart, "WARMUP", 10)
    body = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1m"}).json()
    assert body["warmup"]["time"] == [t0 + m * 60 for m in range(19, 29)]


def test_a_hole_in_the_warmup_is_skipped_and_is_not_a_gap(
    client: TestClient, tmp_path: Path
) -> None:
    # Otro catálogo, sin las velas de 1m de 00:10 a 00:14, antes del run.
    opens = pd.date_range(T0, periods=6 * 60, freq="1min")
    close = 100.0 + np.arange(len(opens))
    volume = 1.0 + np.arange(len(opens)) / 4
    candles = pd.DataFrame(
        {"open": close, "high": close, "low": close, "close": close, "volume": volume}, index=opens
    )
    hole = (opens >= minutes(10)[0]) & (opens < minutes(15)[0])
    holed = ParquetDataCatalog(str(tmp_path / "holed"))
    holed.write_data([INST])
    holed.write_data(candles_to_bars(candles[~hole], INST, INTERVALS["1m"]))
    config = tmp_path / "runs" / RUN / "config.json"
    data = json.loads(config.read_text())
    data["data"]["catalog"] = str(holed.path)
    config.write_text(json.dumps(data))

    t0 = int(T0.timestamp())
    body = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1m"}).json()
    kept = [m for m in range(29) if not 10 <= m < 15]
    assert body["warmup"]["time"] == [t0 + m * 60 for m in kept]
    # Cada volumen, con su vela: el hueco tampoco los descuadra.
    assert body["warmup"]["volume"] == [1.0 + m / 4 for m in kept]
    assert body["gaps"] == {"time": [], "missing": []}


def note_reconstructed(
    raw: Path,
    event: str,
    identifier: str,
    at: str = "2026-01-01T12:00:00Z",
    **spans: list[list[int]],
) -> None:
    """Añade al registro de reconstruct.py en `raw`/hyperliquid un `filled` o un `revoked`.

    `at`, cuándo se anotó (por defecto, antes de lanzar el run de `client`). `spans`, cada campo
    de tramos del suceso, en minutos desde T0: `[primero, último]` seguidos.
    """
    t0 = int(T0.timestamp() * 1000)
    ms = {k: [[t0 + m * 60_000 for m in s] for s in v] for k, v in spans.items()}
    record: dict = {"at": at, "event": event, "bar_type": identifier}
    if event == "filled":
        opens = ledger.expand(ms["filled"], 60_000)
        record["minutes"] = [[m, "1", "1", "1", "1", "1", 1] for m in sorted(opens)]
    else:
        record |= {"removed": [], "gone": [], **ms}
    ledger.append(raw / "hyperliquid" / reconstruct.LOG, record)


def test_chart_gives_the_reconstructed_minutes_in_force_in_every_timeframe(
    client: TestClient, tmp_path: Path
) -> None:
    # El registro va junto al catálogo del run (tmp_path/catalog): en tmp_path/raw/hyperliquid.
    raw = tmp_path / "raw"
    minute = str(bar_type(INST.id, INTERVALS["1m"]))
    note_reconstructed(raw, "filled", minute, filled=[[10, 10], [60, 69], [180, 184], [330, 330]])
    note_reconstructed(raw, "revoked", minute, removed=[[65, 65]], gone=[[66, 66]])
    other = str(bar_type("BTC-USD-PERP.HYPERLIQUID", INTERVALS["1m"]))
    note_reconstructed(raw, "filled", other, filled=[[120, 125]])

    t0 = int(T0.timestamp())
    by_minute = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1m"}).json()
    # El run va de la vela de 00:29 a la de 04:59: ni la de 00:10 ni la de 05:30; lo revocado
    # parte el tramo de 01:00, y lo de otro instrumento no sale.
    assert by_minute["reconstructed"] == {
        "start": [t0 + 60 * 60, t0 + 67 * 60, t0 + 180 * 60],
        "end": [t0 + 64 * 60, t0 + 69 * 60, t0 + 184 * 60],
    }
    # En 1h, las mismas, de minutos: la de 00:10 cae en la vela de 00:00, pero antes del run.
    by_hour = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1h"}).json()
    assert by_hour["reconstructed"] == by_minute["reconstructed"]


def test_chart_cuts_the_reconstructed_minutes_at_the_edges_of_the_run(
    client: TestClient, tmp_path: Path
) -> None:
    minute = str(bar_type(INST.id, INTERVALS["1m"]))
    note_reconstructed(tmp_path / "raw", "filled", minute, filled=[[28, 29], [299, 300]])
    t0 = int(T0.timestamp())
    # Las velas de 1m del run, de 00:29 a 04:59: entran la primera y la última, y no la de antes
    # ni la de después, aunque en 1h caigan en las velas de 00:00 y 04:00.
    edges = {"start": [t0 + 29 * 60, t0 + 299 * 60], "end": [t0 + 29 * 60, t0 + 299 * 60]}
    for tf in ("1m", "1h"):
        body = client.get(f"/api/runs/{RUN}/chart", params={"tf": tf}).json()
        assert body["reconstructed"] == edges, tf


def test_chart_gives_the_reconstructed_minutes_as_the_run_saw_them(
    client: TestClient, tmp_path: Path
) -> None:
    raw = tmp_path / "raw"
    minute = str(bar_type(INST.id, INTERVALS["1m"]))
    note_reconstructed(raw, "filled", minute, filled=[[60, 69]])
    note_reconstructed(raw, "filled", minute, at="2026-01-02T00:00:01Z", filled=[[180, 184]])
    note_reconstructed(raw, "revoked", minute, at="2026-01-03T00:00:00Z", removed=[[60, 69]])
    t0 = int(T0.timestamp())
    # El run se lanzó el 2026-01-02 a las 00:00 (created_at): ni el relleno de un segundo después
    # ni la revocación del día siguiente los vio.
    seen = {"start": [t0 + 60 * 60], "end": [t0 + 69 * 60]}
    for tf in ("1m", "1h"):
        body = client.get(f"/api/runs/{RUN}/chart", params={"tf": tf}).json()
        assert body["reconstructed"] == seen, tf


def test_chart_without_reconstructed_minutes_in_the_run(client: TestClient, tmp_path: Path) -> None:
    empty = {"start": [], "end": []}
    # Sin registro.
    assert client.get(f"/api/runs/{RUN}/chart").json()["reconstructed"] == empty
    # Con él, pero de minutos de otro día.
    minute = str(bar_type(INST.id, INTERVALS["1m"]))
    note_reconstructed(tmp_path / "raw", "filled", minute, filled=[[24 * 60, 24 * 60 + 9]])
    for tf in ("1m", "1h"):
        body = client.get(f"/api/runs/{RUN}/chart", params={"tf": tf}).json()
        assert body["reconstructed"] == empty


def test_chart_refuses_too_many_candles(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api, "MAX_CANDLES", 100)
    too_many = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1m"})
    assert too_many.status_code == 413
    assert "271 1m candles" in too_many.json()["detail"]
    assert client.get(f"/api/runs/{RUN}/chart", params={"tf": "1h"}).status_code == 200


def hyperliquid_catalog(path: Path, *batches: pd.DatetimeIndex) -> None:
    """Escribe en `path` velas de 1m de Hyperliquid que abren en `batches`, un archivo por lote."""
    spec = CryptoPerpetual.to_dict(binance.instrument("BTCUSDC"))
    inst = CryptoPerpetual.from_dict(spec | {"id": "BTC-USD-PERP.HYPERLIQUID", "raw_symbol": "BTC"})
    catalog = ParquetDataCatalog(str(path))
    catalog.write_data([inst])
    for opens in batches:
        candles = pd.DataFrame(
            {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1.0}, index=opens
        )
        catalog.write_data(candles_to_bars(candles, inst, INTERVALS["1m"]))


def test_warns_when_hyperliquid_is_more_than_seven_days_old(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog"
    # Dos archivos: cuenta el que acaba más tarde. La última vela abre a las 00:59 y cierra a la 1.
    hyperliquid_catalog(
        catalog,
        pd.date_range(T0 + pd.Timedelta(minutes=30), periods=30, freq="1min"),
        pd.date_range(T0, periods=10, freq="1min"),
    )
    close = T0 + pd.Timedelta(hours=1)
    assert freshness.last_close(catalog) == close
    assert freshness.warnings(catalog, close + pd.Timedelta(days=7)) == []
    [stale] = freshness.warnings(catalog, close + pd.Timedelta(days=7.44))
    assert (stale["code"], stale["text"]) == (
        "hyperliquid_stale",
        "HL data 7.5 days old: run record-hyperliquid.sh --pull",
    )
    # La barra, corta; la ruta entera del script, en la ayuda.
    assert "`scripts/record-hyperliquid.sh --pull`" in stale["help"]
    # La edad, hacia arriba a la décima: un minuto pasado el umbral ya no dice "7.0", y 7,1 días
    # justos siguen siendo 7.1.
    for age, shown in [
        (pd.Timedelta(days=7, minutes=1), "7.1"),
        (pd.Timedelta(days=7.1), "7.1"),
        (pd.Timedelta(days=7.11), "7.2"),
    ]:
        [warning] = freshness.warnings(catalog, close + age)
        assert warning["text"].startswith(f"HL data {shown} days old"), age


def test_warns_without_hyperliquid_candles(client: TestClient, tmp_path: Path) -> None:
    text = "No HL 1m candles: run record-hyperliquid.sh --pull"
    missing = [("hyperliquid_missing", text)]
    # El panel mira data/catalog, que aquí no existe (el catálogo de `client` está en otra carpeta).
    assert [(w["code"], w["text"]) for w in client.get("/api/warnings").json()] == missing
    # Un catálogo con velas, pero solo de Binance, avisa igual.
    assert [(w["code"], w["text"]) for w in freshness.warnings(tmp_path / "catalog", T0)] == missing
    hyperliquid_catalog(tmp_path / "data" / "catalog", pd.date_range(T0, periods=3, freq="1min"))
    assert [w["code"] for w in client.get("/api/warnings").json()] == ["hyperliquid_stale"]


def test_warns_when_the_hyperliquid_catalog_cannot_be_read(
    client: TestClient, tmp_path: Path
) -> None:
    catalog = tmp_path / "data" / "catalog"
    hyperliquid_catalog(catalog, pd.date_range(T0, periods=3, freq="1min"))
    # Una copia a mano con un nombre que no es el de Nautilus: get_intervals no la entiende.
    folder = catalog / "data" / "bar" / freshness.HYPERLIQUID_1M
    (folder / "backup_old.parquet").write_bytes(b"")
    response = client.get("/api/warnings")
    assert response.status_code == 200
    [unreadable] = response.json()
    assert unreadable["code"] == "catalog_unreadable"
    # En la barra, solo el tipo; el mensaje, en la ayuda.
    assert unreadable["text"] == "Could not check HL data: ValueError"
    assert unreadable["help"].startswith("No se pudo leer qué tramos tiene la carpeta")
    assert "El error: `ValueError: " in unreadable["help"]


def test_data_warnings_help_says_the_threshold_of_stale_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = tmp_path / "catalog"
    hyperliquid_catalog(catalog, pd.date_range(T0, periods=3, freq="1min"))
    late = T0 + pd.Timedelta(days=30)
    [missing] = freshness.warnings(tmp_path / "empty", late)
    assert missing["help"].startswith("El catálogo (data/catalog) no tiene velas de 1m")
    # El umbral, de la constante y no escrito a mano: con el de la receta de docs/panel.md también.
    for after, said in [(pd.Timedelta(days=7), "7 días"), (pd.Timedelta(days=1), "1 día")]:
        monkeypatch.setattr(freshness, "STALE_AFTER", after)
        [stale] = freshness.warnings(catalog, late)
        assert f"cerró hace más de {said}. El servidor graba" in stale["help"]
    monkeypatch.setattr(freshness, "STALE_AFTER", pd.Timedelta(hours=1.5))
    assert "cerró hace más de 1,5 h." in freshness.warnings(catalog, late)[0]["help"]


def test_interface_never_stores_index_html_but_caches_hashed_assets(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<script src=/assets/index-ab12.js></script>")
    (dist / "assets" / "index-ab12.js").write_text("")
    client = TestClient(create_app(tmp_path, static_dir=dist), base_url="http://127.0.0.1:5173")
    # no-store, y no no-cache: con no-cache, Chromium guarda la página en su back-forward cache.
    for url in ["/", "/index.html", "/?run=x", "/?page=data"]:
        assert client.get(url).headers["cache-control"] == "no-store"
    etag = client.get("/").headers["etag"]
    not_modified = client.get("/", headers={"if-none-match": etag})
    assert not_modified.headers["cache-control"] == "no-store"
    assert "cache-control" not in client.get("/assets/index-ab12.js").headers


def assert_csp3_once(answer: Response) -> None:
    """Comprueba que `answer` lleva las cabeceras de Csp-3, una sola vez cada una."""
    assert answer.headers.get_list("cross-origin-resource-policy") == ["same-origin"]
    assert answer.headers.get_list("referrer-policy") == ["no-referrer"]


def test_every_answer_carries_the_content_security_policy(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<script src=/assets/index-ab12.js></script>")
    (dist / "assets" / "index-ab12.js").write_text("")
    client = TestClient(create_app(tmp_path, static_dir=dist), base_url="http://127.0.0.1:5173")
    answers = [
        client.get("/"),
        client.get("/assets/index-ab12.js"),
        client.get("/assets/nope.js"),
        client.get("/api/runs"),
        client.get("/api/runs/nope"),
        client.get("/api/runs", headers={"host": "evil.example"}),
    ]
    assert [a.status_code for a in answers] == [200, 200, 404, 200, 404, 400]
    for answer in answers:
        assert answer.headers["content-security-policy"] == api.CONTENT_SECURITY_POLICY
        assert answer.headers["x-content-type-options"] == "nosniff"
        assert_csp3_once(answer)
    parts = [d.partition(" ") for d in api.CONTENT_SECURITY_POLICY.split("; ")]
    directives = {name: value for name, _, value in parts}
    assert directives == {
        "default-src": "'none'",
        "script-src": "'self'",
        "style-src": f"'self' 'sha256-{LOGO_STYLE_HASH}'",
        "img-src": "'self' data:",
        "connect-src": "'self'",
        "worker-src": "'none'",
        "base-uri": "'none'",
        "form-action": "'none'",
        "frame-ancestors": "'none'",
    }


def test_an_unexpected_error_also_carries_the_headers(tmp_path: Path) -> None:
    app = create_app(tmp_path)

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("boom")

    answer = TestClient(app, raise_server_exceptions=False).get("http://127.0.0.1:5173/boom")
    assert answer.status_code == 500
    assert answer.headers["content-security-policy"] == api.CONTENT_SECURITY_POLICY
    assert answer.headers["x-content-type-options"] == "nosniff"
    assert_csp3_once(answer)


def test_no_swagger_redoc_or_openapi(client: TestClient) -> None:
    for url in ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"]:
        assert client.get(url).status_code == 404


@pytest.mark.skipif(not LWC.is_file(), reason="sin web/node_modules (pnpm --dir web install)")
def test_the_policy_lets_through_the_style_of_the_lightweight_charts_logo() -> None:
    # El único <style> en línea del panel: si Lightweight Charts cambia su texto al subirla, el
    # navegador lo bloquea. Aquí se ve antes que en el smoke.
    found = re.findall(r"""innerText\s*=\s*(["'`])(a#tv-attr-logo\{.*?)\1""", LWC.read_text())
    assert len(found) == 1
    digest = base64.b64encode(hashlib.sha256(found[0][1].encode()).digest()).decode()
    assert digest == LOGO_STYLE_HASH


def test_only_answers_to_this_machine(client: TestClient) -> None:
    assert client.get("/api/runs", headers={"host": "evil.example"}).status_code == 400
    assert client.get("/api/runs", headers={"host": "localhost:5173"}).status_code == 200


@pytest.mark.parametrize(
    ("url", "status"),
    [
        ("/api/runs/nope", 404),
        ("/api/runs/.partial-run", 404),
        (f"/api/runs/{RUN}/tables/nope", 404),
        (f"/api/runs/{RUN}/tables/run.json", 404),
        (f"/api/runs/{RUN}/chart?tf=2m", 400),
        (f"/api/runs/{RUN}/chart?tf=4h&series=ts", 400),
        (f"/api/runs/{RUN}/chart?series=equity,nope", 400),
        (f"/api/runs/{RUN}/chart?tf=5m", 404),  # el catálogo no tiene velas de 5m
    ],
)
def test_rejects(client: TestClient, url: str, status: int) -> None:
    assert client.get(url).status_code == status


def test_candles_keep_the_catalog_prices_without_float_noise(tmp_path: Path) -> None:
    # Nautilus guarda los precios en punto fijo; as_double() los divide y da 58998.899999999994.
    prices = [58998.9, 58905.3, 58513.1]
    volumes = [12309.319, 0.1, 2.3]
    opens = pd.date_range(T0, periods=len(prices), freq="1min")
    candles = pd.DataFrame(
        {"open": prices, "high": prices, "low": prices, "close": prices, "volume": volumes},
        index=opens,
    )
    catalog = ParquetDataCatalog(str(tmp_path))
    catalog.write_data([INST])
    catalog.write_data(candles_to_bars(candles, INST, INTERVALS["1m"]))
    got = chart.candles(catalog, str(INST.id), INTERVALS["1m"], opens)
    assert got.open.tolist() == got.close.tolist() == prices
    assert got.volume.tolist() == volumes


@pytest.mark.skipif(shutil.which("git") is None, reason="sin git")
def test_runs_and_shelves_from_a_worktree_are_the_main_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ni un GIT_DIR heredado (de un hook, por ejemplo) que lo lleve a otro repo, ni la config
    # global o del sistema, con sus hooks y su firma de commits.
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    main, worktree, clone = tmp_path / "main", tmp_path / "wt", tmp_path / "clone"

    def git(*args: str) -> None:
        subprocess.run(["git", *args], check=True, capture_output=True)

    git("init", "-q", str(main))
    git("-C", str(main), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
        "commit", "-q", "--allow-empty", "-m", "init")  # fmt: skip
    git("-C", str(main), "worktree", "add", "-q", str(worktree))
    git("clone", "-q", str(main), str(clone))
    (main / "runs").mkdir()
    (worktree / "runs").mkdir()  # uno viejo, de antes: no cuenta
    main, worktree, clone = main.resolve(), worktree.resolve(), clone.resolve()
    assert cli.roots(None, None, main) == cli.roots(None, None, worktree) == (main, main)
    assert store.runs_location(worktree) == main / "runs"  # y ahí los guarda el backtest
    assert cli.roots(tmp_path, None, worktree) == (tmp_path.resolve(), main)
    assert cli.roots(None, None, clone) == (clone, clone)  # un clon no busca los de otro
    assert cli.roots(None, None, tmp_path) == (tmp_path.resolve(),) * 2  # fuera de un repo


MONDAY = pd.Timestamp("2025-12-29", tz="UTC")


def daily_candles(skip: list[str]) -> pd.DataFrame:
    """Velas de 1d del miércoles 2025-12-31 al jueves 2026-02-05, sin los días de `skip`.

    El día k desde el lunes 2025-12-29 abre en 100 + k, cierra en 100.5 + k, llega de 99 + k a
    101 + k y mueve 0.1 (siete veces 0.1 son 0.7000000000000001 en coma flotante).
    """
    days = pd.date_range("2025-12-31", "2026-02-05", freq="1D", tz="UTC")
    days = days[~days.isin(pd.DatetimeIndex(skip, tz="UTC"))]
    k = np.asarray((days - MONDAY).days, dtype=float)
    return pd.DataFrame(
        {"open": 100 + k, "high": 101 + k, "low": 99 + k, "close": 100.5 + k, "volume": 0.1},
        index=days,
    )


def test_weeks_are_monday_to_monday_and_drop_those_the_days_cut() -> None:
    # La del 29-dic, cortada al principio (los días empiezan el miércoles), y la del 2-feb, al
    # final (acaban el jueves), no salen; la del 12-ene, sin su miércoles, se hace con 6 días.
    weeks = chart.weekly(daily_candles(skip=["2026-01-14"]))
    assert weeks.index.tolist() == [MONDAY + pd.Timedelta(days=d) for d in (7, 14, 21, 28)]
    assert weeks.iloc[0].tolist() == [107.0, 114.0, 106.0, 113.5, 0.7, 7]
    assert weeks.iloc[1].tolist() == [114.0, 121.0, 113.0, 120.5, 0.6, 6]


def test_chart_in_weeks(client: TestClient, tmp_path: Path) -> None:
    # Un catálogo de 1d sin el miércoles 14-ene ni la semana del 19-ene entera, y un run del
    # miércoles 7-ene al miércoles 4-feb: empieza y acaba a mitad de semana.
    catalog = ParquetDataCatalog(str(tmp_path / "days"))
    catalog.write_data([INST])
    week_19 = [f"2026-01-{d}" for d in range(19, 26)]
    catalog.write_data(candles_to_bars(daily_candles(["2026-01-14", *week_19]), INST, chart.DAY))
    run = tmp_path / "runs" / RUN
    config = json.loads((run / "config.json").read_text())
    config["data"]["catalog"] = str(catalog.path)
    (run / "config.json").write_text(json.dumps(config))
    ts = pd.date_range("2026-01-07 12:00", "2026-02-04", freq="12h", tz="UTC")
    hours = ((ts - MONDAY) / pd.Timedelta("1h")).to_numpy()
    curve = pd.DataFrame({"ts": ts, "equity": hours, "liq_distance": 0.5})
    curve.to_parquet(run / "equity.parquet")
    sunday_night = pd.Timestamp("2026-01-11 23:59", tz="UTC")
    monday = pd.Timestamp("2026-01-12", tz="UTC")
    fill_times = [sunday_night, monday, monday + pd.Timedelta("500ms"), ts[-1]]
    pd.DataFrame(
        {"ts_event": fill_times, "order_side": "BUY", "price": 110.0, "quantity": 0.1}
    ).to_parquet(run / "fills.parquet")

    body = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1w"}).json()
    week = 7 * 86400
    first = int(pd.Timestamp("2026-01-05", tz="UTC").timestamp())
    # La primera semana, entera aunque el run empiece el miércoles; la del 19-ene, un hueco; la
    # del 2-feb, sin cerrar en el catálogo, no está.
    assert body["candles"]["time"] == [first, first + week, first + 3 * week]
    assert body["candles"]["open"] == [107.0, 114.0, 128.0]
    assert body["candles"]["close"] == [113.5, 120.5, 134.5]
    assert body["candles"]["volume"] == [0.7, 0.6, 0.7]
    assert body["candles"]["days"] == [7, 6, 7]  # a la del 12-ene le falta el miércoles
    assert body["gaps"] == {"time": [first + 3 * week], "missing": [1]}
    # La curva, en su último punto al cierre de cada semana (el lunes siguiente a las 00:00).
    assert body["series"]["equity"] == [14 * 24.0, 21 * 24.0, 35 * 24.0]
    # El domingo por la noche y el lunes justo a las 00:00, de la semana que acaba.
    assert body["fills"]["time"] == [first, first, first + week]
    assert body["warnings"] == [
        "the catalog lacks 2 of the 5 1w candles (it has 2026-01-05 00:00 to 2026-01-26 00:00 UTC)",
        "fills outside those candles, not shown: 1",
    ]
    # La semana de antes, cortada por el principio de los días, no calienta.
    assert body["warmup"] == {"time": [], "close": [], "volume": []}
    # Con el run desde el miércoles 28-ene (semana del 26), calientan las del 5 y el 12 (a la que
    # le falta el miércoles, con los días que tiene); la del 19, un hueco, se salta.
    curve[curve.ts >= pd.Timestamp("2026-01-28", tz="UTC")].to_parquet(run / "equity.parquet")
    later = client.get(f"/api/runs/{RUN}/chart", params={"tf": "1w"}).json()
    # El volumen, el de cada semana: el de la que le falta un día, con los que tiene.
    assert later["warmup"] == {
        "time": [first, first + week],
        "close": [113.5, 120.5],
        "volume": [0.7, 0.6],
    }


def test_a_week_missing_its_monday_is_not_taken_for_cut(tmp_path: Path) -> None:
    # El catálogo tiene el domingo de antes: al lunes que falta le falta por un hueco, y la semana
    # se hace con el resto, como en la ingesta (abre el martes).
    catalog = ParquetDataCatalog(str(tmp_path))
    catalog.write_data([INST])
    catalog.write_data(candles_to_bars(daily_candles(["2026-01-05"]), INST, chart.DAY))
    opens = pd.DatetimeIndex([pd.Timestamp("2026-01-05", tz="UTC")])
    got = chart.candles(catalog, str(INST.id), WEEK, opens)
    assert got.index.tolist() == opens.tolist()
    assert got.open.tolist() == [108.0]


def test_a_week_missing_days_at_its_edges_is_not_taken_for_cut(tmp_path: Path) -> None:
    # Sin el domingo 4-ene ni el lunes 5-ene, ni el domingo 18-ene ni el lunes 19-ene: dos días
    # de hueco a cada borde de lo que se pide, con el catálogo de antes y de después.
    catalog = ParquetDataCatalog(str(tmp_path))
    catalog.write_data([INST])
    holes = ["2026-01-04", "2026-01-05", "2026-01-18", "2026-01-19"]
    catalog.write_data(candles_to_bars(daily_candles(holes), INST, chart.DAY))
    opens = pd.DatetimeIndex(pd.to_datetime(["2026-01-05", "2026-01-12"], utc=True))
    got = chart.candles(catalog, str(INST.id), WEEK, opens)
    assert got.index.tolist() == opens.tolist()
    assert got.open.tolist() == [108.0, 114.0]  # la primera abre el martes
    assert got.close.tolist() == [113.5, 119.5]  # la segunda cierra el sábado


def test_the_exact_sum_takes_numpy_floats_too() -> None:
    assert chart.exact_sum([0.1] * 7) == 0.7
    assert chart.exact_sum([np.float64(0.1)] * 7) == 0.7  # su repr es "np.float64(0.1)"
    assert chart.exact_sum(pd.Series([12309.319, 0.1])) == 12309.419
