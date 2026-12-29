"""Lo que da la API a un agente es lo que enseña el panel: los dos cálculos, frente a frente.

Lo que el navegador calcula (los indicadores de `studies.ts`, las velas reconstruidas de
`shown.ts` y lo que enseña Trades, de `tradesmodel.ts`) también lo da la API, calculado en Python
(`panel/studies.py`, `panel/tradesview.py`). Aquí se pasan los mismos datos por los dos, el
TypeScript con `web/test/probe.mjs` en node, y se exige lo mismo: bit a bit en los números.
"""

import json
import math
import shutil
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.backtest import store
from cayiforge.data import binance
from cayiforge.data.bars import INTERVALS, candles_to_bars, resample
from cayiforge.panel import api, chart, tradesview
from cayiforge.panel.api import create_app
from test_grid_pnl import MARKET_LIQUIDATION, MARKET_LIQUIDATION_FILLS, HandFill, save_run

PROBE = store.REPO / "web" / "test" / "probe.mjs"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="sin node (check.sh lo exige)")

INST = binance.instrument("BTCUSDT")
T0 = pd.Timestamp("2026-01-01", tz="UTC")
RUN = "20260102-000000-parity-ab12"
# Minutos de catálogo, y dónde empieza y acaba la curva del run: 1100 de calentamiento en 1m.
MINUTES, FIRST, LAST = 1700, 1200, 1680


def panel(ask: str, **data: object) -> Any:  # noqa: ANN401 (lo que responda cada pregunta)
    """Lo que calcula el panel en node (`probe.mjs`) con `data`."""
    assert NODE is not None
    done = subprocess.run(
        [NODE, str(PROBE)],
        input=json.dumps({"ask": ask, **data}),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout)


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    """Un run sobre un catálogo de 1m y 5m con un paseo aleatorio, y su panel."""
    rng = np.random.default_rng(7)
    opens = pd.date_range(T0, periods=MINUTES, freq="1min")
    close = np.round(60_000 + np.cumsum(rng.normal(0, 25, MINUTES)), 1)
    spread = np.round(rng.uniform(0, 20, MINUTES), 1)
    candles = pd.DataFrame(
        {
            "open": np.roll(close, 1),
            "high": close + spread,
            "low": close - spread,
            "close": close,
            "volume": np.round(rng.uniform(0.001, 40, MINUTES), 3),
        },
        index=opens,
    )
    candles.iloc[0, 0] = close[0]
    candles["high"] = candles[["open", "high"]].max(axis=1)
    candles["low"] = candles[["open", "low"]].min(axis=1)
    catalog = ParquetDataCatalog(str(tmp_path / "catalog"))
    catalog.write_data([INST])
    catalog.write_data(candles_to_bars(candles, INST, INTERVALS["1m"]))
    catalog.write_data(candles_to_bars(resample(candles, INTERVALS["5m"]), INST, INTERVALS["5m"]))
    run = tmp_path / "runs" / RUN
    run.mkdir(parents=True)
    run_json = {"run_id": RUN, "name": "parity", "created_at": "2026-01-02T00:00:00+00:00"}
    (run / "run.json").write_text(json.dumps(run_json))
    data = {"instrument": str(INST.id), "bar": "1m", "catalog": str(catalog.path)}
    (run / "config.json").write_text(json.dumps({"data": data, "strategy": {"path": "x:Y"}}))
    (run / "metrics.json").write_text(json.dumps({"net_pnl": 12.5, "funding": -0.25}))
    ts = [T0 + pd.Timedelta(minutes=m) for m in range(FIRST, LAST + 1, 10)]
    pd.DataFrame({"ts": ts, "equity": 1000.0}).to_parquet(run / "equity.parquet")
    pd.DataFrame({"ts_event": pd.DatetimeIndex([], tz="UTC")}).to_parquet(run / "fills.parquet")
    return TestClient(create_app(tmp_path), base_url="http://127.0.0.1:5173")


# Lo que cambia de los de fábrica del panel, y lo mismo pedido a la API. Con un %B de otros
# parámetros que las bandas, una media de 2 velas, la más corta, y una de 300, la más larga.
CUSTOM_SETTINGS = {
    "emaLengths": [2, 300],
    "bollingerLength": 9,
    "bollingerMult": 2.5,
    "percentBLength": 11,
    "percentBMult": 0.7,
    "volumeEmaLengths": [3, 4],
}
CUSTOM = "ema:2,ema:300,bb:9:2.5,volume_ema:3,volume_ema:4,percent_b:11:0.7"


@pytest.mark.parametrize("tf", ["1m", "5m"])
@pytest.mark.parametrize(
    ("studies", "settings"), [("default", {}), (CUSTOM, CUSTOM_SETTINGS)], ids=["default", "custom"]
)
def test_the_studies_of_the_api_are_bit_for_bit_those_of_the_panel(
    client: TestClient, tf: str, studies: str, settings: dict[str, object]
) -> None:
    body = client.get(f"/api/runs/{RUN}/chart?tf={tf}&studies={studies}").json()
    assert len(body["warmup"]["close"]) > 100  # calentados de verdad
    shown = panel("studies", candles=body["candles"], warmup=body["warmup"], settings=settings)
    # El mismo orden y los mismos nombres; con ==, cada número es el mismo double.
    assert list(body["studies"].items()) == list(shown.items())
    assert all(any(v is not None for v in values) for values in shown.values())


def test_without_studies_the_chart_brings_none(client: TestClient) -> None:
    assert client.get(f"/api/runs/{RUN}/chart?tf=5m").json()["studies"] == {}


@pytest.mark.parametrize(
    "studies",
    ["sma:20", "ema", "ema:20:2", "bb:20", "ema:x", "ema:1", "ema:301", "bb:20:0.4", "bb:20:nan",
     "percent_b:20:5.1", "ema:20,", ""],
)  # fmt: skip
def test_studies_that_cannot_be_drawn_are_refused(client: TestClient, studies: str) -> None:
    # "" es studies= vacío: no pide nada, y es como no ponerlo.
    answer = client.get(f"/api/runs/{RUN}/chart?tf=5m&studies={studies}")
    assert answer.status_code == (200 if studies == "" else 400), answer.text


M = 60  # un minuto, en segundos


@pytest.mark.parametrize("tf", ["1m", "5m", "1h", "1d", "1w"])
@pytest.mark.parametrize("execution_bar", ["1m", "5m", None])
def test_the_reconstructed_candles_are_those_the_panel_marks(
    tf: str, execution_bar: str | None
) -> None:
    step = int(chart.TIMEFRAMES[tf].delta.total_seconds())
    monday = int(pd.Timestamp("2025-12-29", tz="UTC").timestamp())
    times = [monday + k * step for k in range(12) if k != 5]  # con un hueco
    minutes = {
        "start": [monday - 3 * M, monday + 2 * step - M, monday + 7 * step + step // 2],
        "end": [monday, monday + 2 * step + M, monday + 9 * step + step // 2],
    }
    marked = chart.reconstructed_candles(tf, times, minutes, execution_bar)
    assert marked == panel(
        "reconstructed", tf=tf, times=times, minutes=minutes, executionBar=execution_bar
    )
    if tf == "1m" or execution_bar == "1m":
        assert marked  # el caso no es trivialmente vacío


def test_the_chart_brings_the_reconstructed_candles(client: TestClient) -> None:
    # Sin registro de reconstruidas junto al catálogo, ninguna (el caso con ellas, arriba).
    assert client.get(f"/api/runs/{RUN}/chart?tf=5m").json()["reconstructed_candles"] == []


def same_trades(api: dict[str, Any], shown: dict[str, Any]) -> None:
    """Comprueba que la vista de `/trades` diga lo mismo que la del panel (`probe.mjs`).

    Las líneas del panel llevan además la clave de su ayuda, que la API no da.
    """

    def without_help(line: dict[str, Any] | None) -> dict[str, Any] | None:
        return None if line is None else {k: v for k, v in line.items() if k != "help"}

    assert api["views"] == shown["views"]
    assert api["view"] == shown["view"]
    assert (api["rows"] or {}).get("duration") == shown["duration"]
    assert api["totals"] == [without_help(line) for line in shown["totals"]]
    assert api["notices"] == shown["notices"]
    assert api["kept"] == shown["kept"]
    assert api["filtered"] == without_help(shown["filtered"])


FILTERS = [
    {"side": "all", "exit": "all"},
    {"side": "long", "exit": "all"},
    {"side": "short", "exit": "all"},
    {"side": "all", "exit": "liquidation"},
    {"side": "long", "exit": "end of data"},
]


def trades_of(client: TestClient, run: str, view: str | None, filters: dict[str, str]) -> None:
    """Compara `/trades` con el panel en `view` (None: la de fábrica) con `filters`."""
    detail = client.get(f"/api/runs/{run}").json()
    grid = client.get(f"/api/runs/{run}/grid").json()
    if grid is not None:
        source: dict[str, object] = {"kind": "grid", "grid": grid}
    else:
        trades = client.get(f"/api/runs/{run}/tables/trades")
        source = {
            "kind": "positions",
            "table": trades.json() if trades.status_code == 200 else {},
            "openPositions": detail["open_positions"],
            "metrics": detail["metrics"],
        }
    query = f"side={filters['side']}&exit={filters['exit']}" + (f"&view={view}" if view else "")
    answer = client.get(f"/api/runs/{run}/trades?{query}")
    shown = panel("trades", source=source, view=view, filters=filters)
    # Un filtro que el panel no ofrece en esa vista (filterControls; sin la columna, solo "all"):
    # 400, con los que ofrece.
    offered = shown.pop("offered")
    wrong = [name for name in ("side", "exit") if filters[name] not in offered[name]]
    if wrong:
        assert answer.status_code == 400, answer.text
        assert answer.json()["detail"].endswith(f"valid: {', '.join(offered[wrong[0]])}")
        return
    assert answer.status_code == 200, answer.text
    same_trades(answer.json(), shown)


GRID_FILLS: list[HandFill] = [
    (1, "BUY", 1, 110.0, 0.2, 0),
    (2, "SELL", 2, 120.0, 0.3, 0),
    (3, "BUY", 0, 100.0, 0.1, 0),
    (4, "BUY", 1, 110.0, 0.1, 0),
    (5, "SELL", "MARKET", 105.0, 0.1, 0.05),
]


@pytest.mark.parametrize("view", [None, "cycles", "lots"])
@pytest.mark.parametrize("filters", FILTERS, ids=lambda f: f"{f['side']}-{f['exit']}")
@pytest.mark.parametrize(
    "case", ["ok", "unbalanced", "liquidated", "unsplit", "unsplit-liquidated"]
)
def test_trades_of_a_grid_run_are_what_the_panel_shows(
    tmp_path: Path, case: str, view: str | None, filters: dict[str, str]
) -> None:
    if case == "liquidated":
        equity = pd.DataFrame({"ts": [T0], "price": [80.0], "isolated_margin": [40.0]})
        run = save_run(
            tmp_path, MARKET_LIQUIDATION_FILLS, {"net_pnl": -40.3}, MARKET_LIQUIDATION, equity,
            sizes={2: 2.0},
        )  # fmt: skip
    elif case.startswith("unsplit"):
        # Una levels.parquet que no se entiende: no se deja repartir (test_grid_pnl).
        liquidation = MARKET_LIQUIDATION if case.endswith("liquidated") else None
        run = save_run(tmp_path, GRID_FILLS, {"net_pnl": -0.48}, liquidation)
        pd.DataFrame({"x": [1]}).to_parquet(tmp_path / "runs" / run / "levels.parquet")
    else:
        # Con 1 USDC de más en el Net PnL, el reparto no cuadra.
        net = -0.48 + (1.0 if case == "unbalanced" else 0.0)
        run = save_run(tmp_path, GRID_FILLS, {"net_pnl": net, "grid_stop_ts": None})
    client = TestClient(create_app(tmp_path), base_url="http://127.0.0.1:5173")
    trades_of(client, run, view, filters)


@pytest.mark.parametrize("filters", FILTERS[:3], ids=lambda f: f["side"])
@pytest.mark.parametrize("closed", [None, [True, True, True], [True, False, False]])
def test_trades_of_a_run_with_positions_are_what_the_panel_shows(
    client: TestClient, tmp_path: Path, closed: list[bool] | None, filters: dict[str, str]
) -> None:
    ms = [(T0 + pd.Timedelta(minutes=m)).value // 10**6 for m in range(6)]
    trades = pd.DataFrame(
        {
            "side": ["long", "short", "long"],
            "opened": pd.to_datetime(ms[:3], unit="ms", utc=True),
            "closed_at": pd.to_datetime([ms[3], ms[4], math.nan], unit="ms", utc=True),
            "net_pnl": [1.1, -0.35, 0.2],
        }
    )
    if closed is not None:
        trades["closed"] = closed
    trades.to_parquet(tmp_path / "runs" / RUN / "trades.parquet")
    trades_of(client, RUN, None, filters)


def test_trades_of_a_run_without_its_table(client: TestClient) -> None:
    trades_of(client, RUN, None, FILTERS[0])
    body = client.get(f"/api/runs/{RUN}/trades").json()
    assert body["rows"] == {}  # Position history no lleva duración
    assert body["totals"][0] == {"label": "Net PnL", "metric": "net_pnl", "value": 12.5}


@pytest.mark.parametrize(
    "query", ["view=lots", "view=x", "side=up", "side=", "exit=", "side=long", "exit=stop"]
)
def test_trades_refuses_what_the_panel_cannot_show(client: TestClient, query: str) -> None:
    # Sin su tabla, Position history no tiene filas: ni lado ni salida por las que filtrar.
    assert client.get(f"/api/runs/{RUN}/trades?{query}").status_code == 400


def test_an_exit_that_is_not_in_the_view_is_a_400_with_the_ones_there(tmp_path: Path) -> None:
    # Una errata ("stops") daba 0 filas y una suma de 0 que parecía cierta (revisor-27, I2).
    run = save_run(tmp_path, GRID_FILLS, {"net_pnl": -0.48, "grid_stop_ts": None})
    client = TestClient(create_app(tmp_path), base_url="http://127.0.0.1:5173")
    lots = client.get(f"/api/runs/{run}/trades?view=lots").json()["rows"]
    there = [k for k in tradesview.LOT_EXITS if k in lots["exit"]]
    answer = client.get(f"/api/runs/{run}/trades?view=lots&exit=stops")
    assert answer.status_code == 400
    assert answer.json()["detail"] == (
        f"exit='stops' is not in the view lots; valid: {', '.join(['all', *there])}"
    )
    assert client.get(f"/api/runs/{run}/trades?view=lots&exit={there[0]}").status_code == 200


# Los resúmenes de /grid que un run inventado no da fácil, tal cual los escribe grid_pnl.summary:
# sin comprobar pero con filas, y el forfeit de una liquidación sin cifra, a 0 o que no cuadra.
CYCLES = {"side": ["long", "short"], "opened": [60_000, 120_000], "closed_at": [180_000, None],
          "net_pnl": [0.1 + 0.2, 0.3], "exit": ["stop", "open"]}  # fmt: skip
SUMMARIES = {
    "unchecked": {"grid_profit": "not available", "inventory_pnl": "not available",
                  "status": "unchecked", "reason": "the cross liquidation took the whole account",
                  "liquidation_loss": -5.0, "forfeit": None},
    "forfeit-null-no-reason": {"grid_profit": 1.5, "inventory_pnl": -0.5, "status": "ok",
                               "reason": None, "liquidation_loss": -5.0, "forfeit": None},
    "forfeit-zero": {"grid_profit": 1.5, "inventory_pnl": -0.5, "status": "ok", "reason": None,
                     "liquidation_loss": -5.0, "forfeit": 0},
    "forfeit-unbalanced": {"grid_profit": "not available", "inventory_pnl": "not available",
                           "status": "does not add up", "reason": "the lines are 1.00 USDC off",
                           "liquidation_loss": "not available", "forfeit": "not available"},
}  # fmt: skip


@pytest.mark.parametrize("view", [None, "cycles", "lots"])
@pytest.mark.parametrize("filters", FILTERS, ids=lambda f: f"{f['side']}-{f['exit']}")
@pytest.mark.parametrize("summary", SUMMARIES, ids=str)
def test_trades_of_every_grid_summary_are_what_the_panel_shows(
    summary: str, view: str | None, filters: dict[str, str]
) -> None:
    grid = {"cycles": CYCLES, "lots": CYCLES, "summary": SUMMARIES[summary]}
    source = {"kind": "grid", "grid": grid}
    shown = panel("trades", source=source, view=view, filters=filters)
    offered = shown.pop("offered")
    if any(filters[name] not in offered[name] for name in ("side", "exit")):
        # Un filtro que el panel no ofrece (aquí, una salida que no tiene ninguna fila): 400.
        with pytest.raises(ValueError, match="valid: "):
            tradesview.view(grid, {}, {}, None, view, filters["side"], filters["exit"])
        return
    api = tradesview.view(grid, {}, {}, None, view, filters["side"], filters["exit"])
    same_trades(api, shown)


@pytest.mark.parametrize(("tf", "status"), [("1m", 413), ("5m", 200)])
def test_too_many_indicator_values_are_a_413(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tf: str, status: int
) -> None:
    # Con un tope de 3000 valores, las 8 líneas de fábrica en las 481 velas de 1m del run (3848)
    # se pasan; en las 97 de 5m, no.
    monkeypatch.setattr(api, "MAX_STUDY_VALUES", 3000)
    answer = client.get(f"/api/runs/{RUN}/chart?tf={tf}&studies=default")
    assert answer.status_code == status, answer.text
    if status == 413:
        assert answer.json()["detail"] == (
            "8 indicator lines × 481 1m candles are 3848 values and the limit is 3000 per "
            "request: pick a larger timeframe or fewer indicators"
        )


def test_prices_are_in_the_quote_currency_of_the_instrument(client: TestClient) -> None:
    # La de su definición en el catálogo (BTCUSDT de Binance: USDT), nunca "$".
    assert client.get(f"/api/runs/{RUN}").json()["quote_currency"] == "USDT"
    assert client.get(f"/api/runs/{RUN}/chart?tf=5m").json()["quote_currency"] == "USDT"
    assert client.get(f"/api/runs/{RUN}/tpo").json()["quote_currency"] == "USDT"
    assert client.get(f"/api/runs/{RUN}/volume-profile").json()["quote_currency"] == "USDT"
    answer = client.get(f"/api/runs/{RUN}/tpo?row=0.5")
    assert answer.status_code == 400
    assert answer.json()["detail"] == "row must be from 1 to 10000 USDT"


def test_an_instrument_without_its_definition_says_quote(
    client: TestClient, tmp_path: Path
) -> None:
    config = tmp_path / "runs" / RUN / "config.json"
    data = json.loads(config.read_text())
    data["data"]["instrument"] = "ETHUSDT-PERP.BINANCE"
    config.write_text(json.dumps(data))
    assert client.get(f"/api/runs/{RUN}").json()["quote_currency"] == chart.NO_QUOTE == "quote"
