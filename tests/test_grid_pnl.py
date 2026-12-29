"""Grid profit e Inventory PnL (backtest/grid_pnl.py) en casos contados a mano.

Cada caso es un run de rejilla inventado con sus tablas (fills, órdenes, niveles, equity,
funding): niveles de 10 en 10 desde 100, una unidad por orden salvo que se diga otra, y el Net
PnL que daría la cuenta, contado aparte. Los últimos, grids liquidados de verdad: un backtest
sobre barras inventadas, con el registro de pruebas desviado (conftest.py).
"""

import dataclasses
import json
import math
from collections.abc import Sequence
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from cayiforge.backtest import config, grid_pnl, metrics, runner, store, venue
from cayiforge.backtest.grid_pnl import Breakdown
from cayiforge.panel.api import create_app
from test_backtest import make_catalog, ohlc_catalog, run_config
from test_margin import DOWN, GRID_PATHS

# Los caminos del grid por defecto con un parcial, y uno más: se queda bajo 9 000, sin llegar a su
# stop, hasta que acaban los datos.
PARTIAL_PATHS = GRID_PATHS | {"stays": [*DOWN, 8_947.4, 8_947.4, 8_947.4, 8_947.4]}

T0 = pd.Timestamp("2026-01-01", tz="UTC")
LEVELS = [100.0, 110.0, 120.0, 130.0, 140.0]
# Un fill: (minuto, lado, nivel o el tipo de la orden que no es de la rejilla, precio, comisión,
# deslizamiento). Comisión y deslizamiento, los del fill entero, como en fills.parquet.
type HandFill = tuple[int, str, int | str, float, float, float]


def run_tables(
    fills: list[HandFill],
    last_price: float,
    funding: Sequence[float] = (),
    isolated_margin: float = 0.0,
    sizes: dict[int, float] | None = None,
) -> dict[str, pd.DataFrame]:
    """Construye las tablas que guardaría el runner para un run de rejilla con estos fills.

    :param sizes: la cantidad de los fills que no son de una unidad, por su posición en `fills`.
    """
    rows, orders = [], []
    for i, (minute, side, where, price, fee, slip) in enumerate(fills):
        cid = f"O-{i}"
        grid = isinstance(where, int)
        rows.append(
            {
                "ts_event": T0 + pd.Timedelta(minutes=minute),
                "client_order_id": cid,
                "order_side": side,
                "order_type": "LIMIT" if grid else where,
                "liquidity_side": "MAKER" if grid else "TAKER",
                "quantity": (sizes or {}).get(i, 1.0),
                "price": price,
                "commission": fee,
                "slippage": slip,
            }
        )
        # La liquidación no pasa por una orden: no tiene fila en orders.parquet.
        if where != "LIQUIDATION":
            limit = LEVELS[where] if isinstance(where, int) else float("nan")
            orders.append({"client_order_id": cid, "type": "LIMIT" if grid else where,
                           "price": limit})  # fmt: skip
    return {
        "fills": pd.DataFrame(rows),
        "orders": pd.DataFrame(orders),
        "levels": pd.DataFrame({"level": range(len(LEVELS)), "price": LEVELS}),
        "equity": pd.DataFrame(
            {
                "ts": [T0 + pd.Timedelta(hours=1)],
                "price": [last_price],
                "isolated_margin": [isolated_margin],
            }
        ),
        "funding": pd.DataFrame({"payment": list(funding)}),
    }


def split(
    fills: list[HandFill],
    net_pnl: float,
    last_price: float,
    funding: Sequence[float] = (),
    stop_minute: int | None = None,
    liquidation: dict | None = None,
    isolated_margin: float = 0.0,
    isolated: bool = True,
    sizes: dict[int, float] | None = None,
) -> Breakdown:
    """Reparte un run inventado con estos fills, su Net PnL y el último precio de la curva."""
    t = run_tables(fills, last_price, funding, isolated_margin, sizes)
    stop = None if stop_minute is None else (T0 + pd.Timedelta(minutes=stop_minute)).isoformat()
    return grid_pnl.breakdown(
        fills=t["fills"],
        orders=t["orders"],
        levels=t["levels"],
        equity=t["equity"],
        funding=t["funding"],
        metrics={"net_pnl": net_pnl, "grid_stop_ts": stop},
        liquidation=liquidation,
        isolated=isolated,
    )


def test_a_clean_cycle_is_the_step_minus_its_fees() -> None:
    b = split([(1, "BUY", 1, 110.0, 0.2, 0), (2, "SELL", 2, 120.0, 0.3, 0)], 9.4, 120.0, [-0.1])
    assert len(b.cycles) == 1
    c = b.cycles.iloc[0]
    assert (c.side, c.entry_level, c.exit_level, c.gross_pnl) == ("long", 1, 2, 10.0)
    assert c.net_pnl == pytest.approx(9.5)
    assert b.grid_profit == pytest.approx(9.5)
    assert b.inventory_pnl == 0 and b.lots.empty
    assert b.check == "ok"
    assert b.metrics() == {
        "grid_profit": pytest.approx(9.5),
        "inventory_pnl": 0.0,
        "grid_breakdown_check": "ok",
    }


def test_a_short_cycle_pairs_the_sell_with_the_buy_of_the_level_below() -> None:
    b = split([(1, "SELL", 3, 130.0, 0, 0), (2, "BUY", 2, 120.0, 0, 0)], 10.0, 120.0)
    c = b.cycles.iloc[0]
    assert (c.side, c.entry_level, c.exit_level, c.net_pnl) == ("short", 3, 2, 10.0)
    assert b.check == "ok"


def test_a_price_gap_pairs_by_neighbours_and_filo_gives_what_binance_would() -> None:
    # Compra en 110; su venta en 120 se queda pendiente (el precio ya estaba encima) y se llena
    # la de 130, que no es su vecina: abre un corto, que cierra la compra de 120. El largo de 110
    # se queda sin pareja hasta el cierre del fin de datos, a 125.
    fills: list[HandFill] = [
        (1, "BUY", 1, 110.0, 0, 0),
        (2, "SELL", 3, 130.0, 0, 0),
        (3, "BUY", 2, 120.0, 0, 0),
        (9, "SELL", "MARKET", 125.0, 0.5, 0.1),
    ]
    b = split(fills, 24.4, 125.0)
    assert b.cycles[["side", "entry_level", "exit_level", "net_pnl"]].values.tolist() == [
        ["short", 3, 2, 10.0]
    ]
    (lot,) = b.lots.itertuples()
    assert (lot.side, lot.level, lot.exit, lot.exit_px) == ("long", 1, "end of data", 125.0)
    assert lot.net_pnl == pytest.approx(15 - 0.6)
    assert b.grid_profit == 10.0 and b.inventory_pnl == pytest.approx(14.4)
    assert b.check == "ok"
    # FILO: la venta de 130 cierra la compra de 110 (dos pasos) y la de 120 queda de inventario.
    assert (b.filo_profit, b.filo_cycles) == (20.0, 1)
    assert (
        b.metrics()["grid_filo"] == "Binance futures grid (FILO) would give +20.00 USDC in 1 cycle"
    )


def test_the_stop_closes_lots_into_inventory_not_into_cycles() -> None:
    fills: list[HandFill] = [
        (1, "BUY", 1, 110.0, 0.1, 0),
        (2, "BUY", 0, 100.0, 0.1, 0),
        (5, "SELL", "MARKET", 85.0, 0.2, 0.05),  # dos unidades, cerradas por el stop
    ]
    b = split(fills, -40 - 0.4 - 0.05 - 0.3, 85.0, [-0.3], stop_minute=5, sizes={2: 2.0})
    assert b.cycles.empty and b.grid_profit == 0
    assert b.lots.exit.tolist() == ["stop", "stop"]
    assert b.lots.gross_pnl.sum() == -40.0
    assert b.inventory_pnl == pytest.approx(-40.45)
    assert b.funding == -0.3
    assert b.check == "ok"


def test_a_stop_and_a_take_close_lots_with_their_own_exit() -> None:
    # No son el stop de la rejilla ni su fin de datos, aunque el grid se pare después.
    fills: list[HandFill] = [
        (1, "BUY", 1, 110.0, 0.1, 0),
        (2, "SELL", "STOP_LIMIT", 105.0, 0.2, 0.05),
        (3, "BUY", 0, 100.0, 0.1, 0),
        (4, "SELL", "LIMIT_IF_TOUCHED", 108.0, 0.2, 0.01),
        (5, "SELL", 3, 130.0, 0.1, 0),
        (6, "BUY", "MARKET", 125.0, 0.2, 0.02),
    ]
    b = split(fills, -5.35 + 7.69 + 4.68, 125.0, stop_minute=6)
    assert b.cycles.empty and b.check == "ok"
    assert b.lots.exit.tolist() == ["stop loss", "take profit", "stop"]
    assert b.lots.net_pnl.tolist() == pytest.approx([-5.35, 7.69, 4.68])


def test_the_fills_around_a_stop_in_one_instant_go_in_the_order_they_were_kept() -> None:
    # En un minuto, bajando: compra a 110, el stop de una la cierra a 105, y compra a 100, que sigue
    # abierta. Con las compras primero, como en los demás instantes, el stop cerraría la de 100.
    fills: list[HandFill] = [
        (1, "BUY", 1, 110.0, 0, 0),
        (1, "SELL", "STOP_LIMIT", 105.0, 0, 0),
        (1, "BUY", 0, 100.0, 0, 0),
    ]
    b = split(fills, -5.0 + 2.0, 102.0)
    assert b.lots[["level", "exit", "net_pnl"]].values.tolist() == [
        [1, "stop loss", -5.0], [0, "open", 2.0]
    ]  # fmt: skip
    # Y al revés: la venta de 120 que cierra el ciclo va antes que el stop, y no después.
    fills = [
        (1, "BUY", 1, 110.0, 0, 0),
        (2, "SELL", 2, 120.0, 0, 0),
        (2, "BUY", 1, 110.0, 0, 0),
        (2, "SELL", "STOP_LIMIT", 105.0, 0, 0),
    ]
    b = split(fills, 10.0 - 5.0, 105.0)
    assert (b.grid_profit, b.inventory_pnl, b.check, b.filo_text()) == (10.0, -5.0, "ok", None)


def test_lots_still_open_at_the_end_are_valued_at_the_last_price() -> None:
    b = split([(1, "BUY", 1, 110.0, 0.1, 0), (3, "SELL", 3, 130.0, 0.1, 0)], -0.2, 120.0)
    assert b.cycles.empty
    assert b.lots[["side", "exit", "exit_px", "gross_pnl"]].values.tolist() == [
        ["long", "open", 120.0, 10.0],
        ["short", "open", 120.0, 10.0],
    ]
    assert b.lots.closed_at.isna().all()
    # El largo de 110 y el corto de 130 se compensan: juntos valen 20 a cualquier precio.
    assert b.inventory_pnl == pytest.approx(19.8)
    assert b.check.startswith("does not add up")  # el Net PnL de -0.2 era a propósito falso


# Dos largos (110 y 100) en isolated, liquidados a mercado a 80 con comisión y deslizamiento:
# la venta de la liquidación es de las dos unidades (sizes={2: 2.0}).
MARKET_LIQUIDATION = {"position": 2.0, "avg_px": 105.0, "price": 80.0, "fee": 0.4,
                      "slippage": 0.1, "backstop": False, "equity": 960.0}  # fmt: skip
MARKET_LIQUIDATION_FILLS: list[HandFill] = [
    (1, "BUY", 1, 110.0, 0.1, 0),
    (2, "BUY", 0, 100.0, 0.1, 0),
    (4, "SELL", "LIQUIDATION", 80.0, 0.4, 0.1),
]
# Un largo en cross que la backstop liquida dejando la cuenta a cero.
CROSS_EMPTIED = {"position": 1.0, "avg_px": 110.0, "price": 80.0, "fee": 0.0, "slippage": 0.0,
                 "backstop": True, "equity": 0.0}  # fmt: skip
CROSS_EMPTIED_FILLS: list[HandFill] = [
    (1, "BUY", 1, 110.0, 0, 0), (4, "SELL", "LIQUIDATION", 80.0, 0, 0)
]  # fmt: skip


def test_a_market_liquidation_goes_to_its_own_line() -> None:
    # Lo que respaldaba la posición (60) cubre la pérdida: no se queda nada más.
    b = split(
        MARKET_LIQUIDATION_FILLS,
        -50 - 0.2 - 0.4 - 0.1,
        80.0,
        liquidation=MARKET_LIQUIDATION,
        isolated_margin=60.0,
        sizes={2: 2.0},
    )
    assert b.lots.exit.tolist() == ["liquidation", "liquidation"]
    assert b.inventory_pnl == 0
    assert b.liquidation_loss == pytest.approx(-50.7)
    assert b.forfeit == 0
    assert b.check == "ok"
    assert b.metrics()["liquidation_loss"] == pytest.approx(-50.7)


def test_a_backstop_liquidation_also_loses_what_was_left_of_the_margin() -> None:
    # El mismo largo de 2 a 105 con 70 de margen aislado; a 80 la backstop se queda con todo
    # el margen: 70 + 2 · (80 − 105) = 20 más que la pérdida al precio.
    liq = {"position": 2.0, "avg_px": 105.0, "price": 80.0, "fee": 0.0, "slippage": 0.0,
           "backstop": True, "equity": 930.0}  # fmt: skip
    fills: list[HandFill] = [
        (1, "BUY", 1, 110.0, 0.1, 0),
        (2, "BUY", 0, 100.0, 0.1, 0),
        (4, "SELL", "LIQUIDATION", 80.0, 0, 0),
    ]
    b = split(fills, -70.2, 80.0, liquidation=liq, isolated_margin=70.0, sizes={2: 2.0})
    assert b.forfeit == pytest.approx(20.0)
    assert b.liquidation_loss == pytest.approx(-70.2)
    assert b.check == "ok"


def test_a_market_liquidation_with_a_loss_above_the_margin_gives_back_the_excess() -> None:
    # El mismo largo de 2 a 105, ahora con 40 de margen aislado. A 80 pierde 50 al precio, más
    # 0,4 de comisión y 0,1 de deslizamiento: 10,5 más que el margen, que no se pierden. El
    # forfeit es negativo (devuelve) y la pérdida se queda en el margen más las comisiones de
    # entrada.
    b = split(
        MARKET_LIQUIDATION_FILLS,
        -40.2,
        80.0,
        liquidation=MARKET_LIQUIDATION,
        isolated_margin=40.0,
        sizes={2: 2.0},
    )
    assert b.forfeit == pytest.approx(-10.5)
    assert b.lots.net_pnl.sum() == pytest.approx(-50.7)
    assert b.liquidation_loss == pytest.approx(-40.2)
    assert b.check == "ok"


def test_a_cross_liquidation_that_empties_the_account_cannot_be_checked() -> None:
    b = split(CROSS_EMPTIED_FILLS, -1000.0, 80.0, liquidation=CROSS_EMPTIED, isolated=False)
    assert b.check.startswith("unchecked: the cross liquidation took the whole account")
    # Ni un forfeit de 0 ni una pérdida sin él: los dos parecerían comprobados.
    assert b.forfeit is None
    assert b.liquidation_loss is not None and math.isnan(b.liquidation_loss)
    assert not b.reconciled
    m = b.metrics()
    assert m["grid_profit"] == m["inventory_pnl"] == m["liquidation_loss"] == "not available"


def test_lines_that_do_not_add_up_are_not_available() -> None:
    b = split([(1, "BUY", 1, 110.0, 0, 0), (2, "SELL", 2, 120.0, 0, 0)], 11.0, 120.0)
    assert b.check == "does not add up: the lines are -1.00 USDC off the net PnL"
    m = b.metrics()
    assert m["grid_profit"] == m["inventory_pnl"] == "not available"
    assert "liquidation_loss" not in m  # sin liquidación no hay línea


def test_a_run_that_is_not_a_grid_gives_nothing(tmp_path: Path) -> None:
    (tmp_path / "run.json").write_text(json.dumps({"liquidation": None}))
    for name in ("fills", "orders", "equity", "funding"):
        pd.DataFrame({"x": [1]}).to_parquet(tmp_path / f"{name}.parquet")
    assert grid_pnl.read(tmp_path) is None


def test_a_grid_that_never_traded_shows_zero_and_adds_up(tmp_path: Path) -> None:
    run = save_run(tmp_path, [], {"net_pnl": 0.0})
    pd.DataFrame().to_parquet(tmp_path / "runs" / run / "fills.parquet")  # como lo guarda el runner
    pd.DataFrame({"payment": []}).to_parquet(tmp_path / "runs" / run / "funding.parquet")
    # Sus órdenes se quedaron esperando en los niveles, sin llenarse.
    resting = {"client_order_id": ["O-0"], "type": ["LIMIT"], "price": [LEVELS[1]]}
    pd.DataFrame(resting).to_parquet(tmp_path / "runs" / run / "orders.parquet")
    split = grid_pnl.read(tmp_path / "runs" / run)
    assert split is not None and split.cycles.empty and split.lots.empty
    assert split.metrics() == {
        "grid_profit": 0.0,
        "inventory_pnl": 0.0,
        "grid_breakdown_check": "ok",
    }


def test_a_figure_that_is_not_a_number_never_adds_up() -> None:
    fills: list[HandFill] = [(1, "BUY", 1, 110.0, 0, 0), (2, "SELL", 2, 120.0, 0, 0)]
    b = split(fills, math.nan, 120.0)
    assert b.check == "unchecked: some figure of the run is not a number"
    assert b.metrics()["grid_profit"] == "not available"
    nan_fee: list[HandFill] = [(1, "BUY", 1, 110.0, math.nan, 0), (2, "SELL", 2, 120.0, 0, 0)]
    assert split(nan_fee, 10.0, 120.0).check.startswith("unchecked")
    assert split(fills, 10.0, 120.0, [math.nan]).check.startswith("unchecked")  # el funding


def test_grid_limits_off_the_levels_make_the_breakdown_unreadable() -> None:
    # Con los niveles movidos, ninguna límite casa con su nivel: sin él, todo iría a inventario y
    # el cuadre diría "ok" igual (cuadra con cualquier reparto).
    fills: list[HandFill] = [(1, "BUY", 1, 110.0, 0, 0), (2, "SELL", 2, 120.0, 0, 0)]
    t = run_tables(fills, 120.0)
    moved = t["levels"].assign(price=t["levels"].price + 0.5)
    with pytest.raises(grid_pnl.Unreadable, match="^2 grid limit fills are not on a level$"):
        grid_pnl.breakdown(
            fills=t["fills"], orders=t["orders"], levels=moved, equity=t["equity"],
            funding=t["funding"], metrics={"net_pnl": 10.0}, liquidation=None, isolated=True,
        )  # fmt: skip


def test_a_fill_that_is_neither_from_the_grid_nor_a_close_is_unreadable() -> None:
    with pytest.raises(grid_pnl.Unreadable, match="STOP_MARKET"):
        split([(1, "BUY", 1, 110.0, 0, 0), (2, "SELL", "STOP_MARKET", 105.0, 0, 0)], -5.0, 105.0)
    with pytest.raises(grid_pnl.Unreadable):
        grid_pnl.non_grid_exit("STOP_MARKET", T0, None)


def test_buys_in_the_same_bar_are_filled_from_the_highest_for_filo() -> None:
    # Una vela baja por 130, 120 y 110, y fills.parquet las da al revés (por client_order_id).
    # La venta de 120 cierra el largo de 110: el último que abrió el precio al bajar, para FILO
    # y para los niveles vecinos.
    fills: list[HandFill] = [
        (1, "BUY", 1, 110.0, 0, 0),
        (1, "BUY", 2, 120.0, 0, 0),
        (1, "BUY", 3, 130.0, 0, 0),
        (2, "SELL", 2, 120.0, 0, 0),
    ]
    b = split(fills, 10.0 - 10.0, 120.0)
    assert b.cycles[["entry_level", "exit_level", "net_pnl"]].values.tolist() == [[1, 2, 10.0]]
    assert b.check == "ok"
    assert b.filo_text() is None and "grid_filo" not in b.metrics()


def save_run(
    root: Path,
    fills: list[HandFill],
    metrics: dict,
    liquidation: dict | None = None,
    equity: pd.DataFrame | None = None,
    sizes: dict[int, float] | None = None,
) -> str:
    """Guarda en `root`/runs un run de rejilla inventado, como lo deja store.save; da su id."""
    run = root / "runs" / "20260101-000000-grid-ab12"
    run.mkdir(parents=True)
    tables = run_tables(fills, 120.0, [-0.1], sizes=sizes)
    if equity is not None:
        tables["equity"] = equity
    for name, table in tables.items():
        table.to_parquet(run / f"{name}.parquet")
    (run / "run.json").write_text(json.dumps({"run_id": run.name, "liquidation": liquidation}))
    (run / "config.json").write_text(json.dumps({"account": {"margin_mode": "isolated"}}))
    (run / "metrics.json").write_text(json.dumps(metrics))
    return run.name


def panel(root: Path) -> TestClient:
    """El panel sobre `root`, como lo ve el navegador."""
    return TestClient(create_app(root), base_url="http://127.0.0.1:5173")


def test_the_panel_shows_the_breakdown_of_a_saved_grid_run(tmp_path: Path) -> None:
    fills: list[HandFill] = [(1, "BUY", 1, 110.0, 0.2, 0), (2, "SELL", 2, 120.0, 0.3, 0)]
    run = save_run(tmp_path, fills, {"net_pnl": 9.4, "grid_stop_ts": None})
    client = panel(tmp_path)

    metrics = client.get(f"/api/runs/{run}").json()["metrics"]
    assert metrics["grid_profit"] == pytest.approx(9.5)
    assert metrics["grid_breakdown_check"] == "ok"
    body = client.get(f"/api/runs/{run}/grid").json()
    assert body["cycles"]["opened"] == [(T0 + pd.Timedelta(minutes=1)).value // 10**6]
    assert body["cycles"]["net_pnl"] == [pytest.approx(9.5)]
    assert body["lots"]["net_pnl"] == []
    card = {k: v for k, v in metrics.items() if k in grid_pnl.METRICS}
    assert body["summary"] == card | {"status": "ok", "reason": None}


def test_the_grid_tables_send_fill_positions_as_integers_or_null(tmp_path: Path) -> None:
    # Un ciclo, un lote que cierra el fin de datos y otro que sigue abierto, sin exit_fill: la
    # columna exit_fill de los lotes mezcla un entero y un nulo (Int64).
    fills: list[HandFill] = [
        (1, "BUY", 1, 110.0, 0, 0), (2, "SELL", 2, 120.0, 0, 0), (3, "BUY", 0, 100.0, 0, 0),
        (4, "BUY", 1, 110.0, 0, 0), (5, "SELL", "MARKET", 105.0, 0, 0),
    ]  # fmt: skip
    run = save_run(tmp_path, fills, {"net_pnl": 0.0, "grid_stop_ts": None})
    body = panel(tmp_path).get(f"/api/runs/{run}/grid").json()
    assert (body["cycles"]["entry_fill"], body["cycles"]["exit_fill"]) == ([0], [1])
    assert (body["lots"]["entry_fill"], body["lots"]["exit_fill"]) == ([3, 2], [4, None])
    # Con Python, [4.0] == [4]: el tipo, aparte. Sin la rama de enteros de api.columns, la columna
    # con nulo saldría como 4.0.
    assert [type(v) for v in body["lots"]["exit_fill"]] == [int, type(None)]


def test_the_summary_of_a_liquidated_run_brings_its_forfeit(tmp_path: Path) -> None:
    # La liquidación a mercado de test_a_market_liquidation_with_a_loss_above_the_margin…
    equity = pd.DataFrame({"ts": [T0], "price": [80.0], "isolated_margin": [40.0]})
    # El funding de save_run (−0,1) va en el Net PnL.
    run = save_run(
        tmp_path,
        MARKET_LIQUIDATION_FILLS,
        {"net_pnl": -40.3},
        MARKET_LIQUIDATION,
        equity,
        sizes={2: 2.0},
    )
    summary = panel(tmp_path).get(f"/api/runs/{run}/grid").json()["summary"]
    assert summary["status"] == "ok" and summary["reason"] is None
    assert summary["liquidation_loss"] == pytest.approx(-40.2)
    assert summary["forfeit"] == pytest.approx(-10.5)


def test_the_summary_says_why_the_breakdown_does_not_add_up() -> None:
    b = split([(1, "BUY", 1, 110.0, 0, 0), (2, "SELL", 2, 120.0, 0, 0)], 11.0, 120.0)
    s = grid_pnl.summary(b, b.metrics(), liquidated=False)
    assert s["status"] == "does not add up"
    assert s["reason"] == "the lines are -1.00 USDC off the net PnL"
    assert s["grid_profit"] == "not available" and "forfeit" not in s
    # Con liquidación, el forfeit que sí se calculó tampoco vale si el reparto no cuadra.
    b = split(
        MARKET_LIQUIDATION_FILLS,
        -45.0,
        80.0,
        liquidation=MARKET_LIQUIDATION,
        isolated_margin=40.0,
        sizes={2: 2.0},
    )
    s = grid_pnl.summary(b, b.metrics(), liquidated=True)
    assert s["status"] == "does not add up" and s["forfeit"] == "not available"


def test_the_summary_of_an_unchecked_cross_liquidation_has_a_null_forfeit() -> None:
    b = split(CROSS_EMPTIED_FILLS, -1000.0, 80.0, liquidation=CROSS_EMPTIED, isolated=False)
    s = grid_pnl.summary(b, b.metrics(), liquidated=True)
    assert s["status"] == "unchecked"
    assert str(s["reason"]).startswith("the cross liquidation took the whole account")
    assert s["forfeit"] is None and s["liquidation_loss"] == "not available"


LIQUIDATED = {"position": 1.0, "avg_px": 110.0, "price": 80.0, "fee": 0.0, "slippage": 0.0,
              "backstop": False, "equity": 970.0}  # fmt: skip


@pytest.mark.parametrize(
    "metrics, liquidation, equity, reason",
    [
        ({"net_pnl": 9.4}, None, pd.DataFrame({"ts": [], "price": []}),
         "the equity curve is empty"),
        ({"net_pnl": -30.1}, LIQUIDATED, pd.DataFrame({"ts": [T0], "price": [80.0]}),
         "the equity curve has no isolated_margin for the isolated liquidation"),
        ({"grid_stop_ts": None}, None, None, "metrics.json has no net_pnl"),
    ],
)  # fmt: skip
def test_a_run_that_cannot_be_split_still_shows_its_card(
    tmp_path: Path,
    metrics: dict,
    liquidation: dict | None,
    equity: pd.DataFrame | None,
    reason: str,
) -> None:
    fills: list[HandFill] = [(1, "BUY", 1, 110.0, 0, 0), (2, "SELL", 2, 120.0, 0, 0)]
    if liquidation:
        fills = [(1, "BUY", 1, 110.0, 0, 0), (2, "SELL", "LIQUIDATION", 80.0, 0, 0)]
    run = save_run(tmp_path, fills, metrics, liquidation, equity)
    client = panel(tmp_path)

    card = client.get(f"/api/runs/{run}")
    assert card.status_code == 200
    shown = {k: v for k, v in card.json()["metrics"].items() if k in grid_pnl.METRICS}
    assert shown == grid_pnl.unavailable(reason)
    assert shown["grid_breakdown_check"] == f"unchecked: {reason}"
    grid = client.get(f"/api/runs/{run}/grid")
    assert grid.status_code == 200
    summary = shown | {"status": "unchecked", "reason": reason}
    if liquidation:
        # Liquidado, pero sin reparto: las dos líneas de la liquidación salen sin cifra, y no
        # faltan como en un run sin liquidación.
        summary |= {"liquidation_loss": "not available", "forfeit": "not available"}
    assert grid.json() == {"cycles": None, "lots": None, "summary": summary}


def test_an_unforeseen_failure_also_goes_to_the_card(tmp_path: Path) -> None:
    fills: list[HandFill] = [(1, "BUY", 1, 110.0, 0, 0), (2, "SELL", 2, 120.0, 0, 0)]
    run = save_run(tmp_path, fills, {"net_pnl": 10.0})
    pd.DataFrame({"x": [1]}).to_parquet(tmp_path / "runs" / run / "levels.parquet")
    check = panel(tmp_path).get(f"/api/runs/{run}").json()["metrics"]["grid_breakdown_check"]
    assert check.startswith("unchecked: the run's tables cannot be read (AttributeError")


@pytest.mark.parametrize(
    "mode, budget, low, backstop",
    [
        ("isolated", 10_000.0, 8_530.0, False),
        ("isolated", 10_000.0, 8_500.0, True),
        ("cross", 8_000.0, 7_980.0, False),
    ],
)
def test_a_grid_liquidated_for_real_adds_up(
    tmp_path: Path, mode: str, budget: float, low: float, backstop: bool
) -> None:
    # GridNeutral de 9 000 a 10 000 en 5 niveles, a 10x. La 2.ª barra, al bajar, llena las cuatro
    # compras (test_grid.py, `test_a_bar_through_four_buys_fills_all_four`). Los `low` de la 3.ª
    # barra, que liquida a mercado o backstop sin fills en ella, están afinados para las cuatro.
    # En cross, con menos presupuesto: con el de la cuenta, la cuarta ya no cabe al llenarse.
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_000, 8_990, 9_100),
            (9_100, 9_100, low, 8_900), (8_900, 9_000, 8_800, 8_900)]  # fmt: skip
    cfg = run_config(ohlc_catalog(tmp_path / "catalog", rows), 10, 1, slippage_bps=1.5)
    params = {"lower": 9_000.0, "upper": 10_000.0, "levels": 5, "budget": budget,
              "leverage": 10.0}  # fmt: skip
    cfg = dataclasses.replace(
        cfg,
        account=dataclasses.replace(cfg.account, margin_mode=mode),
        strategy=config.Strategy("cayiforge.strategies.grid_neutral:GridNeutral", params),
    )
    r = runner.run(cfg)
    # Las cuatro compras y la liquidación.
    assert list(r.fills.order_type) == ["LIMIT"] * 4 + ["LIQUIDATION"]
    liq = r.liquidation
    assert liq is not None and liq["backstop"] == backstop and not liq["after_fills"]
    # El reparto lee el margen aislado de la liquidación en la última fila de la curva.
    assert r.equity.ts.iloc[-1] == pd.Timestamp(liq["ts"], tz="UTC")
    computed = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, 10, r.liquidation)
    run_dir = store.save(tmp_path / "runs", r, computed | r.extra_metrics)
    split = grid_pnl.read(run_dir)
    assert split is not None
    assert split.check == "ok"
    assert set(split.lots.exit) == {"liquidation"}
    assert split.liquidation_loss is not None and split.liquidation_loss < 0
    # La backstop se queda el margen que quedaba; la de mercado, sin hueco, nada más.
    assert split.forfeit is not None
    assert split.forfeit > 0 if backstop else split.forfeit == 0.0


def test_a_backstop_after_a_gap_past_bankruptcy_gives_a_negative_forfeit(tmp_path: Path) -> None:
    # GridNeutral de 9 000 a 10 000 en 3 niveles, a 10x, isolated: la 2.ª barra compra en 9 000 y
    # la 3.ª abre con hueco en 8 000, por debajo de la quiebra del margen (~8 100). Liquida la
    # backstop, pero a ese precio la pérdida pasa del margen, y en isolated no se pierde más que
    # él: el forfeit es negativo aunque sea backstop (revisor, ronda 17, I-2). Su signo dice qué
    # pasó, no quién liquidó.
    rows = [(9_600.0,) * 4, (9_600.0, 9_600.0, 8_990.0, 9_100.0),
            (8_000.0, 8_000.0, 7_900.0, 7_950.0), (7_950.0,) * 4]  # fmt: skip
    cfg = run_config(ohlc_catalog(tmp_path / "catalog", rows), 10, 1, slippage_bps=1.5)
    params = {"lower": 9_000.0, "upper": 10_000.0, "levels": 3, "budget": 10_000.0,
              "leverage": 10.0}  # fmt: skip
    cfg = dataclasses.replace(
        cfg,
        account=dataclasses.replace(cfg.account, margin_mode="isolated"),
        strategy=config.Strategy("cayiforge.strategies.grid_neutral:GridNeutral", params),
    )
    r = runner.run(cfg)
    liq = r.liquidation
    assert liq is not None and liq["backstop"] and not liq["after_fills"]
    computed = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, 10, r.liquidation)
    run_dir = store.save(tmp_path / "runs", r, computed | r.extra_metrics)
    split = grid_pnl.read(run_dir)
    assert split is not None and split.check == "ok"
    # Cuenta propia, sin el margen aislado: lo que dejarían los fills a sus precios, más el
    # funding, menos la equity que de verdad quedó.
    f = r.fills
    sign = f.order_side.map({"BUY": 1.0, "SELL": -1.0})
    cash = float((-sign * f.quantity * f.price).sum() - f.commission.sum() - f.slippage.sum())
    funding = float(r.funding.payment.sum()) if len(r.funding) else 0.0
    own = 10_000.0 + cash + funding - float(r.equity.equity.iloc[-1])
    assert split.forfeit is not None and split.forfeit < 0
    assert split.forfeit == pytest.approx(own, abs=1e-6)
    summary = panel(tmp_path).get(f"/api/runs/{run_dir.name}/grid").json()["summary"]
    assert summary["status"] == "ok"
    assert summary["forfeit"] == pytest.approx(own, abs=1e-6)


@pytest.mark.parametrize(
    "mode, low, backstop",
    [("isolated", 8_185.0, False), ("isolated", 8_000.0, True), ("cross", 6_216.0, False),
     ("cross", 6_000.0, True)],
)  # fmt: skip
def test_a_grid_liquidated_in_the_bar_it_fills_adds_up(
    tmp_path: Path, mode: str, low: float, backstop: bool
) -> None:
    # GridNeutral de 9 000 a 10 000 en 3 niveles, a 10x, empezando en 9 600: una sola compra, la
    # de 9 000 (Mejora Continua, run 22, punto 2). La 2.ª barra la llena y, en la misma barra, el
    # precio sigue hasta liquidar: así no depende de cuántas límites llene Nautilus de una vela.
    # Los mínimos, lejos de las fronteras entre liquidación a mercado y backstop.
    rows = [(9_600.0,) * 4, (9_600.0, 9_600.0, low, 9_100.0), (9_100.0,) * 4]
    cfg = run_config(ohlc_catalog(tmp_path / "catalog", rows), 10, 1, slippage_bps=1.5)
    params = {"lower": 9_000.0, "upper": 10_000.0, "levels": 3, "budget": 10_000.0,
              "leverage": 10.0}  # fmt: skip
    cfg = dataclasses.replace(
        cfg,
        account=dataclasses.replace(cfg.account, margin_mode=mode),
        strategy=config.Strategy("cayiforge.strategies.grid_neutral:GridNeutral", params),
    )
    r = runner.run(cfg)  # un resultado, no un error
    liq = r.liquidation
    assert liq is not None and liq["after_fills"] and liq["backstop"] == backstop
    assert list(r.fills.order_type) == ["LIMIT", "LIQUIDATION"] and list(r.fills.seq) == [0, 1]
    # El cierre de la estrategia al pararse no ocurrió: su orden queda, marcada, sin fills. Toda
    # orden llena sin la marca tiene los suyos.
    orders = r.tables["orders"]
    assert list(orders[orders.after_liquidation].type) == ["MARKET"]
    filled = orders[(orders.status == "FILLED") & ~orders.after_liquidation]
    assert set(filled.client_order_id) == set(r.fills.client_order_id) - {"LIQUIDATION"}
    # El precio, con la fórmula y las constantes del venue: el respaldo tras la compra (en
    # isolated su margen inicial, en cross la cuenta), menos la comisión maker del fill; y nunca
    # mejor que el propio fill.
    q, avg, v = liq["position"], liq["avg_px"], cfg.rules
    fee = q * avg * v.maker_fee
    collateral = (q * avg / 10 if mode == "isolated" else 10_000.0) - fee
    level = venue.BACKSTOP if backstop else 1.0
    formula = (q * avg - collateral) / (q * (1 - level * v.maintenance_margin))
    assert avg == 9_000.0 and liq["price"] == pytest.approx(min(formula, avg))
    # El dinero cuadra entre tablas: la curva acaba en la equity de la liquidación, que es el
    # capital más el Net PnL de las operaciones.
    # La cross backstop deja la equity en 0: al céntimo, no relativo a cero.
    assert r.equity.equity.iloc[-1] == pytest.approx(liq["equity"], abs=1e-6)
    assert 10_000.0 + r.trades.net_pnl.sum() == pytest.approx(liq["equity"], abs=1e-6)
    computed = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, 10, r.liquidation)
    split = grid_pnl.read(store.save(tmp_path / "runs", r, computed | r.extra_metrics))
    assert split is not None
    if mode == "cross" and backstop:  # el run no guarda el balance que se llevó (grid_pnl)
        assert split.check.startswith("unchecked: the cross liquidation took the whole account")
        assert split.forfeit is None
    else:
        assert split.check == "ok"


def test_the_fills_of_one_instant_go_in_the_order_the_simulator_saw_them(tmp_path: Path) -> None:
    # Las cuatro compras de la rejilla y la liquidación en la misma barra. El informe de Nautilus
    # las da por client_order_id, no por el orden en que se llenaron: las filas siguen `seq`.
    rows = [(10_000.0,) * 4, (10_000.0, 10_000.0, 8_000.0, 9_400.0), (9_400.0,) * 4]
    cfg = run_config(ohlc_catalog(tmp_path / "catalog", rows), 10, 1, slippage_bps=1.5)
    params = {"lower": 9_000.0, "upper": 10_000.0, "levels": 5, "budget": 10_000.0,
              "leverage": 10.0, "stop_k": 100.0}  # fmt: skip
    cfg = dataclasses.replace(
        cfg,
        account=dataclasses.replace(cfg.account, margin_mode="isolated"),
        strategy=config.Strategy("cayiforge.strategies.grid_neutral:GridNeutral", params),
    )
    r = runner.run(cfg)
    assert r.liquidation is not None and r.fills.ts_event.nunique() == 1
    assert list(r.fills.order_type) == ["LIMIT"] * 4 + ["LIQUIDATION"]
    assert list(r.fills.seq) == [0, 1, 2, 3, 4]
    # El precio bajó por ellas.
    assert list(r.fills.price[:4]) == [9_750.0, 9_500.0, 9_250.0, 9_000.0]


def assert_rows_point_to_their_fills(table: pd.DataFrame, fills: pd.DataFrame) -> None:
    """Comprueba que cada fila apunta a fills con su lado, su instante, su precio y su cantidad.

    La entrada de un largo es una compra y su salida una venta (al revés en un corto); los
    precios y los instantes, los de la fila; y la cantidad de la fila cabe en la de cada fill.
    """
    rows = fills.to_dict("records")
    for row in table.to_dict("records"):
        entry = rows[row["entry_fill"]]
        buy, sell = ("BUY", "SELL") if row["side"] == "long" else ("SELL", "BUY")
        assert (entry["order_side"], entry["price"], entry["ts_event"]) == (
            buy, row["entry_px"], row["opened"]
        )  # fmt: skip
        assert row["quantity"] <= entry["quantity"]
        if pd.isna(row["exit_fill"]):
            assert pd.isna(row["closed_at"])
            continue
        exit_ = rows[row["exit_fill"]]
        assert (exit_["order_side"], exit_["price"], exit_["ts_event"]) == (
            sell, row["exit_px"], row["closed_at"]
        )  # fmt: skip
        assert row["quantity"] <= exit_["quantity"]


def test_each_cycle_and_lot_points_to_its_fills_in_fills_parquet() -> None:
    # fills.parquet desordenado, como lo deja el informe de Nautilus (por client_order_id): las
    # posiciones son las de la tabla tal como está, no las del orden en que se reparte.
    fills: list[HandFill] = [
        (2, "SELL", 2, 120.0, 0, 0),
        (1, "BUY", 1, 110.0, 0, 0),
        (4, "SELL", 3, 130.0, 0, 0),
        (3, "BUY", 2, 120.0, 0, 0),
        (5, "BUY", 0, 100.0, 0, 0),
    ]
    t = run_tables(fills, 105.0)
    b = split(fills, 10.0 + 10.0 + 5.0, 105.0)
    assert b.cycles[["side", "entry_fill", "exit_fill"]].values.tolist() == [
        ["long", 1, 0],
        ["long", 3, 2],
    ]
    # El largo de 100, abierto al final: sin exit_fill.
    assert b.lots[["exit", "entry_fill"]].values.tolist() == [["open", 4]]
    assert b.lots.exit_fill.isna().tolist() == [True]
    assert_rows_point_to_their_fills(b.cycles, t["fills"])
    assert_rows_point_to_their_fills(b.lots, t["fills"])


def test_a_close_that_splits_several_lots_points_each_piece_to_the_same_fill() -> None:
    # Un ciclo de 100 a 110 y, al final, dos largos abiertos (110 y 100) que el stop cierra con
    # una sola venta de 2: el más reciente primero.
    fills: list[HandFill] = [
        (1, "BUY", 1, 110.0, 0.1, 0),
        (2, "BUY", 0, 100.0, 0.1, 0),
        (3, "SELL", 1, 110.0, 0.1, 0),  # cierra el de 100 en un ciclo
        (4, "BUY", 0, 100.0, 0.1, 0),
        (6, "SELL", "MARKET", 90.0, 0.3, 0.06),
    ]
    t = run_tables(fills, 90.0, sizes={4: 2.0})
    b = split(fills, 10.0 - 0.2 - 30.0 - 0.5 - 0.06, 90.0, stop_minute=6, sizes={4: 2.0})
    assert b.check == "ok"
    assert b.cycles[["entry_fill", "exit_fill"]].values.tolist() == [[1, 2]]
    assert b.lots[["exit", "entry_fill", "exit_fill", "quantity"]].values.tolist() == [
        ["stop", 3, 4, 1.0],
        ["stop", 0, 4, 1.0],
    ]
    assert_rows_point_to_their_fills(b.cycles, t["fills"])
    assert_rows_point_to_their_fills(b.lots, t["fills"])


def test_buys_and_sells_in_the_same_bar_give_filo_with_both_orders() -> None:
    # Largos abiertos en 110 y en 130 (este, por un hueco). En el minuto 3 se llenan la compra de
    # 100 y la venta de 140, sin orden sabido. Con las compras primero, la venta cierra el largo
    # de 100 (+40); con las ventas primero, el de 130 (+10).
    fills: list[HandFill] = [
        (1, "BUY", 1, 110.0, 0, 0),
        (2, "BUY", 3, 130.0, 0, 0),
        (3, "SELL", 4, 140.0, 0, 0),
        (3, "BUY", 0, 100.0, 0, 0),
    ]
    b = split(fills, 0.0, 100.0)  # paga 340 y cobra 140; le quedan dos largos que valen 200
    assert b.check == "ok"
    assert (b.filo_profit, b.filo_cycles) == (40.0, 1) and b.filo_other == (10.0, 1)
    assert b.metrics()["grid_filo"] == (
        "ambiguous: Binance futures grid (FILO) would give +40.00 USDC with the buys first or "
        "+10.00 USDC with the sells first"
    )
    # Dentro de un lado se mantiene el camino del precio, y sin mezcla no hay segundo orden.
    t = run_tables(fills[:2], 130.0)
    _, other = grid_pnl.in_order(grid_pnl.parse_fills(t["fills"], t["orders"], t["levels"]))
    assert other is None


def test_a_mixed_bar_whose_order_does_not_matter_is_not_ambiguous() -> None:
    # Sin lotes antes, una vela llena la venta de 130 y la compra de 110: con cualquier orden, FILO
    # empareja una con otra (+20). Emp-a no, porque no son vecinas: Binance daría otra cifra.
    fills: list[HandFill] = [(1, "SELL", 3, 130.0, 0, 0), (1, "BUY", 1, 110.0, 0, 0)]
    b = split(fills, 20.0, 110.0)
    assert b.check == "ok" and b.grid_profit == 0.0
    assert b.filo_other is None
    assert (
        b.metrics()["grid_filo"] == "Binance futures grid (FILO) would give +20.00 USDC in 1 cycle"
    )


@pytest.mark.parametrize("path", ["fall", "rebound", "stays"])
def test_a_grid_with_a_partial_fill_then_canceled_adds_up_and_ends_flat(
    tmp_path: Path, path: str
) -> None:
    # La condición de principal sobre los parciales (ronda 19b). El grid por defecto en cross a
    # 2x que baja por su rango: de la compra de 9 000 caben 0,02162 BTC de 0,1, y el resto se
    # cancela (`test_the_default_grid_down_its_range_ends_in_cross_and_in_isolated`, en
    # test_margin.py).
    cfg = run_config(make_catalog(tmp_path / "catalog", PARTIAL_PATHS[path]), 2, 1)
    params = {"lower": 9_000.0, "upper": 11_000.0, "levels": 20}
    r = runner.run(
        dataclasses.replace(
            cfg, strategy=config.Strategy("cayiforge.strategies.grid_neutral:GridNeutral", params)
        )
    )
    orders = r.tables["orders"]
    (cut,) = orders[orders.margin_canceled.notna()].itertuples()
    assert (cut.price, cut.filled_qty, cut.status) == (9_000.0, 0.02162, "CANCELED")
    # 1. Grid profit, Inventory PnL y funding siguen sumando el Net PnL, y las comisiones de
    #    ciclos y lotes son las de todos los fills, también la del parcial.
    computed = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, 2, r.liquidation)
    split = grid_pnl.read(store.save(tmp_path / "runs", r, computed | r.extra_metrics))
    assert split is not None and split.check == "ok"
    assert split.grid_profit + split.inventory_pnl + split.funding == pytest.approx(
        computed["net_pnl"], abs=grid_pnl.TOLERANCE
    )
    commissions = split.cycles.commissions.sum() + split.lots.commissions.sum()
    assert commissions == pytest.approx(r.fills.commission.sum())
    # 2. La parte llena es posición que la rejilla no responde: su venta en el nivel de arriba no
    #    se pone. La cierra la parada del grid, a mercado y con la posición de verdad: al salir
    #    del rango (fall) o al denegársele el nivel que vuelve a poner entero (rebound). Si el
    #    grid sigue vivo (stays), la cierra `on_stop` al acabar los datos, en la última vela.
    (close,) = r.fills[r.fills.order_type == "MARKET"].itertuples()
    if path == "stays":
        assert not r.extra_metrics["grid_stopped"]
        when, how = r.equity.ts.iloc[-1], grid_pnl.END_OF_DATA
    else:
        when, how = pd.Timestamp(r.extra_metrics["grid_stop_ts"]), grid_pnl.STOP
    assert close.ts_event == when and close.quantity == pytest.approx(1.82162)
    lot = split.lots[split.lots.entry_px == 9_000.0]
    assert list(lot.quantity) == [0.02162] and set(lot.exit) == {how}
    # 3. El run no acaba con posición abierta sin contar: plana tras la parada, y sin lotes ni
    #    trades abiertos.
    assert r.equity.position.iloc[-1] == 0
    assert grid_pnl.OPEN not in set(split.lots.exit) and r.trades.closed.all()
