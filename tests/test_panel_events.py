"""Las marcas de `/chart` (panel/events.py) y la regla de `avg_px`, con runs del motor de verdad.

Un fixture por módulo lanza seis runs de GridNeutral (de 9 000 a 10 000 en 3 niveles) sobre
velas de 1 hora inventadas, con el registro de pruebas desviado, los guarda en una carpeta
temporal y los sirve con `create_app`, como los vería el navegador: una liquidación isolated
dentro de la barra de su fill, una backstop tras un hueco, un grid que se para y uno que llega
abierto al final de los datos; los dos últimos, también con velas de poco volumen, donde
Nautilus parte su cierre a mercado en dos fills. Las parquet escritas a mano de test_panel.py no
imitan lo que de verdad guarda el simulador (avg_px 0 en la fila de la liquidación, la orden de
la estrategia sin fills tras ella).
"""

import dataclasses
from collections.abc import Iterator
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from cayiforge.backtest import config, grid_pnl, metrics, runner, store
from cayiforge.data.bars import INTERVALS
from cayiforge.panel.api import create_app
from cayiforge.panel.chart import bar_open
from cayiforge.panel.events import exit_orders, liquidation_mark, stop_marks
from conftest import guard
from test_backtest import ohlc_catalog, run_config

type Candle = tuple[float, float, float, float]


def flat(price: float) -> Candle:
    """Una vela que no se mueve de `price`."""
    return (price, price, price, price)


# La 2.ª vela baja a 8 990 y llena la compra de 9 000.
BUY: Candle = (9_600.0, 9_600.0, 8_990.0, 9_100.0)
STOP_ROWS = [flat(9_600.0), BUY, (9_100.0, 9_100.0, 8_300.0, 8_400.0), flat(8_400.0)]
END_ROWS = [flat(9_600.0), BUY, flat(9_100.0)]
# Con este volumen por vela, el libro de la barra no da para el cierre a mercado, y el resto se
# llena un tick peor (como en b0a3, con velas de verdad).
THIN = 2.0
RUNS: dict[str, tuple[list[Candle], float, float]] = {
    # (velas, apalancamiento, volumen de cada vela). El precio sigue bajando en la vela del fill
    # hasta liquidar a mercado (`test_a_grid_liquidated_in_the_bar_it_fills_adds_up`, de
    # test_grid_pnl).
    "in-bar": ([flat(9_600.0), (9_600.0, 9_600.0, 8_185.0, 9_100.0), flat(9_100.0)], 10, 1000),
    # La 3.ª abre con hueco por debajo de la quiebra del margen: backstop, con forfeit negativo
    # (`test_a_backstop_after_a_gap_past_bankruptcy_gives_a_negative_forfeit`).
    "gap": ([flat(9_600.0), BUY, (8_000.0, 8_000.0, 7_900.0, 7_950.0), flat(7_950.0)], 10, 1000),
    # A 3x no liquida: cierra a 8 400, más de un paso (500) bajo el rango, y el grid se para.
    "stop": (STOP_ROWS, 3, 1000),
    # Sin stop ni liquidación: la compra sigue abierta y la cierra el fin de los datos.
    "end": (END_ROWS, 3, 1000),
    "stop-split": (STOP_ROWS, 3, THIN),
    "end-split": (END_ROWS, 3, THIN),
}
HOUR = INTERVALS["1h"]
# El valor de la columna Exit kind de los lotes (grid_pnl) que corresponde a cada marca.
EXIT_OF = {"liquidation": grid_pnl.LIQUIDATION, "stop": grid_pnl.STOP, "end": grid_pnl.END_OF_DATA}


@pytest.fixture(scope="module")
def served(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[TestClient, dict[str, str]]]:
    """Lanza los runs de `RUNS` una vez para todo el módulo y los sirve: el panel y sus ids.

    Las guardas de los tests (conftest.guard) se ponen aquí también: el fixture de cada test no
    llega a uno de módulo.
    """
    root = tmp_path_factory.mktemp("panel-events")
    with pytest.MonkeyPatch.context() as m:
        guard(m, tmp_path_factory.mktemp("trials"))
        ids = {name: launch(root, name, *spec) for name, spec in RUNS.items()}
        yield TestClient(create_app(root), base_url="http://127.0.0.1:5173"), ids


def launch(root: Path, name: str, rows: list[Candle], leverage: float, volume: float) -> str:
    """Lanza en isolated un GridNeutral sobre `rows`, lo guarda en `root`/runs y da su id.

    Con el stop por defecto (`stop_k` 1): se para al cerrar a más de un paso fuera del rango.
    """
    catalog = ohlc_catalog(root / f"catalog-{name}", rows, volume)
    cfg = run_config(catalog, leverage, 1, slippage_bps=1.5)
    params = {"lower": 9_000.0, "upper": 10_000.0, "levels": 3, "budget": 10_000.0,
              "leverage": leverage}  # fmt: skip
    cfg = dataclasses.replace(
        cfg,
        name=f"events-{name}",
        account=dataclasses.replace(cfg.account, margin_mode="isolated"),
        strategy=config.Strategy("cayiforge.strategies.grid_neutral:GridNeutral", params),
    )
    r = runner.run(cfg)
    computed = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, leverage, r.liquidation)
    return store.save(root / "runs", r, computed | r.extra_metrics).name


def chart(client: TestClient, run: str) -> dict:
    """El `/chart` en 1h del run."""
    response = client.get(f"/api/runs/{run}/chart", params={"tf": "1h"})
    assert response.status_code == 200, response.text
    return response.json()


def lot_exits(client: TestClient, run: str) -> dict[str, set[int]]:
    """Qué fills cierran lotes en la tabla (`/grid`), por su Exit kind; sin los abiertos."""
    body = client.get(f"/api/runs/{run}/grid").json()
    assert body["summary"]["status"] == "ok"
    lots = body["lots"]
    out: dict[str, set[int]] = {}
    for kind, fill in zip(lots["exit"], lots["exit_fill"], strict=True):
        if kind != grid_pnl.OPEN:
            out.setdefault(kind, set()).add(fill)
    return out


def mark_exits(events: list[dict]) -> dict[str, set[int]]:
    """Qué fills señalan las marcas, por el Exit kind de la tabla que les corresponde."""
    out: dict[str, set[int]] = {}
    for event in events:
        if event["fills"]:
            out.setdefault(EXIT_OF[event["kind"]], set()).update(event["fills"])
    return out


@pytest.mark.parametrize("name", list(RUNS))
def test_the_marks_say_what_the_trades_table_says(
    served: tuple[TestClient, dict[str, str]], name: str
) -> None:
    client, ids = served
    body = chart(client, ids[name])
    events, fills = body["events"], body["fills"]
    assert mark_exits(events) == lot_exits(client, ids[name])
    # Cada marca, en la vela de sus fills, que /chart saca de su instante en ns; sin fills, en la
    # que contiene el suyo (aquí, siempre en ms exactos).
    for event in events:
        if event["fills"]:
            assert {fills["time"][fills["fill"].index(f)] for f in event["fills"]} == {
                event["time"]
            }
        else:
            when = pd.Timestamp(event["ts"], unit="ms", tz="UTC")
            assert event["time"] == bar_open(when, HOUR).value // 10**9


@pytest.mark.parametrize("name", list(RUNS))
def test_the_entry_price_is_null_only_without_a_position(
    served: tuple[TestClient, dict[str, str]], name: str
) -> None:
    client, ids = served
    series = chart(client, ids[name])["series"]
    for position, avg_px in zip(series["position"], series["avg_px"], strict=True):
        assert (avg_px is None) == (position == 0)
    # Todos acaban sin posición: liquidados, parados o cerrados al final de los datos.
    assert series["position"][-1] == 0 and series["avg_px"][-1] is None


def test_an_isolated_liquidation_after_a_fill(served: tuple[TestClient, dict[str, str]]) -> None:
    client, ids = served
    run = ids["in-bar"]
    body = chart(client, run)
    # orders.parquet guarda una orden a mercado de la estrategia al pararse, sin fills: no ocurrió
    # y no da ninguna marca de stop ni de fin de datos.
    orders = client.get(f"/api/runs/{run}/tables/orders").json()
    assert [t for t, a in zip(orders["type"], orders["after_liquidation"], strict=True) if a] == [
        "MARKET"
    ]
    (liq,) = body["events"]
    summary = client.get(f"/api/runs/{run}/grid").json()["summary"]
    stored = client.get(f"/api/runs/{run}").json()["run"]["liquidation"]
    assert liq["kind"] == "liquidation"
    assert (liq["backstop"], liq["after_fills"]) == (False, True)
    assert liq["price"] == stored["price"]
    assert body["fills"]["order_type"][body["fills"]["fill"].index(liq["fill"])] == "LIQUIDATION"
    assert liq["liquidation_loss"] == pytest.approx(summary["liquidation_loss"])
    assert liq["forfeit"] == summary["forfeit"] == 0.0
    assert liq["forfeit_reason"] is None
    # En la fila de la liquidación el simulador guarda avg_px 0; /chart lo da null.
    assert body["series"]["avg_px"][-1] is None
    assert body["series"]["liq_price"][-1] is None


def test_a_backstop_after_a_gap(served: tuple[TestClient, dict[str, str]]) -> None:
    client, ids = served
    run = ids["gap"]
    (liq,) = chart(client, run)["events"]
    summary = client.get(f"/api/runs/{run}/grid").json()["summary"]
    assert (liq["kind"], liq["backstop"], liq["after_fills"]) == ("liquidation", True, False)
    # Su signo dice qué pasó: la pérdida pasaba del margen aunque fuera backstop.
    assert liq["forfeit"] == pytest.approx(summary["forfeit"]) and liq["forfeit"] < 0
    assert liq["liquidation_loss"] == pytest.approx(summary["liquidation_loss"])
    assert liq["forfeit_reason"] is None


@pytest.mark.parametrize(
    ("loss", "forfeit", "status", "reason"),
    [
        ("not available", None, "unchecked", "the cross liquidation took the whole account"),
        ("not available", "not available", "does not add up", "off by 3.20 USDC"),
    ],
)
def test_a_liquidation_without_a_forfeit_figure_says_why(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    loss: str,
    forfeit: str | None,
    status: str,
    reason: str,
) -> None:
    # Ningún run del motor da estos dos casos (la cross que se queda la cuenta entera y un reparto
    # que no cuadra): el `summary` de /grid se pone a mano. La ficha del Run enseña el motivo.
    summary = {"liquidation_loss": loss, "forfeit": forfeit, "status": status, "reason": reason}
    monkeypatch.setattr(grid_pnl, "shown", lambda path: (None, {}))
    monkeypatch.setattr(grid_pnl, "summary", lambda split, card, liquidated: summary)
    liq = {"ts": pd.Timestamp("2026-01-01 05:00").value, "price": 99.5, "backstop": False}
    mark = liquidation_mark(tmp_path, liq, pd.DataFrame(), grid=True)
    assert (mark["liquidation_loss"], mark["forfeit"]) == (loss, forfeit)
    assert mark["forfeit_reason"] == reason


def test_a_grid_that_stops(served: tuple[TestClient, dict[str, str]]) -> None:
    client, ids = served
    run = ids["stop"]
    body = chart(client, run)
    (stop,) = body["events"]
    card = client.get(f"/api/runs/{run}").json()["metrics"]
    assert card["grid_stop_reason"] == "out of range"
    assert (stop["kind"], stop["reason"], stop["detail"]) == ("stop", "out of range", None)
    assert stop["first"] is True
    stopped = pd.Timestamp(card["grid_stop_ts"])
    assert stop["ts"] == stopped.value // 10**6
    assert stop["fill"] is not None
    fills = body["fills"]
    at = fills["fill"].index(stop["fill"])
    assert (fills["order_type"][at], stop["price"]) == ("MARKET", fills["price"][at])


def test_a_grid_closed_at_the_end_of_the_data(served: tuple[TestClient, dict[str, str]]) -> None:
    client, ids = served
    body = chart(client, ids["end"])
    (end,) = body["events"]
    fills = body["fills"]
    assert (end["kind"], end["fill"]) == ("end", fills["fill"][-1])
    assert fills["order_type"][-1] == "MARKET" and end["price"] == fills["price"][-1]
    assert end["time"] == fills["time"][-1]


@pytest.mark.parametrize("name", ["stop-split", "end-split"])
def test_a_close_split_in_two_fills_is_one_mark(
    served: tuple[TestClient, dict[str, str]], name: str
) -> None:
    client, ids = served
    body = chart(client, ids[name])
    (close,) = body["events"]
    fills = body["fills"]
    at = [fills["fill"].index(f) for f in close["fills"]]
    # Una orden, partida en dos fills de la misma vela: el resto, un tick peor.
    assert len(at) == 2 and close["fill"] == close["fills"][0]
    assert len({fills["client_order_id"][i] for i in at}) == 1
    assert len({fills["time"][i] for i in at}) == 1 and len({fills["price"][i] for i in at}) == 2
    qty = [fills["quantity"][i] for i in at]
    paid = sum(q * fills["price"][i] for q, i in zip(qty, at, strict=True))
    assert close["price"] == pytest.approx(paid / sum(qty))
    # Y la tabla cierra sus lotes con esos mismos dos fills.
    assert lot_exits(client, ids[name]) == {EXIT_OF[close["kind"]]: set(close["fills"])}


def test_a_stop_closed_by_several_orders_gives_one_mark_per_order() -> None:
    # No sale en ningún run (el grid cierra con una sola orden), pero si saliera, la tabla tendría
    # stops de más de una orden: cada una lleva su marca, la primera en el instante del stop.
    stop_ts = pd.Timestamp("2026-01-01 02:00", tz="UTC")
    later = stop_ts + pd.Timedelta("1h")
    fills = pd.DataFrame(
        {"ts_event": [stop_ts, stop_ts, later], "quantity": [1.0, 3.0, 2.0],
         "price": [100.0, 96.0, 90.0]}
    )  # fmt: skip
    first, second = stop_marks(stop_ts, "order denied: x", fills, [[0, 1], [2]])
    assert (first["ts"], first["fill"], first["fills"]) == (stop_ts, 0, [0, 1])
    assert first["price"] == pytest.approx((100.0 + 3 * 96.0) / 4)
    assert (second["ts"], second["fill"], second["fills"], second["price"]) == (later, 2, [2], 90.0)
    assert {(m["reason"], m["detail"]) for m in (first, second)} == {("order denied", "x")}
    # La parada es la primera; lo dice el servidor, que sabe cuál es aunque falte su vela.
    assert (first["first"], second["first"]) == (True, False)
    (alone,) = stop_marks(stop_ts, "out of range", fills, [])
    assert (alone["ts"], alone["fill"], alone["fills"], alone["price"]) == (stop_ts, None, [], None)
    assert alone["first"] is True


def test_the_stop_and_take_orders_of_a_grid_are_not_its_stop_nor_its_end() -> None:
    # Sus fills no llevan marca propia, y no se llevan por delante las del cierre del grid.
    stop_ts = pd.Timestamp("2026-01-01 02:00", tz="UTC")
    fills = pd.DataFrame(
        {"ts_event": [stop_ts - pd.Timedelta("1h"), stop_ts, stop_ts],
         "order_type": ["STOP_LIMIT", "LIMIT_IF_TOUCHED", "MARKET"],
         "client_order_id": ["O-1", "O-2", "O-3"]}
    )  # fmt: skip
    assert exit_orders(fills, stop_ts) == [
        (grid_pnl.STOP_LOSS, [0]), (grid_pnl.TAKE_PROFIT, [1]), (grid_pnl.STOP, [2])
    ]  # fmt: skip


def test_exit_orders_group_by_order_not_by_instant() -> None:
    # Dos órdenes de cierre en el mismo instante son dos marcas; una orden partida, una sola.
    stop_ts = pd.Timestamp("2026-01-01 02:00", tz="UTC")
    fills = pd.DataFrame(
        {"ts_event": [stop_ts - pd.Timedelta("1h"), stop_ts, stop_ts, stop_ts],
         "order_type": ["LIMIT", "MARKET", "MARKET", "MARKET"],
         "client_order_id": ["O-1", "O-2", "O-3", "O-2"]}
    )  # fmt: skip
    assert exit_orders(fills, stop_ts) == [
        (grid_pnl.STOP, [1, 3]), (grid_pnl.STOP, [2])
    ]  # fmt: skip
