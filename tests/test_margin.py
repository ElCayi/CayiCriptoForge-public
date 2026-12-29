"""La regla de margen de Hyperliquid: backtest/margin.py y lo que hace con ella el simulador.

Primero la regla pura, con cuentas que se hacen a mano; después, runs sobre precios inventados
(con el registro de pruebas desviado, conftest.py): las estrategias que calculan su tamaño con
ella y se paran si les rechazan una orden.
"""

import dataclasses
import json
import random
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.common.component import TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.config import StrategyConfig
from nautilus_trader.core.message import Event
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, OrderStatus, TimeInForce, TriggerType
from nautilus_trader.model.events import OrderCanceled, OrderDenied, OrderFilled, PositionEvent
from nautilus_trader.model.identifiers import ExecAlgorithmId, InstrumentId, StrategyId, TraderId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.orders import Order as NautilusOrder
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from nautilus_trader.trading.strategy import Strategy

from cayiforge.backtest import config, margin, metric_help, metrics, runner, store, trials, venue
from cayiforge.backtest.exchange_rules import floor_lots, floor_qty
from cayiforge.backtest.margin import Order, Position
from cayiforge.backtest.venue import RISK_ENDPOINT, HyperliquidModule
from cayiforge.panel import trade
from test_backtest import (
    FEE,
    INST,
    T0,
    Orders,
    OrdersConfig,
    flat,
    incubation_run,
    make_catalog,
    ohlc_catalog,
    orders_run,
    path_minutes,
    quarters_catalog,
    quarters_config,
    run_config,
    without_the_cap,
)

FLAT = Position()
LOT = Decimal("0.00001")  # el lote de BTC en Hyperliquid


def fits(
    new: Order,
    waiting: tuple[Order, ...] = (),
    balance: float = 1_000.0,
    position: Position = FLAT,
    mark: float = 100.0,
    leverage: float = 1.0,
    isolated: bool = True,
    market_cost: float = 0.0,
) -> bool:
    """Llama a `margin.fits` con una cuenta de 1 000 USDC a 1x en isolated, salvo lo que se dé."""
    return margin.fits(new, waiting, balance, position, mark, leverage, isolated, market_cost)


def test_a_market_order_asks_for_margin_at_the_close_plus_the_buffer() -> None:
    assert margin.market_price(10_000.0) == pytest.approx(10_050.0)
    assert margin.market_price(10_000.0, buffer_bps=0.0) == 10_000.0
    assert margin.initial_margin(-3.0, 100.0, 2.0) == 150.0


@pytest.mark.parametrize("isolated", [True, False])
def test_an_order_of_three_times_the_account_at_1x_does_not_fit(isolated: bool) -> None:
    # 1 000 USDC a 1x: 30 unidades a 100 son 3 000 de margen inicial. Ni a mercado ni límite.
    assert not fits(Order(30.0, 100.0), isolated=isolated)
    assert not fits(Order(30.0, margin.market_price(100.0), market=True), isolated=isolated)
    assert not fits(Order(-30.0, margin.market_price(100.0), market=True), isolated=isolated)
    assert fits(Order(10.0, 100.0), isolated=isolated)


def test_the_fee_does_not_count_and_an_exact_fit_is_accepted() -> None:
    # `maxTradeSzs` = disponible × apalancamiento / mark: la orden que gasta justo lo libre cabe,
    # sin dejar sitio para la comisión; un lote más, no.
    price = margin.market_price(100.0)
    exact = 3 * 1_000.0 / price
    assert fits(Order(exact, price, market=True), leverage=3.0)
    assert not fits(Order(exact + 0.00001, price, market=True), leverage=3.0)


def test_in_isolated_only_the_balance_outside_the_position_backs_a_second_buy() -> None:
    # 6 unidades compradas a 100 con 1x: 600 de margen aislado, 400 libres. La posición gana
    # 300 al subir a 150, pero lo que le sobra a una aislada no respalda órdenes nuevas.
    long = Position(6.0, 100.0, 600.0)
    assert fits(Order(4.0, 100.0), position=long)
    assert not fits(Order(4.1, 100.0), position=long)
    assert not fits(Order(4.0, 110.0), position=long, mark=150.0)


def test_in_cross_the_equity_and_the_position_margin_are_taken_at_the_mark() -> None:
    # 6 unidades a 100 con 2x y 1 000 de saldo. A 100: equity 1 000, margen 300, libres 700. A 80:
    # equity 880, margen 240, libres 640.
    long = Position(6.0, 100.0, 300.0)
    assert fits(Order(14.0, 100.0), position=long, leverage=2.0, isolated=False)
    assert not fits(Order(14.1, 100.0), position=long, leverage=2.0, isolated=False)
    assert fits(Order(16.0, 80.0), position=long, mark=80.0, leverage=2.0, isolated=False)
    assert not fits(Order(16.1, 80.0), position=long, mark=80.0, leverage=2.0, isolated=False)


@pytest.mark.parametrize("isolated", [True, False])
def test_what_reduces_or_closes_never_asks_for_margin(isolated: bool) -> None:
    # Una posición que ya no tiene nada libre (el precio cayó a la mitad y la cuenta está
    # agotada): vender parte o todo cabe siempre, a mercado o con una límite.
    long = Position(10.0, 100.0, 1_000.0)
    for qty in (-1.0, -10.0):
        for order in (Order(qty, margin.market_price(50.0), market=True), Order(qty, 60.0)):
            assert fits(order, position=long, mark=50.0, isolated=isolated)
    assert not fits(Order(1.0, 50.0), position=long, mark=50.0, isolated=isolated)  # ampliar, no


@pytest.mark.parametrize("isolated", [True, False])
def test_an_entry_sent_with_the_close_is_checked_after_the_close_has_paid(isolated: bool) -> None:
    # Cierre y entrada al otro lado enviados a la vez: largo de 10 comprado a 100 que vale 120.
    # El cierre (vender 10 a mercado) va delante: no pide margen, y al llenarse paga 6 pb de
    # 1 200, 0,72. La entrada en corto se comprueba contra la equity que deja, 1 199,28, al
    # precio con colchón. La de toda la equity de antes del cierre (1 200) ya no cabe: es lo que
    # Hyperliquid vería, porque comprueba la segunda orden cuando la primera ya pagó.
    long = Position(10.0, 100.0, 1_000.0)
    price = margin.market_price(120.0)
    close = Order(-10.0, price, market=True)

    def turn(entry: Order, ahead: Order = close, market_cost: float = 0.0006) -> bool:
        return fits(
            entry, (ahead,), position=long, mark=120.0, isolated=isolated, market_cost=market_cost
        )

    assert fits(close, position=long, mark=120.0, isolated=isolated, market_cost=0.0006)
    assert turn(Order(-1_199.28 / price, price, market=True))
    whole = Order(-1_200.0 / price, price, market=True)
    assert not turn(whole)
    # Sin costes cabría (lo que se comprobaba antes). Y una límite que espera no resta nada: no
    # se sabe cuándo se llenará. La comisión de la propia orden tampoco cuenta.
    assert turn(whole, market_cost=0.0)
    assert turn(whole, ahead=Order(-10.0, 121.0))


def test_what_waiting_market_orders_will_pay_comes_off_the_account_except_in_isolated() -> None:
    # Sin dar la vuelta: una compra a mercado de 5 a 100 espera (502,5 de margen con el colchón, y
    # pagará 6 pb de 500, 0,30) y llega otra compra. En cross lo pagado sale de la equity: quedan
    # 1 000 − 0,30 − 502,5 = 497,20. En isolated sale a la vez del saldo y del margen aislado, y
    # lo libre no cambia: 497,50.
    price = margin.market_price(100.0)
    first = Order(5.0, price, market=True)

    def buy(usdc: float, ahead: Order, isolated: bool) -> bool:
        new = Order(usdc / price, price, market=True)
        return fits(new, (ahead,), isolated=isolated, market_cost=0.0006)

    assert buy(497.2, first, isolated=False) and not buy(497.4, first, isolated=False)
    assert buy(497.4, first, isolated=True) and not buy(497.6, first, isolated=True)
    # Las de mercado del otro lado también pagan antes: una venta de 5 que espera no le quita
    # margen a la compra (el lado mayor), pero sí sus 0,30.
    sell = Order(-5.0, price, market=True)
    assert buy(999.6, sell, isolated=False) and not buy(999.8, sell, isolated=False)


@pytest.mark.parametrize("isolated", [True, False])
def test_one_order_larger_than_the_position_is_split(isolated: bool) -> None:
    # Vender 15 con un largo de 10: 10 cierran sin pedir margen y 5 abren contra la equity (800
    # tras caer a 80), así que caben hasta 10 más.
    long = Position(10.0, 100.0, 1_000.0)
    assert fits(Order(-20.0, 80.0), position=long, mark=80.0, isolated=isolated)
    assert not fits(Order(-20.1, 80.0), position=long, mark=80.0, isolated=isolated)


def test_resting_limits_that_open_reserve_at_their_limit_price() -> None:
    # Dos compras en cola de 4 a 90 y 3 a 80 (360 + 240 = 600 reservados al precio límite, no
    # al mark de 100): quedan 400 libres para otra compra.
    waiting = (Order(4.0, 90.0), Order(3.0, 80.0))
    assert fits(Order(5.0, 80.0), waiting)
    assert not fits(Order(5.1, 80.0), waiting)


def test_only_the_larger_side_of_the_queue_counts() -> None:
    # Indicio de M19-2d: con 900 reservados en compras, las ventas que abren se comprueban
    # aparte; caben hasta 1 000, y otra compra solo hasta los 100 que quedan.
    buys = (Order(9.0, 100.0),)
    assert fits(Order(-10.0, 100.0), buys)
    assert not fits(Order(-10.1, 100.0), buys)
    assert fits(Order(1.0, 100.0), buys)
    assert not fits(Order(1.1, 100.0), buys)


def test_resting_limits_that_reduce_do_not_reserve() -> None:
    # Largo de 6 a 100 (600 de margen aislado, 400 libres) con una venta de 6 en cola, que solo
    # reduce: no reserva, y una compra de 4 sigue cabiendo.
    long = Position(6.0, 100.0, 600.0)
    sell = Order(-6.0, 110.0)
    assert fits(sell, position=long)
    assert fits(Order(4.0, 100.0), (sell,), position=long)
    # Otra venta de 6 detrás ya no reduce nada (la primera agota la posición): abre, y se
    # comprueba contra toda la equity, porque para llenarse la posición tiene que haberse cerrado.
    assert fits(Order(-9.0, 111.0), (sell,), position=long)
    assert not fits(Order(-9.1, 111.0), (sell,), position=long)


def test_the_orders_nearest_to_the_price_reduce_first() -> None:
    # Largo de 6 con ventas de 6 a 120 y 6 a 110: la de 110 se llenaría antes, así que es la que
    # reduce, y la de 120 abre entera (720 de margen). Una tercera a 130 abre también: 720 + 130
    # por unidad contra 1 000 de equity.
    long = Position(6.0, 100.0, 600.0)
    waiting = (Order(-6.0, 120.0), Order(-6.0, 110.0))
    assert margin.opening(6.0, margin.by_fill_order(waiting)) == [0.0, 6.0]
    assert fits(Order(-2.0, 130.0), waiting, position=long)
    assert not fits(Order(-2.2, 130.0), waiting, position=long)
    # Una a mercado va delante de todas: reduce ella, y cabe aunque no quede margen.
    assert fits(Order(-6.0, 100.5, market=True), waiting, position=long, balance=600.0)


def test_a_waiting_reduce_only_order_never_opens_nor_pays_for_what_it_cannot_fill() -> None:
    # M-3 (revisor-b de la ronda 19): un largo de 3 y dos cierres reduce-only a mercado delante
    # de una venta que abre. El primero agota el largo; el segundo no tiene ya qué reducir: no
    # abre (no se le cuenta margen a la venta) y no se llena (no paga). La venta de 9 abre
    # contra toda la equity: 1 000 − 3 × 100 × 1 % (lo que paga el primero) = 997, y caben 9,97.
    long = Position(3.0, 100.0, 300.0)
    close = Order(-3.0, 100.5, market=True, reduce_only=True)
    entry = Order(-9.9, 100.5, market=True)
    case = {"position": long, "leverage": 1.0, "market_cost": 0.01, "isolated": False}
    assert fits(entry, (close, close), mark=100.0, **case)
    assert margin.market_fills(3.0, (close, close)) == [3.0, 0.0]
    # Sin la marca, el segundo cierre abría 3 y pagaba otro 1 %: la venta no cabía.
    plain = dataclasses.replace(close, reduce_only=False)
    assert not fits(entry, (close, plain), mark=100.0, **case)
    # Una reduce-only del mismo lado que la posición no reduce nada.
    assert margin.market_fills(3.0, (Order(1.0, 100.5, market=True, reduce_only=True),)) == [0.0]


def test_float_dust_does_not_turn_a_reduction_into_an_opening() -> None:
    # 0,3 − 0,1 no da 0,2 en coma flotante, sino un pelo menos: sin redondear, la venta de 0,2
    # que acaba de cerrar la posición "abriría" 2,8e-17 y, con la cuenta ya sin equity, se
    # rechazaría una orden que solo reduce.
    assert 0.2 - (0.3 - 0.1) > 0
    long = Position(0.3, 100.0, 30.0)
    waiting = (Order(-0.1, 20.0, market=True),)
    assert margin.opening(0.3, [*waiting, Order(-0.2, 20.0, market=True)]) == [0.0, 0.0]
    assert fits(Order(-0.2, 20.0, market=True), waiting, balance=20.0, position=long, mark=20.0)


def test_two_equal_orders_are_told_apart() -> None:
    # Dos ventas idénticas con un largo de 6: la que ya esperaba reduce y la nueva abre.
    long = Position(6.0, 100.0, 600.0)
    sell = Order(-6.0, 110.0)
    assert not fits(Order(-6.0, 110.0), (sell,), position=long, balance=600.0)


def test_a_fill_moves_the_isolated_margin_like_the_simulator() -> None:
    # Abrir aporta el margen inicial; cerrar una parte deja al resto (margen − comisión) por lo que
    # queda entre lo que había, gane o pierda; al quedar plana no queda margen.
    p = margin.fill(FLAT, 3.0, 10_000.0, leverage=3.0)
    assert (p.qty, p.avg_px, p.isolated_margin) == (3.0, 10_000.0, 10_000.0)
    p = margin.fill(p, -1.0, 9_800.0, leverage=3.0, costs=4.41)
    assert p.isolated_margin == pytest.approx((10_000.0 - 4.41) * 2 / 3)
    p = margin.fill(p, -1.0, 10_200.0, leverage=3.0)
    assert p.isolated_margin == pytest.approx((10_000.0 - 4.41) / 3)
    flat = margin.fill(p, -1.0, 10_000.0, leverage=3.0)
    assert (flat.qty, flat.isolated_margin) == (0.0, 0.0)
    # Dar la vuelta con una orden: cierra y abre una posición nueva, con su mínimo si lo hay, y los
    # costes no salen de su margen.
    short = margin.fill(p, -2.0, 10_000.0, leverage=3.0, floor=5_000.0)
    assert (short.qty, short.avg_px, short.isolated_margin) == (-1.0, 10_000.0, 5_000.0)
    short = margin.fill(p, -2.0, 10_000.0, leverage=3.0, costs=12.0, slippage=3.0)
    assert short.isolated_margin == pytest.approx(10_000.0 / 3)


# Posiciones aisladas de verdad, medidas en la API pública de Hyperliquid (docs/backtest.md,
# "Margen"): la palanca, el margen con que se empieza (None: desde plana), los pasos (un fill:
# cantidad con signo, precio y comisión; o un pago de funding, con signo) y el margen tras cada uno.
type Fill = tuple[float, float, float]
MEASURED: dict[str, tuple[float, float | None, list[Fill | float], list[float]]] = {
    # Queda 0,00001 BTC de 0,00304, y sigue vivo: la API daba 0,039659.
    "BTC-almost-closed": (12, 12.227458, [(-0.00304, 49_193.7, 0.0), (0.00303, 49_192.0, 0.171408)],
                          [0.039658]),
    "BTC-loses": (12, 24.260901, [(-0.006, 49_181.0, 0.0), (0.00478, 49_201.0, 0.270457)],
                  [4.878057]),
    "TAO-loses": (1, None, [(2.053, 181.48, 0.33532), -0.00466, (-2.041, 180.76, 0.332038)],
                  [372.243120, 372.238460, 2.173832]),
    "XRP-gains": (10, None, [(-77.0, 0.81125, 0.048848), 0.010955, (46.0, 0.7993, 0.028751),
                             -0.000616], [6.197777, 6.208732, 2.488044, 2.487428]),
    "BTC-gains-twice": (12, None, [(-0.00479, 49_197.0, 0.271001), (0.00096, 49_177.0, 0.05429),
                                   (0.00114, 49_173.0, 0.064465), 0.001654],
                        [19.366802, 15.441946, 10.800371, 10.802025]),
}  # fmt: skip


@pytest.mark.parametrize("case", MEASURED)
def test_closing_a_part_leaves_the_margin_measured_in_hyperliquid(case: str) -> None:
    leverage, start, steps, expected = MEASURED[case]
    position, seen = FLAT, []
    if start is not None:  # el margen ya medido con la posición abierta
        (qty, px, _), *steps = steps  # pyright: ignore[reportGeneralTypeIssues] (el primero es un fill)
        position = Position(qty, px, start)
    for step in steps:
        if isinstance(step, tuple):
            qty, px, fee = step
            position = margin.fill(position, qty, px, leverage, costs=fee)
        else:
            position = dataclasses.replace(
                position, isolated_margin=position.isolated_margin + step
            )
        seen.append(position.isolated_margin)
    assert seen == pytest.approx(expected, abs=2e-6)


def test_what_a_partial_close_slips_does_not_touch_what_is_left() -> None:
    # 0,16429 BTC a 10 000 y a 1x, y se cierran 0,16428 a mercado: al 0,00001 que queda le tocan su
    # margen y su parte de las comisiones, 10 centavos; su mantenimiento son 0,00125. Con
    # todo el coste a su cargo quedaba en −0,886: se liquidaba y el run acababa.
    fee, slip = 10_000 * 0.00045, 10_000 * 0.00015
    whole = margin.fill(FLAT, 0.16429, 10_000.0, 1, 0.0, 0.16429 * (fee + slip), 0.16429 * slip)
    assert whole.isolated_margin == pytest.approx(0.16429 * (10_000 - fee - slip))
    costs, slippage = 0.16428 * (fee + slip), 0.16428 * slip
    left = margin.fill(whole, -0.16428, 10_000.0, 1, 0.0, costs, slippage)
    assert left.qty == 0.00001
    paid = 0.16428 * fee
    assert left.isolated_margin == pytest.approx((whole.isolated_margin - paid) * 0.00001 / 0.16429)
    assert left.isolated_margin == pytest.approx(0.0999, abs=1e-4)


# Vueltas en un solo fill en posiciones aisladas de verdad, vistas en vivo en la API pública de
# Hyperliquid (docs/backtest.md, "Margen"): apalancamiento, lo que había, el fill (cantidad y
# precio), su comisión y el margen que quedó (`rawUsd` + szi · entryPx).
TURNS = {
    "BTC, taker, gana": (40, -0.00413, 0.01592, 49_500.0, 0.340433, 14.590125),
    "BTC, maker, gana": (10, -0.0003, 0.00117, 49_521.0, 0.00869, 4.308327),
    "ENA, taker, pierde": (3, 1_206.0, -2_967.0, 0.12922, 0.165626, 75.852140),
    "SUI, maker, pierde": (10, 11.2, -200.5, 0.56716, -0.003411, 10.736338),
    "PUMP, maker, abre un tercio": (10, 234_118.0, -351_176.0, 0.00341, 0.04311, 39.916778),
}


@pytest.mark.parametrize("case", TURNS)
def test_a_turn_in_one_fill_opens_with_the_margin_seen_in_hyperliquid(case: str) -> None:
    # Lo nuevo nace con su margen inicial entero: ni la comisión, ni lo que lo cerrado ganó o
    # perdió, salen de él.
    leverage, held, qty, px, fee, expected = TURNS[case]
    before = Position(held, px * 1.01, 1.0)
    turned = margin.fill(before, qty, px, leverage, costs=fee)
    assert (turned.qty, turned.avg_px) == (pytest.approx(held + qty), px)
    assert turned.isolated_margin == pytest.approx(expected, abs=2e-6)


def test_a_turn_pays_its_costs_from_the_balance() -> None:
    # Un largo de 2 a 10 000 a 10x; se venden 2,5 a 10 100 con 25,25 de costes. Los 0,5 que abre
    # nacen con sus 505, o con el mínimo de la config. Y por poco que abra, no debe nada de lo que
    # cerró.
    long = margin.fill(FLAT, 2.0, 10_000.0, 10, 0.0, 20.0)
    assert margin.fill(long, -2.5, 10_100.0, 10, 0.0, 25.25).isolated_margin == pytest.approx(505)
    assert margin.fill(long, -2.5, 10_100.0, 10, 800.0, 25.25).isolated_margin == 800
    left = margin.fill(long, -2.00001, 10_100.0, 10, 0.0, 12.0)
    assert left.isolated_margin == pytest.approx(0.0101)


def test_the_margin_call_price_is_where_the_collateral_meets_the_maintenance_margin() -> None:
    # Largo de 10 a 10 000 con 9 955 detrás y mantenimiento del 1,25 %: 9 118,48; un corto, al
    # otro lado. A 2/3 del margen (la backstop), más lejos.
    price = margin.margin_call_price(9_955.0, 10.0, 10_000.0, 0.0125)
    assert price == pytest.approx((100_000 - 9_955) / (10 * 0.9875))
    assert margin.margin_call_price(9_955.0, -10.0, 10_000.0, 0.0125) == pytest.approx(
        (100_000 + 9_955) / (10 * 1.0125)
    )
    assert margin.margin_call_price(9_955.0, 10.0, 10_000.0, 0.0125, level=2 / 3) < price


# Un largo de 2 BTC abierto a 10 000 con 10 000 USDC; el precio cae a 9 000 (equity de 8 000).
LONG_2 = Position(2.0, 10_000.0, 10_000.0 * 2 / 3)


def fitting(
    qty: float,
    position: Position = LONG_2,
    isolated: bool = False,
    leverage: float = 3.0,
    balance: float = 10_000.0,
    floor: float = 0.0,
    fee: float = 0.0,
) -> float:
    """Llama a `margin.fitting` a 9 000, con el largo de 2 BTC y 10 000 USDC en cross a 3x."""
    return margin.fitting(qty, 9_000.0, balance, position, leverage, isolated, floor, fee)


def test_what_fits_of_a_fill_in_cross_is_what_the_equity_backs() -> None:
    # A 9 000 la equity es 8 000 y respalda 8 000 × 3 / 9 000 = 2,66667 BTC: de una compra de
    # 0,9 caben 0,66667; una de 0,5 cabe entera.
    assert fitting(0.9) == pytest.approx(8_000 * 3 / 9_000 - 2)
    assert fitting(0.5) == 0.5
    # Con 2,7 BTC ya no cabe nada (7 300 × 3 / 9 000 = 2,43 < 2,7).
    assert fitting(0.9, Position(2.7, 10_000.0)) == 0.0


def test_what_closes_always_fits_and_a_turn_opens_against_the_whole_equity() -> None:
    assert fitting(-1.5) == 1.5
    assert fitting(-1.5, Position(2.7, 10_000.0)) == 1.5  # sin margen para abrir, cierra igual
    # Vender 5: cierra 2 y abre 3 en corto contra la equity entera (8 000): caben 2,66667.
    assert fitting(-5.0) == pytest.approx(2 + 8_000 * 3 / 9_000)
    assert fitting(-5.0, isolated=True) == pytest.approx(2 + 8_000 * 3 / 9_000)
    # En isolated, la comisión (1 %) sale del saldo: 180 por los 2 que cierra y 90 por cada BTC que
    # abre, con sus 3 000 de margen. Lo demás no la cuenta: ni al ampliar, ni en cross.
    assert fitting(-5.0, isolated=True, fee=0.01) == pytest.approx(2 + 7_820 / 3_090)
    # Con un mínimo de 7 800 quedan 20 para la comisión de lo que abre.
    assert fitting(-5.0, isolated=True, fee=0.01, floor=7_800) == pytest.approx(2 + 20 / 90)
    assert fitting(-5.0, fee=0.01) == fitting(-5.0)
    assert fitting(2.0, isolated=True, fee=0.01) == fitting(2.0, isolated=True)


def test_a_turn_that_only_fits_without_its_costs_is_trimmed() -> None:
    # Un caso del test al azar de abajo, donde el reparto de los costes chocaba con el invariante:
    # un corto a 91 569, a 5x, y una compra que le da la vuelta a 95 475,72. Sin contar la comisión
    # cabrían 0,37646, y el margen de lo nuevo pasaría del saldo; contándola, 0,37618.
    short = Position(-0.21655, 91_568.99708797084, 1_734.32773118687)
    account = (95_475.7249867622, 3_899.6122427655273, short, 5, True)
    blind = margin.fitting(0.55584, *account)
    fit = margin.fitting(0.55584, *account, fee=0.00015)
    assert floor_lots(blind, LOT) == Decimal("0.37646")
    assert floor_lots(fit, LOT) == Decimal("0.37618")
    px, balance = account[:2]
    assert breaks_the_invariant(short, balance, 0.37646, px, 5, True)
    assert not breaks_the_invariant(short, balance, 0.37618, px, 5, True)


def test_a_market_turn_that_cannot_pay_its_costs_is_rejected() -> None:
    # Largo de 10 a 100 a 2x, con 1 000 en la cuenta: vender 29 a mercado cierra 10 y abre 19, que
    # piden 950. Caben, pero no si la orden cuesta un 2 % de sus 2 900: quedan 942. Con 28, que
    # piden 900, quedan 944.
    long = Position(10.0, 100.0, 500.0)
    turn = Order(-29.0, 100.0, market=True)
    assert fits(turn, position=long, leverage=2)
    assert not fits(turn, position=long, leverage=2, market_cost=0.02)
    assert fits(Order(-28.0, 100.0, market=True), position=long, leverage=2, market_cost=0.02)
    # Una límite se mira al llenarse. En cross la comisión no cuenta, como estaba medido.
    limit = Order(-29.0, 100.0)
    assert fits(limit, position=long, leverage=2, market_cost=0.02)
    assert fits(turn, position=long, leverage=2, isolated=False, market_cost=0.02)


@pytest.mark.parametrize(("leverage", "enters"), [(1, True), (3, True), (4, True), (5, False)])
def test_a_market_turn_does_not_add_its_costs_to_the_submission_buffer(
    leverage: int, enters: bool
) -> None:
    # Revisor de la 3f, M1. Con 10 000 y un largo del 95 %, abrir del otro lado el tamaño de Hold y
    # SmaCross (equity · palanca / (precio · 1,005)): pide 10 000 con el colchón y 9 950,25 al
    # llenarse, más 6 pb de todo el fill. A 4x son 46,68 y caben (9 996,93); a 5x, 58,35 y no.
    held = 0.95 * leverage
    long = Position(held, 10_000.0, held * 10_000 / leverage)
    price = margin.market_price(10_000.0)
    turn = Order(-(held + 10_000 * leverage / price), price, market=True)

    def sent(new: Order, isolated: bool = True) -> bool:
        return fits(new, position=long, balance=10_000.0, mark=10_000.0, leverage=leverage,
                    isolated=isolated, market_cost=0.0006)  # fmt: skip

    assert sent(turn) == enters and sent(turn, isolated=False)
    # Sin costes, el colchón sigue mandando: un poco más no cabe a ninguna palanca.
    assert not sent(dataclasses.replace(turn, qty=turn.qty * 1.001))


def test_in_isolated_only_the_balance_outside_the_position_backs_what_opens() -> None:
    # El margen aislado del largo es 6 666,67: lo libre son 3 333,33, y lo que pierde la
    # posición no lo toca. Caben 3 333,33 × 3 / 9 000 = 1,11111.
    assert fitting(2.0, isolated=True) == pytest.approx((10_000 - 10_000 * 2 / 3) * 3 / 9_000)
    assert fitting(1.0, isolated=True) == 1.0


def test_an_isolated_floor_the_account_cannot_pay_lets_nothing_open() -> None:
    # Sin posición y con 8 990 en la cuenta, un mínimo de 9 500 no cabe: no abre nada. Al dar la
    # vuelta, la parte que cierra sí.
    assert fitting(0.5, FLAT, isolated=True, balance=8_990.0, floor=9_500.0) == 0.0
    assert fitting(0.5, FLAT, isolated=True, balance=8_990.0, floor=8_000.0) == 0.5
    assert fitting(-3.0, isolated=True, floor=9_500.0) == 2.0


def breaks_the_invariant(
    position: Position, balance: float, qty: float, px: float, leverage: float, isolated: bool
) -> bool:
    """Dice si un fill de `qty` (con signo) a `px` rompe el invariante de `check_filled_margin`.

    La misma cuenta que el simulador hace tras el fill, en puro: con la comisión maker del fill
    cargada al saldo y al margen aislado, y sin contarla, como allí.
    """
    costs = abs(qty) * px * 0.00015
    after = margin.fill(position, qty, px, leverage, 0.0, costs)
    q0, avg0 = position.qty, position.avg_px
    if not (abs(after.qty) > abs(q0) or q0 * after.qty < 0):
        return False  # no abrió: no se comprueba
    closing = min(abs(qty), abs(q0)) if q0 * qty < 0 else 0.0
    balance_after = balance + closing * (px - avg0) * (1 if q0 > 0 else -1) - costs
    if isolated:
        needed, have = after.isolated_margin, balance_after
    else:
        needed = margin.initial_margin(after.qty, px, leverage)
        have = balance_after + costs + after.qty * (px - after.avg_px)
    return needed > have + margin.TOLERANCE * max(1.0, abs(have))


def test_filling_what_fits_never_breaks_the_invariant_and_a_bit_more_does() -> None:
    # Cuentas al azar: llenar lo que `fitting` dice (hacia abajo al lote) nunca rompe el
    # invariante al llenarse, y un 0,1 % de la cuenta más ya sí. Es su frontera, no otra regla.
    rng = random.Random(19)
    seen = {"whole": 0, "part": 0, "none": 0}
    for _ in range(20_000):
        leverage = rng.choice([1, 2, 3, 5, 10, 20, 40])
        isolated = rng.random() < 0.5
        px = rng.uniform(5_000, 120_000)
        balance = rng.uniform(500, 50_000)
        size = balance / px * leverage
        q0 = rng.choice([0.0, 1.0, -1.0]) * round(rng.uniform(0.001, 3) * size, 5)
        avg = px * rng.uniform(0.85, 1.15) if q0 else 0.0
        own = min(abs(q0) * avg / leverage * rng.uniform(0.3, 1.0), balance) if q0 else 0.0
        position = Position(q0, avg, own)
        side = rng.choice([1, -1])
        qty = side * round(rng.uniform(0.00001, 3) * size, 5)
        if not qty:
            continue
        # La comisión que cobra `breaks_the_invariant`: en isolated, una vuelta la paga del saldo.
        fit = margin.fitting(qty, px, balance, position, leverage, isolated, fee=0.00015)
        assert 0 <= fit <= abs(qty)
        lots = float(floor_lots(fit, LOT))
        case = (position, balance, qty, px, leverage, isolated)
        assert not (lots and breaks_the_invariant(position, balance, side * lots, *case[3:])), case
        if fit >= abs(qty):
            seen["whole"] += 1
            continue
        seen["part" if lots else "none"] += 1
        more = lots + max(2 * float(LOT), 0.001 * size)
        if more <= abs(qty):
            assert breaks_the_invariant(position, balance, side * more, *case[3:]), case
    assert min(seen.values()) > 2_000  # los tres casos, de sobra


# --- En el simulador: runs sobre precios inventados ----------------------------------------------


@pytest.mark.parametrize("side", [1, -1], ids=["long", "short"])
def test_the_box_of_the_panel_gives_the_margin_and_the_liquidation_of_the_simulator(
    tmp_path: Path, side: int
) -> None:
    # La caja largo/corto solo abre: la regla de cerrar una parte y el funding no la tocan. Usa
    # `margin.fill`, y aquí se compara con un run de verdad.
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), 10, 1, 1.5)
    plan = (f"{'BUY' if side > 0 else 'SELL'} 0.50000",)
    cfg = dataclasses.replace(
        cfg,
        account=dataclasses.replace(cfg.account, margin_mode="isolated"),
        strategy=config.Strategy("test_backtest:Orders", {"orders": plan}),
    )
    row = runner.run(cfg).equity.iloc[-1]
    box = trade.Trade(side, 10_000.0, 10_000.0 - 100 * side, 10_000.0 + 100 * side)
    costs = trade.Costs(cfg.rules.taker_fee, cfg.rules.maker_fee, cfg.venue.slippage_bps)
    assert trade.opened(box, 0.5, 10, costs).isolated_margin == pytest.approx(row.isolated_margin)
    maint = cfg.rules.maintenance_margin
    assert trade.liquidation(box, 0.5, 10, costs, maint) == pytest.approx(row.liq_price)


def test_the_incubation_and_the_band_close_a_part_and_pay_funding_with_the_same_rule(
    tmp_path: Path,
) -> None:
    # Las dos corren el runner, sin cuentas propias. Un corto de 1 BTC a 10x que cierra medio dentro
    # de un hueco de la incubación, con funding cobrado cada hora: el margen, igual que con el 1m.
    folder = Path(runner.__file__).parent
    for name in ("incubate.py", "band.py"):
        code = (folder / name).read_text()
        assert "runner.simulate(" in code and "isolated_margin" not in code
    candle = (10_000.0, 10_000.0, 9_900.0, 9_900.0)
    quarters = [flat(10_000.0)] * 4 + [candle] + [flat(9_900.0)] * 7
    ones = {m: flat(10_000.0 if m < 60 else 9_900.0) for m in range(180)}
    hole = {m: ohlc for m, ohlc in ones.items() if not 60 <= m < 75}
    margins = []
    for name, minutes in {"gap": hole, "1m": ones | path_minutes((10_000.0, 9_900.0))}.items():
        path = quarters_catalog(tmp_path / name, quarters, minutes, funding_rate=0.001)
        cfg = quarters_config(path, ("SELL 1.00000;BUY 0.50000 @ 9950",), leverage=10)
        cfg = dataclasses.replace(
            cfg, account=dataclasses.replace(cfg.account, margin_mode="isolated")
        )
        margins.append(incubation_run(cfg).equity.isolated_margin.iloc[-1])
    first = 1_000 - 10_000 * FEE + 10_000 * 0.001  # abrir, y el funding de la 01:00
    left = (first - 0.5 * 9_950 * 0.00015) / 2 + 0.5 * 9_900 * 0.001  # medio, y el de las 02:00
    assert margins == pytest.approx([left, left])


SMA = "cayiforge.strategies.sma_cross:SmaCross"
# Sube, cae y vuelve a subir: con medias de 2 y 3 barras, la sma_cross entra larga, da la vuelta a
# corta y otra vez a larga.
SHAPE = (0, 1, 2, 3, 4, 3, 1, -1, -3, -1, 2, 5, 8, 6, 3, 0, -3)
WAVES = [10_000.0 + 100 * x for x in SHAPE]
RIPPLES = [10_000.0 + 5 * x for x in SHAPE]  # las mismas, tan pequeñas que a 20x no liquidan


def with_strategy(
    cfg: config.RunConfig, path: str, margin_mode: str, **params: object
) -> config.RunConfig:
    """Devuelve `cfg` con la estrategia `path`, sus `params` y la cuenta en `margin_mode`."""
    return dataclasses.replace(
        cfg,
        account=dataclasses.replace(cfg.account, margin_mode=margin_mode),
        strategy=config.Strategy(path, params),
    )


def test_the_hold_sizes_its_order_at_the_price_its_margin_is_checked_at(tmp_path: Path) -> None:
    # M19-3: con exposure = leverage = 3 y 10 000 USDC, la Hold no compra 3 BTC a 10 000 sino
    # 30 000 / 10 050 (el cierre más el colchón de 50 pb), hacia abajo al lote: lo que cabe.
    r = runner.run(run_config(make_catalog(tmp_path, [10_000.0] * 3), leverage=3, exposure=3))
    assert list(r.fills.quantity) == [2.98507]
    needed = margin.initial_margin(2.98507, margin.market_price(10_000.0), 3)
    assert 10_000.0 - 0.00001 * 10_050 / 3 < needed <= 10_000.0


@pytest.mark.parametrize("step, side", [(100.0, "BUY"), (-100.0, "SELL")])
def test_the_sma_cross_sizes_its_entry_at_the_buffered_close(
    tmp_path: Path, step: float, side: str
) -> None:
    # También al abrir un corto (M19-2c): con las medias de 2 y 3 barras listas en la tercera,
    # entra con 2 × 10 000 al cierre × 1,005, siempre el precio más caro.
    closes = [10_000.0 + step * i for i in range(5)]
    cfg = run_config(make_catalog(tmp_path, closes), leverage=2, exposure=1)
    r = runner.run(with_strategy(cfg, SMA, "isolated", fast=2, slow=3, exposure=2.0))
    entry = r.fills.iloc[0]
    assert (entry.order_side, entry.price) == (side, closes[2])
    lots = 20_000.0 / margin.market_price(closes[2]) / 0.00001
    assert entry.quantity == pytest.approx(int(lots) * 0.00001, abs=1e-12)
    assert set(r.tables["orders"].status) == {"FILLED"}


def unit_strategy(path: str) -> Strategy:
    """Una estrategia sin motor, para probar sus métodos uno a uno.

    Por el runner, que toma el hash de su código antes de importarla: importada a mano, sus runs
    posteriores en este proceso no se podrían apuntar.
    """
    cfg = run_config("unused", 1, 1)
    cfg = dataclasses.replace(cfg, strategy=config.Strategy(path, {}))
    btype = runner.bar_type(cfg.data.instrument, runner.INTERVALS["1h"])
    return runner.strategy(cfg, btype.instrument_id, btype)


@pytest.mark.parametrize("path", ["cayiforge.strategies.hold:Hold", SMA])
def test_hold_and_sma_cross_stop_on_a_rejection_or_a_denial(path: str) -> None:
    # M19-4: una orden rechazada (el exchange, en live) o denegada (antes de llegar a él) para la
    # estrategia con su motivo; no la reintenta en cada barra.
    handlers = {"on_order_denied": "order denied", "on_order_rejected": "order rejected"}
    for handler, reason in handlers.items():
        strategy = unit_strategy(path)
        assert strategy.report_metrics() == {
            "strategy_stopped": False, "strategy_stop_reason": None, "strategy_stop_ts": None
        }  # fmt: skip
        at = (T0 + pd.Timedelta("2h")).value
        getattr(strategy, handler)(SimpleNamespace(ts_event=at, reason=margin.REJECTED))
        assert strategy.report_metrics() == {
            "strategy_stopped": True,
            "strategy_stop_reason": f"{reason}: Insufficient margin to place order.",
            "strategy_stop_ts": "2026-01-01T02:00:00+00:00",
        }
        strategy.on_bar(SimpleNamespace())  # parada: ni mira la barra


def small(cfg: config.RunConfig, margin_mode: str) -> config.RunConfig:
    """Devuelve `cfg` con una cuenta de 1 000 USDC en `margin_mode`."""
    changed = dataclasses.replace(cfg.account, capital=1_000.0, margin_mode=margin_mode)
    return dataclasses.replace(cfg, account=changed)


def with_orders(cfg: config.RunConfig, *plan: str) -> config.RunConfig:
    """Devuelve `cfg` con la estrategia de test que envía las órdenes de `plan`, una por barra."""
    return dataclasses.replace(
        cfg, strategy=config.Strategy("test_backtest:Orders", {"orders": plan})
    )


def engine_run(cfg: config.RunConfig) -> tuple[BacktestEngine, HyperliquidModule]:
    """Ejecuta `cfg` como `runner.simulate`, pero devuelve el motor sin soltar, para mirarlo.

    Quien lo llama lo suelta (`engine.dispose()`). No pasa por el registro de pruebas.
    """
    prepared = runner.prepare(cfg)
    module = HyperliquidModule(
        prepared.instrument, prepared.cfg, prepared.funding, prepared.exec_type, prepared.btype
    )
    engine = runner.build_engine(prepared.cfg, prepared.instrument, module)
    if prepared.exec_bars:
        engine.add_data(prepared.exec_bars)
    engine.add_data(prepared.bars)
    engine.add_strategy(prepared.strategy)
    try:
        engine.run()
    except BaseException:
        engine.dispose()
        raise
    return engine, module


@pytest.mark.parametrize("margin_mode", ["cross", "isolated"])
def test_the_wrapper_denies_like_the_risk_engine_and_leaves_nothing_behind(
    tmp_path: Path, margin_mode: str
) -> None:
    # El envoltorio del control de riesgo (HyperliquidModule.guard_orders), de punta a punta: una
    # orden de 3x a 1x se deniega con el texto de Hyperliquid, por el mismo camino que cualquier
    # denegación de Nautilus (OrderDenied, estado DENIED), y no deja nada: ni en el exchange, ni
    # en la caché, ni en la cuenta. La orden siguiente, que cabe, se llena como siempre.
    path = make_catalog(tmp_path, [10_000.0] * 4)
    cfg = with_orders(small(run_config(path, 1, 1), margin_mode), "BUY 0.30000", "BUY 0.05000")
    engine, module = engine_run(cfg)
    try:
        denied, filled = sorted(engine.cache.orders(), key=lambda o: o.client_order_id.value)
        assert denied.status == OrderStatus.DENIED
        assert isinstance(denied.last_event, OrderDenied)
        assert denied.last_event.reason == margin.REJECTED == "Insufficient margin to place order."
        assert [type(e).__name__ for e in denied.events] == ["OrderInitialized", "OrderDenied"]
        assert filled.status == OrderStatus.FILLED and filled.filled_qty.as_double() == 0.05
        # Nada queda vivo: ni órdenes abiertas o en vuelo en la caché, ni en el exchange.
        assert engine.cache.orders_open() == [] and engine.cache.orders_inflight() == []
        assert module.exchange.get_open_orders() == []
        # La cuenta solo se movió por la orden que cabía: su comisión.
        balance = engine.cache.account_for_venue(denied.instrument_id.venue).balance_total()
        assert balance.as_double() == pytest.approx(1_000.0 - 0.05 * 10_000 * FEE)
        (position,) = engine.cache.positions()
        assert position.quantity.as_double() == 0.05
        # El bus sigue con un solo endpoint de riesgo, y el control de riesgo solo contó la orden
        # que le llegó.
        assert engine.kernel.msgbus.endpoints().count(RISK_ENDPOINT) == 1
        assert engine.kernel.risk_engine.command_count == 1
        assert module.margin_rejected == {denied.client_order_id.value: margin.REJECTED}
    finally:
        engine.dispose()


class OddOrdersConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    bar_type: BarType
    what: str  # "precision", "modify", "emulated" o "list"


class OddOrders(Strategy):
    """Envía en la primera barra algo que no es una orden corriente."""

    def on_start(self) -> None:
        self.subscribe_bars(self.config.bar_type)
        self.bars = 0

    def on_bar(self, bar: Bar) -> None:
        self.bars += 1
        iid = self.config.instrument_id
        price = Price(9_000.0, bar.close.precision)
        qty = Quantity.from_str("0.01000")
        if self.config.what == "modify" and self.bars == 2:  # la límite ya espera en el libro
            (order,) = self.cache.orders_open()
            self.modify_order(order, Quantity.from_str("0.02000"))
        if self.bars > 1:
            return
        if self.config.what == "precision":  # más decimales que el lote: lo deniega Nautilus
            bad = Quantity.from_str("0.010000001")
            self.submit_order(self.order_factory.market(iid, OrderSide.BUY, bad))
        elif self.config.what == "modify":
            order = self.order_factory.limit(iid, OrderSide.BUY, qty, price, post_only=True)
            self.submit_order(order)
        elif self.config.what == "emulated":  # va al emulador, no al control de riesgo
            order = self.order_factory.limit(
                iid, OrderSide.BUY, qty, price, post_only=True,
                emulation_trigger=TriggerType.LAST_PRICE,
            )  # fmt: skip
            self.submit_order(order)
        else:
            orders = [
                self.order_factory.limit(iid, OrderSide.BUY, qty, price, post_only=True)
                for _ in range(2)
            ]
            self.submit_order_list(self.order_factory.create_list(orders))


def odd_run(tmp_path: Path, what: str) -> tuple[BacktestEngine, HyperliquidModule]:
    """Ejecuta OddOrders con `what` sobre un precio plano, y devuelve el motor sin soltar."""
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1)
    strategy = config.Strategy("test_margin:OddOrders", {"what": what})
    return engine_run(dataclasses.replace(cfg, strategy=strategy))


def test_the_wrapper_does_not_break_the_denials_of_the_risk_engine(tmp_path: Path) -> None:
    # Una orden que cabe de sobra pero trae más decimales que el lote: el envoltorio la deja
    # pasar y la deniega Nautilus, con su motivo, como antes de existir el envoltorio.
    engine, module = odd_run(tmp_path, "precision")
    try:
        (order,) = engine.cache.orders()
        assert order.status == OrderStatus.DENIED
        assert "precision" in order.last_event.reason
        assert module.margin_rejected == {} and module.margin_episodes == 0
        assert engine.kernel.risk_engine.command_count == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize("what, command", [("modify", "ModifyOrder"), ("list", "SubmitOrderList")])
def test_what_the_margin_check_does_not_cover_fails_the_run(
    tmp_path: Path, what: str, command: str
) -> None:
    # Una modificación o una lista de órdenes pasarían sin comprobar su margen: el run falla.
    with pytest.raises(NotImplementedError, match=f"margin of a {command}"):
        odd_run(tmp_path, what)


def test_without_the_wrapper_the_first_fill_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # El envoltorio es del bus de cada motor, no de la clase ni del proceso: tras un run que
    # denegó, otro motor montado sin él ya no deniega la misma orden de 3x, que llega al exchange
    # y se llena, como hacía Nautilus solo. Y ahí falla cerrado (M-4): el módulo no da por buena
    # ninguna orden que no haya entrado por su comprobación de margen, venga por donde venga.
    path = make_catalog(tmp_path, [10_000.0] * 3)
    cfg = with_orders(small(run_config(path, 1, 1), "cross"), "BUY 0.30000")
    assert runner.run(cfg).fills.empty
    monkeypatch.setattr(HyperliquidModule, "guard_orders", lambda module, risk: None)
    with pytest.raises(RuntimeError, match="was filled without going through the margin check"):
        runner.run(cfg)


def test_an_emulated_order_fails_the_run(tmp_path: Path) -> None:
    # M-4: una orden emulada no entra por el control de riesgo (Nautilus la manda al emulador,
    # que al soltarla va directo al motor de ejecución), así que su margen no se comprobaría. Con
    # barras nunca se suelta: se queda `EMULATED` y el run acababa `ok`. Ahora falla al acabar.
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), 1, 1)
    strategy = config.Strategy("test_margin:OddOrders", {"what": "emulated"})
    with pytest.raises(NotImplementedError, match="emulated orders"):
        runner.run(dataclasses.replace(cfg, strategy=strategy))
    engine, module = odd_run(tmp_path / "again", "emulated")
    try:
        (order,) = engine.cache.orders()
        assert order.status == OrderStatus.EMULATED
        assert module.guarded == set() and engine.kernel.risk_engine.command_count == 0
    finally:
        engine.dispose()


def test_only_market_orders_and_limits_gtc_or_ioc_are_supported() -> None:
    factory = OrderFactory(TraderId("T-1"), StrategyId("S-1"), TestClock())
    iid, qty, price = INST.id, Quantity.from_str("0.010"), Price.from_str("9000.0")
    assert runner.unsupported(factory.market(iid, OrderSide.BUY, qty)) is None
    assert runner.unsupported(factory.limit(iid, OrderSide.BUY, qty, price, post_only=True)) is None
    # Sin post-only, o IOC: si cruzan, entran como taker (tests/test_crossing_limits.py).
    assert runner.unsupported(factory.limit(iid, OrderSide.BUY, qty, price)) is None
    ioc = factory.limit(iid, OrderSide.BUY, qty, price, time_in_force=TimeInForce.IOC)
    assert runner.unsupported(ioc) is None
    # En Hyperliquid son dos `tif` distintos: una orden no puede ser las dos cosas.
    both = factory.limit(
        iid, OrderSide.BUY, qty, price, post_only=True, time_in_force=TimeInForce.IOC
    )
    assert runner.unsupported(both) == "LIMIT IOC with post-only"
    # Hyperliquid no tiene límites con caducidad, ni otra cosa que GTC para una que espera.
    expiring = factory.limit(
        iid, OrderSide.BUY, qty, price, post_only=True, time_in_force=TimeInForce.GTD,
        expire_time=pd.Timestamp("2030-01-01", tz="UTC").to_pydatetime(),
    )  # fmt: skip
    assert runner.unsupported(expiring) == "LIMIT with time in force GTD"
    day = factory.limit(
        iid, OrderSide.BUY, qty, price, post_only=True, time_in_force=TimeInForce.DAY
    )
    assert runner.unsupported(day) == "LIMIT with time in force DAY"
    # Los stops y los takes, y todo lo demás contra un run, en test_order_gate.py.
    emulated = factory.limit(
        iid, OrderSide.BUY, qty, price, post_only=True, emulation_trigger=TriggerType.LAST_PRICE
    )
    assert runner.unsupported(emulated) == "emulated orders"
    algo = factory.market(iid, OrderSide.BUY, qty, exec_algorithm_id=ExecAlgorithmId("TWAP"))
    assert runner.unsupported(algo) == "orders of an execution algorithm"


@pytest.mark.parametrize("margin_mode", ["cross", "isolated"])
def test_with_the_check_at_submission_off_the_invariant_stops_an_order_without_margin(
    tmp_path: Path, margin_mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # La red independiente de Au-1b (Auditoría: que ninguna entrada pase del apalancamiento). Con
    # la comprobación al enviar apagada, y nada más, la orden de 3x a 1x llega al exchange y se
    # llena; la para el invariante al llenarse, que no usa nada del envoltorio: mide el fill
    # contra la cuenta de Nautilus. El run falla en vez de dar un resultado.
    path = make_catalog(tmp_path, [10_000.0] * 4)
    cfg = with_orders(small(run_config(path, 1, 1), margin_mode), "BUY 0.30000")
    assert list(runner.run(cfg).tables["orders"].status) == ["DENIED"]
    monkeypatch.setattr(HyperliquidModule, "lacks_margin", lambda module, order: False)
    what = "initial margin" if margin_mode == "cross" else "isolated margin"
    with pytest.raises(RuntimeError, match=f"USDC of {what} and the account has"):
        runner.run(cfg)
    assert trials.read().events[-1]["phase"] == "simulate"  # un error, no un resultado


@pytest.mark.parametrize("margin_mode", ["cross", "isolated"])
def test_an_order_of_three_times_the_account_at_1x_is_denied_and_never_fills(
    tmp_path: Path, margin_mode: str
) -> None:
    # 1 000 USDC a 1x y una compra de 0,3 BTC a 10 000 (3 000 de nocional): antes se llenaba.
    path = make_catalog(tmp_path, [10_000.0] * 4)
    r = runner.run(with_orders(small(run_config(path, 1, 1), margin_mode), "BUY 0.30000"))
    assert r.fills.empty and r.trades.empty
    assert list(r.tables["orders"].status) == ["DENIED"]
    assert (r.equity.equity == 1_000.0).all() and (r.equity.position == 0).all()


@pytest.mark.parametrize("margin_mode", ["cross", "isolated"])
def test_a_hold_of_three_times_the_account_is_denied_and_stops_with_its_reason(
    tmp_path: Path, margin_mode: str
) -> None:
    # La Hold a exposure 3 con apalancamiento 1: su tamaño no se topa en silencio. La orden sale
    # entera (3 000 al precio con colchón), se deniega, y la estrategia se para con el motivo, sin
    # reintentar en cada barra (antes compraba 3x; con el rechazo y sin parar, lo intentaría 6
    # veces).
    path = make_catalog(tmp_path, [10_000.0] * 6)
    r = runner.run(small(run_config(path, leverage=1, exposure=3), margin_mode))
    (order,) = r.tables["orders"].itertuples()
    assert (order.status, order.quantity) == ("DENIED", 0.2985)  # 3 000 / 10 050
    assert r.fills.empty
    assert r.extra_metrics["strategy_stopped"]
    assert r.extra_metrics["strategy_stop_reason"] == f"order denied: {margin.REJECTED}"
    assert r.extra_metrics["strategy_stop_ts"] == (T0 + pd.Timedelta("1h")).isoformat()
    assert r.extra_metrics["orders_margin_rejected"] == 1
    assert order.reject_reason == margin.REJECTED
    assert (r.equity.equity == 1_000.0).all()


def test_the_audit_probe_no_longer_invents_a_margin(tmp_path: Path) -> None:
    # La sonda de la Auditoría (punto 1): 1 000 USDC a 1x en isolated y una posición de 3x en BTC
    # a 100 000. El simulador apuntaba 3 000 de margen aislado que la cuenta no tenía, ponía la
    # liquidación a unos 46 USD, y una caída del 34 % dejaba la cuenta en negativo con el run
    # "ok". Ahora la orden se deniega: sin posición, sin precio de liquidación y sin pérdida.
    closes = [100_000.0, 90_000.0, 66_000.0, 66_000.0]
    cfg = small(run_config(make_catalog(tmp_path, closes), leverage=1, exposure=3), "isolated")
    r = runner.run(cfg)
    assert r.liquidation is None and r.fills.empty
    assert r.equity.liq_price.isna().all() and (r.equity.isolated_margin == 0).all()
    assert r.equity.equity.min() == 1_000.0
    m = metrics.compute(r.equity, r.trades, r.funding, 1_000.0, 1, r.liquidation)
    assert m["exposure_max"] == 0


def test_in_isolated_a_second_buy_that_does_not_fit_is_denied(tmp_path: Path) -> None:
    # 10 000 USDC a 2x. Compra 0,6 BTC a 10 000 (3 000 de margen aislado). El precio sube a
    # 12 000 y pide 1,2 BTC más: 1,2 × 12 060 / 2 = 7 236. En isolated solo respaldan los ~7 000
    # que no están en la posición (lo que ella gana no cuenta): denegada. En cross la cuenta vale
    # ~11 197 y la posición usa 3 600: cabe. La tercera, de 1,1 BTC (6 633), cabe en los dos.
    path = make_catalog(tmp_path, [10_000.0, 12_000.0, 12_000.0, 12_000.0])
    plan = ("BUY 0.60000", "BUY 1.20000", "BUY 1.10000")
    isolated = orders_run(path, plan, leverage=2, margin_mode="isolated")
    assert list(isolated.tables["orders"].status) == ["FILLED", "DENIED", "FILLED"]
    assert list(isolated.fills.quantity) == [0.6, 1.1]
    cross = orders_run(path, plan[:2], leverage=2, margin_mode="cross")
    assert list(cross.tables["orders"].status) == ["FILLED", "FILLED"]


@pytest.mark.parametrize("margin_mode", ["cross", "isolated"])
def test_what_reduces_or_closes_is_never_denied(tmp_path: Path, margin_mode: str) -> None:
    # 0,99 BTC a 1x con 10 000; el precio cae a la mitad y a la cuenta no le queda margen libre
    # (ampliar 0,1 se deniega). Reducir a mercado, poner una límite que reduce y cerrar del todo
    # pasan siempre.
    closes = [10_000.0, 5_000.0, 5_000.0, 5_000.0, 5_000.0, 5_000.0]
    plan = ("BUY 0.99000", "BUY 0.10000", "SELL 0.50000", "SELL 0.20000 @ 5100", "SELL 0.49000")
    r = orders_run(make_catalog(tmp_path, closes), plan, leverage=1, margin_mode=margin_mode)
    orders = r.tables["orders"]
    assert list(orders.status) == ["FILLED", "DENIED", "FILLED", "ACCEPTED", "FILLED"]
    assert r.equity.position.iloc[-1] == 0


class CloseTwiceConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    bar_type: BarType
    entry: str = ""  # tras los cierres, una venta a mercado de esta cantidad ("" = ninguna)


class CloseTwice(Strategy):
    """Compra 2,985 BTC en la primera barra y, en la segunda, envía dos veces el cierre.

    Y, tras ellos, la venta de `entry` si se pide.
    """

    def on_start(self) -> None:
        self.subscribe_bars(self.config.bar_type)
        self.bars = 0

    def on_bar(self, bar: Bar) -> None:
        self.bars += 1
        iid = self.config.instrument_id
        if self.bars == 1:
            qty = Quantity.from_str("2.98500")
            self.submit_order(self.order_factory.market(iid, OrderSide.BUY, qty))
        elif self.bars == 2:
            self.close_all_positions(iid)
            self.close_all_positions(iid)
            if self.config.entry:
                qty = Quantity.from_str(self.config.entry)
                self.submit_order(self.order_factory.market(iid, OrderSide.SELL, qty))


@pytest.mark.parametrize("margin_mode", ["cross", "isolated"])
def test_a_reduce_only_order_is_never_denied_for_margin(tmp_path: Path, margin_mode: str) -> None:
    # M-1: 2,985 BTC a 3x con 10 000 USDC, casi todo el apalancamiento, y dos cierres seguidos
    # (reduce-only, como los envía `close_all_positions`). El primero agota la posición; el
    # segundo, visto como una orden cualquiera, abriría 2,985 al otro lado (9 999,75 de margen) y
    # no cabría en los 9 986,57 que quedan tras la comisión de entrada. Pero una reduce-only no
    # puede abrir, y Hyperliquid no la rechaza por margen: pasa, y es el exchange el que la
    # rechaza por no tener ya nada que reducir. Ni denegación ni aviso de margen.
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 4), 3, 1)
    r = runner.run(with_strategy(cfg, "test_margin:CloseTwice", margin_mode))
    orders = r.tables["orders"]
    assert list(orders.status) == ["FILLED", "FILLED", "REJECTED"]
    assert orders.reject_reason.isna().all()
    assert r.extra_metrics["orders_margin_rejected"] == 0
    assert "orders_margin_rejected" not in {w["code"] for w in r.warnings}
    assert list(r.fills.quantity) == [2.985, 2.985] and r.equity.position.iloc[-1] == 0


@pytest.mark.parametrize("margin_mode", ["cross", "isolated"])
def test_an_entry_behind_two_closes_is_checked_as_if_only_one_fills(
    tmp_path: Path, margin_mode: str
) -> None:
    # M-3 (revisor-b de la ronda 19), la sonda: tras los dos cierres, una venta de 2,975 BTC.
    # Abre contra la equity que deja el primer cierre (10 000 − 2 × 13,43 de comisión taker =
    # 9 973,13): pide 2,975 × 10 050 / 3 = 9 966,25 y cabe. Antes el segundo cierre contaba como
    # 2,985 que abrían, más otros 13,43 de comisión, y la venta se denegaba.
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 4), 3, 1)
    r = runner.run(with_strategy(cfg, "test_margin:CloseTwice", margin_mode, entry="2.97500"))
    orders = r.tables["orders"]
    assert list(orders.status) == ["FILLED", "FILLED", "REJECTED", "FILLED"]
    assert r.extra_metrics["orders_margin_rejected"] == 0
    assert r.equity.position.iloc[-2] == -2.975
    # Un poco más ya no cabe: lo que paga el primer cierre sigue contando.
    r = runner.run(with_strategy(cfg, "test_margin:CloseTwice", margin_mode, entry="2.97800"))
    assert list(r.tables["orders"].status) == ["FILLED", "FILLED", "REJECTED", "DENIED"]


class TurnAtOnceConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    bar_type: BarType
    exposure: float


class TurnAtOnce(Strategy):
    """Compra en la primera barra y, en la segunda, envía a la vez el cierre y la entrada en corto.

    La entrada, de `exposure` veces la equity de antes de pagar el cierre, al precio con colchón:
    lo que hacía la SmaCross antes de esperar a que el cierre se llenara. El precio no se mueve,
    así que la equity es el saldo.
    """

    def on_start(self) -> None:
        self.subscribe_bars(self.config.bar_type)
        self.bars = 0

    def on_bar(self, bar: Bar) -> None:
        self.bars += 1
        if self.bars > 2:
            return
        iid = self.config.instrument_id
        equity = self.portfolio.account(iid.venue).balance_total().as_double()
        price = margin.market_price(bar.close.as_double())
        qty = floor_qty(self.cache.instrument(iid), self.config.exposure * equity / price)
        if self.bars == 2:
            self.close_all_positions(iid)
        side = OrderSide.BUY if self.bars == 1 else OrderSide.SELL
        self.submit_order(self.order_factory.market(iid, side, qty))


@pytest.mark.parametrize("margin_mode", ["cross", "isolated"])
@pytest.mark.parametrize("leverage", [1, 3, 9, 20])
def test_an_entry_sent_together_with_the_close_is_denied_at_full_leverage(
    tmp_path: Path, margin_mode: str, leverage: int
) -> None:
    # I-1, la red del envoltorio (alfa): cierre y entrada al otro lado enviados a la vez con
    # exposure = leverage. La entrada pide toda la equity de antes del cierre, y el cierre, que se
    # llena antes, paga 6 pb de su nocional: Hyperliquid, que comprueba la segunda cuando la
    # primera ya pagó, la rechazaría. Antes pasaba el envoltorio y, desde 9x, el invariante
    # tumbaba el run; por debajo, se aceptaba lo que Hyperliquid no. Ahora se deniega a cualquier
    # apalancamiento, sin error: la cuenta queda plana.
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 4), leverage, 1, slippage_bps=1.5)
    cfg = with_strategy(cfg, "test_margin:TurnAtOnce", margin_mode, exposure=float(leverage))
    r = runner.run(cfg)
    orders = r.tables["orders"]
    assert list(orders.side) == ["BUY", "SELL", "SELL"]
    assert list(orders.status) == ["FILLED", "FILLED", "DENIED"]
    assert orders.reject_reason.iloc[2] == margin.REJECTED
    assert r.extra_metrics["orders_margin_rejected"] == 1
    assert len(r.fills) == 2 and r.equity.position.iloc[-1] == 0


@pytest.mark.parametrize("margin_mode", ["cross", "isolated"])
@pytest.mark.parametrize("leverage", [1, 3, 9, 20])
def test_the_sma_cross_turns_around_at_full_leverage(
    tmp_path: Path, margin_mode: str, leverage: int
) -> None:
    # El giro de la sma_cross con exposure = leverage y los costes por defecto (I-1): envía el
    # cierre y, cuando se ha llenado, la entrada, con el saldo que queda tras pagarlo. Cabe a
    # cualquier apalancamiento: ninguna orden se deniega, el run no falla y la estrategia no se
    # para. (Enviadas a la vez, la entrada se denegaba o, desde 9x, el run fallaba.)
    cfg = run_config(make_catalog(tmp_path, RIPPLES), leverage, 1, slippage_bps=1.5)
    cfg = with_strategy(cfg, SMA, margin_mode, fast=2, slow=3, exposure=float(leverage))
    r = runner.run(cfg)
    assert set(r.tables["orders"].status) == {"FILLED"}
    assert not r.extra_metrics["strategy_stopped"] and r.liquidation is None
    assert r.extra_metrics["orders_margin_rejected"] == 0
    assert list(r.trades.side) == ["long", "short", "long", "short"]
    # La entrada sale en el mismo instante que el cierre y se llena al mismo precio.
    turn = r.trades.opened.iloc[1]
    assert r.trades.closed_at.iloc[0] == turn
    closing, entry = r.fills[r.fills.ts_event == turn].itertuples()
    assert (closing.order_side, entry.order_side) == ("SELL", "SELL")
    assert closing.price == entry.price == r.equity.price[r.equity.ts == turn].item()
    # Su tamaño, con el saldo de después de pagar el cierre (el de la curva en ese instante, más
    # lo que costó la propia entrada), no con la equity de antes.
    after_close = r.equity.balance[r.equity.ts == turn].item() + entry.commission + entry.slippage
    lots = leverage * after_close / margin.market_price(entry.price) / 0.00001
    assert entry.quantity == pytest.approx(int(lots) * 0.00001, abs=1e-9)
    before_close = after_close + closing.commission + closing.slippage
    assert entry.quantity < leverage * before_close / margin.market_price(entry.price) - 0.0004


@pytest.mark.parametrize("margin_mode", ["cross", "isolated"])
@pytest.mark.parametrize("leverage", [1, 3, 9, 20])
def test_a_turn_whose_close_fills_in_parts_enters_once_after_the_last_fill(
    tmp_path: Path, margin_mode: str, leverage: int
) -> None:
    # El mismo giro, con tan poco volumen que cada orden a mercado se parte en dos fills (0,025
    # BTC al cierre y el resto un tick peor). La entrada no sale con el primer fill del cierre:
    # sale una sola, tras el último, y con el saldo de después (M-1 del revisor de la ronda 19).
    # Depende de que `PositionClosed` solo llegue con el último fill (docs/nautilus-2.md).
    catalog = make_catalog(tmp_path, RIPPLES, volume=0.1)
    cfg = run_config(catalog, leverage, 1, slippage_bps=1.5)
    cfg = with_strategy(cfg, SMA, margin_mode, fast=2, slow=3, exposure=float(leverage))
    r = runner.run(cfg)
    assert set(r.tables["orders"].status) == {"FILLED"}
    assert not r.extra_metrics["strategy_stopped"] and r.liquidation is None
    assert r.extra_metrics["orders_margin_rejected"] == 0
    assert list(r.trades.side) == ["long", "short", "long", "short"]
    turn = r.trades.opened.iloc[1]
    assert r.trades.closed_at.iloc[0] == turn
    # Dos órdenes en ese instante, el cierre y una sola entrada, y cuatro fills: los dos del
    # cierre y, después, los dos de la entrada.
    orders = r.tables["orders"]
    closing, entry = orders[orders.submitted == turn].itertuples()
    fills = r.fills[r.fills.ts_event == turn].sort_values("seq")
    ids = [closing.client_order_id] * 2 + [entry.client_order_id] * 2
    assert list(fills.client_order_id) == ids
    assert list(fills.order_side) == ["SELL"] * 4
    assert closing.filled_qty == pytest.approx(r.trades.quantity.iloc[0])  # el cierre, entero
    # El tamaño de la entrada, con el saldo de después de pagar el cierre entero (el de la curva
    # en ese instante, más lo que costó la propia entrada), no con el de después del primer fill.
    paid = fills.commission + fills.slippage
    after_close = r.equity.balance[r.equity.ts == turn].item() + paid.iloc[2:].sum()
    price = r.equity.price[r.equity.ts == turn].item()
    lots = leverage * after_close / margin.market_price(price) / 0.00001
    assert entry.quantity == pytest.approx(int(lots) * 0.00001, abs=1e-9)
    assert fills.quantity.iloc[2:].sum() == pytest.approx(entry.quantity)
    # Con el saldo de tras el primer fill (sin pagar el segundo, el grande) saldría mayor.
    early = after_close + paid.iloc[1]
    assert entry.quantity < leverage * early / margin.market_price(price) - 0.0004


def test_a_sma_cross_whose_closing_order_does_not_flatten_stops_and_never_enters_late() -> None:
    # El giro espera al cierre. Si en la barra siguiente sigue pendiente (el cierre no dejó plana
    # la posición: en live, una orden cortada), la estrategia se para con su motivo; no entra
    # tarde con el precio de una barra vieja ni vuelve a cerrar. Y una denegación o una parada
    # olvidan el giro: el fill del cierre, si llegara después, ya no dispara ninguna entrada.
    at = (T0 + pd.Timedelta("3h")).value
    strategy = unit_strategy(SMA)
    strategy.turn = (OrderSide.SELL, 10_000.0)
    strategy.on_bar(SimpleNamespace(ts_init=at))
    assert strategy.report_metrics() == {
        "strategy_stopped": True,
        "strategy_stop_reason": "close not filled",
        "strategy_stop_ts": "2026-01-01T03:00:00+00:00",
    }
    assert "close not filled" in metric_help.STOP_REASONS
    strategy.on_position_closed(SimpleNamespace())  # sin giro: no entra (sin motor, fallaría)
    assert strategy.turn is None

    denied = unit_strategy(SMA)
    denied.turn = (OrderSide.BUY, 10_000.0)
    denied.on_order_denied(SimpleNamespace(ts_event=at, reason=margin.REJECTED))
    assert denied.turn is None
    denied.on_position_closed(SimpleNamespace())
    # Parada en el instante 0: sigue teniendo fecha.
    epoch = unit_strategy(SMA)
    epoch.on_order_denied(SimpleNamespace(ts_event=0, reason="x"))
    assert epoch.report_metrics()["strategy_stop_ts"] == "1970-01-01T00:00:00+00:00"


def test_a_denied_sma_cross_stops_with_its_reason(tmp_path: Path) -> None:
    # exposure 3 a 1x: la primera entrada se deniega y la estrategia se para, sin más órdenes.
    cfg = run_config(make_catalog(tmp_path, WAVES), 1, 1)
    r = runner.run(with_strategy(cfg, SMA, "isolated", fast=2, slow=3, exposure=3.0))
    assert list(r.tables["orders"].status) == ["DENIED"]
    assert r.extra_metrics["strategy_stop_reason"] == f"order denied: {margin.REJECTED}"
    assert r.fills.empty


GRID = "cayiforge.strategies.grid_neutral:GridNeutral"


def grid_over_budget(tmp_path: Path, margin_mode: str) -> runner.Result:
    """Ejecuta un GridNeutral de 9 000 a 10 000 en 5 niveles, a 3x, que pide el triple de la cuenta.

    Con `budget` 30 000 sobre 10 000 USDC, cada nivel son 1,89473 BTC (~6 000 de margen): cabe una
    orden y la segunda ya no. El precio arranca arriba del rango: las cuatro son compras.
    """
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 4), 3, 1)
    return runner.run(
        with_strategy(
            cfg, GRID, margin_mode, lower=9_000.0, upper=10_000.0, levels=5, budget=30_000.0,
            leverage=3.0,
        )
    )  # fmt: skip


@pytest.mark.parametrize("margin_mode", ["cross", "isolated"])
def test_a_grid_that_asks_for_more_than_the_account_is_denied_and_stops(
    tmp_path: Path, margin_mode: str
) -> None:
    # Las límites del grid pasan por la misma comprobación, contando las que ya esperan: la
    # primera compra cabe, la segunda se deniega, y el grid se para (cancela la primera), como ya
    # hacía ante cualquier denegación. Parado, no envía las dos que le faltaban por montar.
    r = grid_over_budget(tmp_path, margin_mode)
    assert list(r.tables["orders"].status) == ["CANCELED", "DENIED"]
    assert r.fills.empty
    assert r.extra_metrics["grid_stop_reason"] == f"order denied: {margin.REJECTED}"
    assert r.extra_metrics["orders_margin_rejected"] == 1


@pytest.mark.parametrize("margin_mode", ["cross", "isolated"])
def test_a_stopped_grid_sends_no_more_orders(tmp_path: Path, margin_mode: str) -> None:
    # I-2. El mismo grid con el precio en 9 750: debajo quedan tres compras y encima, la venta
    # de 10 000. La segunda compra se deniega y el grid se para a medio montar. Antes seguía
    # enviando lo que faltaba: la tercera compra, denegada también, y la venta, que cabía, se
    # quedaba en el libro de un grid parado, se llenaba dos barras después (10 050) y dejaba un
    # corto de 1,89473 BTC sin gestionar hasta el final. Un grid parado no envía más órdenes.
    closes = [9_750.0, 9_750.0, 10_050.0, 10_050.0, 10_050.0, 10_050.0]
    cfg = run_config(make_catalog(tmp_path, closes), 3, 1)
    r = runner.run(
        with_strategy(
            cfg, GRID, margin_mode, lower=9_000.0, upper=10_000.0, levels=5, budget=30_000.0,
            leverage=3.0,
        )
    )  # fmt: skip
    orders = r.tables["orders"]
    assert list(orders.status) == ["CANCELED", "DENIED"]
    assert list(orders.price) == [9_000.0, 9_250.0]
    assert r.fills.empty
    assert (r.equity.position == 0).all() and (r.equity.equity == 10_000.0).all()
    assert r.extra_metrics["grid_stop_ts"] == (T0 + pd.Timedelta("1h")).isoformat()
    assert r.extra_metrics["orders_margin_rejected"] == 1


def test_a_grid_stopped_inside_a_bar_closes_what_filled_after_its_closing_order(
    tmp_path: Path,
) -> None:
    # La parada a mitad de barra (la sonda del revisor): 6 niveles de 8 750 a 10 000 en cross a
    # 3x, con 15 400 de presupuesto sobre 10 000. La 4.ª barra sube a 9 510 (se llena la venta de
    # 9 500, y la compra con que el grid responde ya no cabe: denegada, el grid se para y envía
    # su cierre, de los 0,82133 BTC que tiene) y luego cae a 8 700: las compras de 9 000 y 8 750,
    # que ya esperaban, se llenan antes de que la cancelación llegue al exchange. El cierre deja
    # 1,64266 BTC, que antes quedaban sin gestionar hasta el final de los datos. Ahora el grid los
    # cierra en la barra siguiente, cuando ya no le queda ninguna orden viva.
    rows = [(9_750, 9_750, 9_750, 9_750), (9_750, 9_750, 9_490, 9_490),
            (9_490, 9_490, 9_240, 9_240), (9_240, 9_510, 8_700, 8_700),
            (8_700, 8_700, 8_700, 8_700), (8_700, 8_700, 8_650, 8_650),
            (8_650, 8_650, 8_600, 8_600), (8_600, 8_600, 8_600, 8_600)]  # fmt: skip
    cfg = run_config(ohlc_catalog(tmp_path, rows), 3, 1)
    r = runner.run(
        with_strategy(
            cfg, GRID, "cross", lower=8_750.0, upper=10_000.0, levels=6, budget=15_400.0,
            leverage=3.0, stop_k=3.0,
        )
    )  # fmt: skip
    stop = T0 + pd.Timedelta("4h")
    assert r.extra_metrics["grid_stop_ts"] == stop.isoformat()
    assert r.extra_metrics["grid_stop_reason"] == f"order denied: {margin.REJECTED}"
    position = r.equity.set_index("ts").position
    assert position[stop] == 1.64266  # lo que llenaron las compras de 9 000 y 8 750 tras el cierre
    assert (position[position.index > stop] == 0).all()
    closes = r.fills[r.fills.order_type == "MARKET"]
    assert list(closes.ts_event) == [stop, stop + pd.Timedelta("1h")]
    assert list(closes.quantity) == [0.82133, 1.64266]
    assert not r.tables["orders"].status.isin(["ACCEPTED", "SUBMITTED"]).any()


FALL = [10_000.0, 9_500.0, 8_900.0, 8_900.0]  # atraviesa una compra que espera en 9 000


EVENTS: list[str] = []


class RecordedConfig(OrdersConfig, frozen=True):
    """La de `Orders`."""


class Recorded(Orders):
    """`Orders`, que además apunta en EVENTS los fills, las cancelaciones y los cambios de posición.

    Con el estado de la orden al recibir cada evento, o la posición.
    """

    def on_event(self, event: Event) -> None:
        if isinstance(event, OrderFilled | OrderCanceled):
            order = self.cache.order(event.client_order_id)
            EVENTS.append(f"{type(event).__name__} {order.status.name} {order.filled_qty}")
        elif isinstance(event, PositionEvent):
            EVENTS.append(f"{type(event).__name__} {event.signed_qty}")


def recorded_run(
    path: str, plan: tuple[str, ...], leverage: float, margin_mode: str
) -> runner.Result:
    """Ejecuta `Recorded` con `plan`, como `orders_run`, con EVENTS vacía al empezar."""
    EVENTS.clear()
    cfg = run_config(path, leverage, 1)
    return runner.run(
        dataclasses.replace(
            cfg,
            account=dataclasses.replace(cfg.account, margin_mode=margin_mode),
            strategy=config.Strategy("test_margin:Recorded", {"orders": plan}),
        )
    )


def test_in_cross_a_limit_that_no_longer_fits_fills_what_fits_and_the_rest_is_canceled(
    tmp_path: Path,
) -> None:
    # marginCanceled (Cayi, P2 = b, opción 1). 10 000 USDC a 3x en cross: compra 2 BTC a mercado y
    # deja una límite de 0,9 a 9 000, que al enviarla cabe (20 100 + 8 100 entre 3). El precio
    # cae: cuando la límite va a llenarse, la cuenta vale 7 991 y respalda 7 991 × 3 / 9 000 =
    # 2,66366 BTC. Se llenan 0,66366 (maker, al precio límite) y se cancela el resto, 0,23634,
    # como en Hyperliquid. La estrategia ve antes el fill parcial y después la cancelación, que
    # el simulador envía al oír el cambio de posición del fill, antes que ella: le llega antes que
    # el PositionChanged (en live, después).
    plan = ("BUY 2.00000;BUY 0.90000 @ 9000",)
    r = recorded_run(make_catalog(tmp_path, FALL), plan, leverage=3, margin_mode="cross")
    assert EVENTS[-3:] == [
        "OrderFilled PARTIALLY_FILLED 0.66366",
        "OrderCanceled CANCELED 0.66366",
        "PositionChanged 2.66366",
    ]
    (fill,) = r.fills[r.fills.order_type == "LIMIT"].itertuples()
    assert (fill.price, fill.quantity, fill.liquidity_side) == (9_000.0, 0.66366, "MAKER")
    limit = r.tables["orders"].iloc[-1]
    assert (limit.status, limit.quantity, limit.filled_qty) == ("CANCELED", 0.9, 0.66366)
    assert limit.margin_canceled == pytest.approx(0.23634)
    assert r.equity.position.iloc[-1] == 2.66366
    assert r.extra_metrics["orders_margin_canceled"] == 1
    assert r.extra_metrics["orders_margin_rejected"] == 0
    (warning,) = [w for w in r.warnings if w["code"] == "orders_margin_canceled"]
    assert warning["text"].startswith("1 limit order no longer fit in the margin")
    # Lo que se guarda: la cifra, el aviso y, por orden, lo cancelado.
    m = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, 3, r.liquidation)
    run_dir = store.save(tmp_path / "runs", r, m | r.extra_metrics)
    saved = pd.read_parquet(run_dir / "orders.parquet")
    pd.testing.assert_series_equal(saved.margin_canceled, r.tables["orders"].margin_canceled)
    assert json.loads((run_dir / "metrics.json").read_text())["orders_margin_canceled"] == 1
    assert warning in json.loads((run_dir / "run.json").read_text())["warnings"]
    assert "orders_margin_canceled" in metric_help.METRICS
    assert metric_help.WARNINGS["orders_margin_canceled"].label == "Orders canceled for margin"


def test_a_limit_of_which_nothing_fits_is_canceled_whole(tmp_path: Path) -> None:
    # Con 2,6 BTC a mercado, la límite de 0,3 a 9 000 cabe al enviarla (8 710 + 900 entre 3, de
    # 9 988), pero al llenarse la cuenta vale 7 388 y respalda 2,46 BTC: no cabe nada. Se cancela
    # entera, sin fill. Nautilus registra entonces "Cannot fill order: no fills from book" en la
    # consola (docs/backtest.md): es esto, no un fallo.
    plan = ("BUY 2.60000;BUY 0.30000 @ 9000",)
    r = recorded_run(make_catalog(tmp_path, FALL), plan, leverage=3, margin_mode="cross")
    assert EVENTS[-1] == "OrderCanceled CANCELED 0.00000"
    assert list(r.fills.order_type) == ["MARKET"]
    limit = r.tables["orders"].iloc[-1]
    assert (limit.status, limit.filled_qty, limit.margin_canceled) == ("CANCELED", 0.0, 0.3)
    assert r.extra_metrics["orders_margin_canceled"] == 1


def test_a_reduce_only_limit_larger_than_the_position_fills_what_it_reduces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    without_the_cap(monkeypatch)
    # M-1 del revisor de la 19b, su sonda. A 1x en cross, un largo de 0,95 a 10 000 y una venta
    # reduce-only post-only de 5 a 10 500. Al subir el precio a 10 600 se atraviesa: Nautilus la
    # recorta a la posición, y el run acaba plano. Antes, `margin.fitting` contaba el exceso como
    # apertura (sin sitio a 1x), pedía un parcial y `cancel_rest` encontraba la orden ya llena y
    # tumbaba el run. Una reduce-only nunca se cancela por margen.
    closes = [10_000.0, 10_000.0, 10_600.0, 10_600.0, 10_600.0]
    plan = ("BUY 0.95000;SELLRO 5.00000 @ 10500",)
    r = orders_run(make_catalog(tmp_path, closes), plan, leverage=1, margin_mode="cross")
    limit = r.tables["orders"].iloc[-1]
    assert (limit.status, limit.filled_qty) == ("FILLED", 0.95)
    assert pd.isna(limit.margin_canceled)
    (fill,) = r.fills[r.fills.order_type == "LIMIT"].itertuples()
    assert (fill.price, fill.quantity) == (10_500.0, 0.95)
    assert r.equity.position.iloc[-1] == 0
    assert r.extra_metrics["orders_margin_canceled"] == 0
    assert r.liquidation is None  # el run acaba "ok"


def test_two_limits_crossed_once_the_account_is_full(tmp_path: Path) -> None:
    # 2 BTC a mercado a 3x en cross y cuatro compras de 0,25 a 9 500, 9 300, 9 100 y 8 900. Las dos
    # primeras se llenan enteras, cada una en su vela. La última vela atraviesa a la vez las otras
    # dos: cada una se mira con la cuenta que dejó la anterior. De la de 9 100 caben 0,15064 y se
    # cancela el resto; de la de 8 900, ya nada. Ninguna queda saltada.
    plan = (
        "BUY 2.00000;BUY 0.25000 @ 9500;BUY 0.25000 @ 9300;BUY 0.25000 @ 9100;BUY 0.25000 @ 8900",
    )
    rows = [(10_000, 10_000, 10_000, 10_000), (10_000, 10_000, 9_400, 9_400),
            (9_400, 9_400, 9_200, 9_200), (9_200, 9_200, 8_800, 8_800),
            (8_800, 8_800, 8_800, 8_800), (8_800, 8_800, 8_700, 8_700)]  # fmt: skip
    r = orders_run(ohlc_catalog(tmp_path, rows), plan, leverage=3, margin_mode="cross")
    orders = r.tables["orders"].set_index("price")
    statuses = list(orders.status[[9_500.0, 9_300.0, 9_100.0, 8_900.0]])
    assert statuses == ["FILLED", "FILLED", "CANCELED", "CANCELED"]
    assert orders.filled_qty[9_100.0] == 0.15064 and orders.filled_qty[8_900.0] == 0.0
    assert r.extra_metrics["orders_margin_canceled"] == 2
    assert r.extra_metrics["limits_skipped"] == 0
    assert r.equity.position.iloc[-1] == 2.65064


def test_in_isolated_a_limit_that_turns_the_position_fills_what_fits(tmp_path: Path) -> None:
    # La sonda del corrector de la ronda 19. A 1x con 10 000: compra 0,5 a 10 000; en la barra
    # siguiente, dos ventas a 11 000 (0,5, que reduce, y 0,9, que da la vuelta). El precio cae a
    # 8 000 y el largo se cierra a mercado; sube a 11 100 y las dos ventas, que ya abren, se
    # tocan. La de 0,5 cabe; de la de 0,9 caben 0,31781. Antes el run fallaba ("left 15397.69
    # USDC of isolated margin and the account has 8993.64").
    closes = [10_000.0, 10_000.0, 8_000.0, 8_000.0, 9_500.0, 11_100.0, 11_100.0, 11_100.0]
    plan = ("BUY 0.50000", "SELL 0.50000 @ 11000;SELL 0.90000 @ 11000", "SELL 0.50000")
    r = recorded_run(make_catalog(tmp_path, closes), plan, leverage=1, margin_mode="isolated")
    assert EVENTS[-3:] == [
        "OrderFilled PARTIALLY_FILLED 0.31781",
        "OrderCanceled CANCELED 0.31781",
        "PositionChanged -0.81781",
    ]
    assert r.tables["orders"].margin_canceled.dropna().tolist() == pytest.approx([0.58219])
    assert r.equity.position.iloc[-1] == -0.81781
    assert (r.equity.isolated_margin <= r.equity.balance).all()


@pytest.mark.parametrize(
    ("leverage", "held", "extra"), [(1, 0.16428, 0.00001), (10, 9.5, 0.0285), (40, 38.0, 0.38)]
)
def test_a_turn_that_leaves_little_on_the_other_side_lives_and_creates_no_money(
    tmp_path: Path, leverage: float, held: float, extra: float
) -> None:
    # Revisor de la 3e, M1. A mercado y a 10 000: compra `held` y lo vende todo y un poco más. Con
    # todos los costes a cargo de lo nuevo, su margen nacía negativo (−135,28 a 40x), se liquidaba y
    # la liquidación devolvía ese dinero.
    plan = (f"BUY {held:.5f}", f"SELL {held + extra:.5f}")
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 5), leverage, 1, slippage_bps=1.5)
    cfg = with_orders(cfg, *plan)
    account = dataclasses.replace(cfg.account, margin_mode="isolated")
    r = runner.run(dataclasses.replace(cfg, account=account))
    rate = FEE + 0.00015
    row = r.equity.iloc[-1]
    assert r.liquidation is None and row.position == -extra
    assert row.isolated_margin == pytest.approx(extra * 10_000 / leverage)
    assert row.equity == pytest.approx(10_000 - (2 * held + extra) * 10_000 * rate)


def test_the_invariant_still_stops_a_fill_that_does_not_fit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # La red: si el recorte al llenarse no estuviera (la límite, entera), el invariante para el
    # run, ahora diciendo que es un fallo del simulador.
    def whole(module: HyperliquidModule, order: NautilusOrder) -> OrderBook:
        return venue.limit_book(module.instrument, order, order.leaves_qty)

    monkeypatch.setattr(HyperliquidModule, "fill_book", whole)
    plan = ("BUY 2.00000;BUY 0.90000 @ 9000",)
    with pytest.raises(RuntimeError, match="should have filled only what fit") as error:
        orders_run(make_catalog(tmp_path, FALL), plan, leverage=3, margin_mode="cross")
    assert "left 8700.00 USDC of initial margin and the account has 7991.00" in str(error.value)


def test_in_isolated_the_same_fill_fits_because_losses_do_not_touch_what_is_free(
    tmp_path: Path,
) -> None:
    # En isolated la misma límite se llena: lo libre es el saldo fuera del margen aislado, y lo
    # que la posición pierde sin realizar no lo toca. El margen aislado nunca pasa del saldo.
    plan = ("BUY 2.00000;BUY 0.90000 @ 9000",)
    r = orders_run(make_catalog(tmp_path, FALL), plan, leverage=3, margin_mode="isolated")
    assert list(r.fills.quantity) == [2.0, 0.9]
    assert (r.equity.isolated_margin <= r.equity.balance).all()
    assert r.equity.isolated_margin.iloc[-1] == pytest.approx(
        (20_000 + 8_100) / 3 - 20_000 * FEE - 8_100 * 0.00015
    )


def test_an_isolated_floor_the_balance_cannot_pay_fails_the_run(tmp_path: Path) -> None:
    # El margen añadido a mano (`isolated_margin` de la config) no entra en la comprobación al
    # enviar. Con un mínimo de 9 500 y el saldo en ~8 990 tras una pérdida, abrir otra posición
    # apuntaría más margen aislado del que hay: el run falla en vez de inventárselo.
    cfg = run_config(make_catalog(tmp_path, [10_000.0, 9_000.0, 9_000.0, 9_000.0]), 2, 1)
    cfg = with_orders(cfg, "BUY 1.00000", "SELL 1.00000", "BUY 0.50000")
    account = dataclasses.replace(cfg.account, margin_mode="isolated", isolated_margin=9_500.0)
    with pytest.raises(RuntimeError, match="USDC of isolated margin and the account has 89"):
        runner.run(dataclasses.replace(cfg, account=account))


def test_a_margin_rejection_shows_in_the_run_and_in_what_is_saved(tmp_path: Path) -> None:
    # Cómo se ve: `orders_margin_rejected` cuenta episodios (dos órdenes denegadas seguidas son
    # uno; tras una aceptada, otro), el aviso va a run.json con su código y el motivo de
    # Hyperliquid queda en cada orden, también en el parquet guardado.
    path = make_catalog(tmp_path / "catalog", [10_000.0] * 6)
    plan = ("BUY 0.30000", "BUY 0.30000", "BUY 0.05000", "BUY 0.30000")
    r = runner.run(with_orders(small(run_config(path, 1, 1), "isolated"), *plan))
    orders = r.tables["orders"]
    assert list(orders.status) == ["DENIED", "DENIED", "FILLED", "DENIED"]
    assert list(orders.reject_reason.isna()) == [False, False, True, False]
    assert set(orders.reject_reason.dropna()) == {margin.REJECTED}
    assert r.extra_metrics["orders_margin_rejected"] == 2
    (warning,) = [w for w in r.warnings if w["code"] == "orders_margin_rejected"]
    assert warning["text"].startswith("orders rejected for insufficient margin 2 times")
    m = metrics.compute(r.equity, r.trades, r.funding, 1_000.0, 1, r.liquidation)
    run_dir = store.save(tmp_path / "runs", r, m | r.extra_metrics)
    saved = pd.read_parquet(run_dir / "orders.parquet")
    pd.testing.assert_series_equal(saved.reject_reason, orders.reject_reason)
    assert json.loads((run_dir / "metrics.json").read_text())["orders_margin_rejected"] == 2
    assert warning in json.loads((run_dir / "run.json").read_text())["warnings"]
    assert "orders_margin_rejected" in metric_help.METRICS
    assert metric_help.WARNINGS["orders_margin_rejected"].label == "Orders rejected for margin"


STEP = 2_000 / 19
# El grid por defecto que baja por su rango (revisor-b de la ronda 19): arranca en 11 050, encima
# de sus 20 niveles de 9 000 a 11 000 (19 compras), y baja cruzando un nivel por vela hasta 8 947.
DOWN = [11_050.0] + [round(11_000 - STEP * (k + 0.5), 1) for k in range(20)]
GRID_PATHS = {
    # Sigue cayendo: dos velas quieto y sale del rango (el stop, a 8 894,7).
    "fall": [*DOWN, 8_947.4, 8_947.4, 8_880.0, 8_880.0, 8_880.0],
    # Rebota: vuelve a subir nivel a nivel hasta 9 579.
    "rebound": [*DOWN, 8_947.4, *(round(9_000 + STEP * (k + 0.5), 1) for k in range(6))],
}


@pytest.mark.parametrize(
    "path, margin_mode, leverage, canceled, filled, stop",
    [
        # En cross, la cuenta que pierde ya no respalda los últimos niveles al llenarse: a 2x, de
        # la compra de 9 000 caben 0,02162 BTC; a 3x y 5x, de las últimas, nada. Antes el run
        # fallaba (2x: "left 8550.00 USDC of initial margin and the account has 8197.31").
        ("fall", "cross", 2, [(9_000.0, 0.02162)], 20, "out of range"),
        ("fall", "cross", 3, [(9_000.0, 0.0), (9_105.3, 0.0)], 18, "out of range"),
        (
            "fall",
            "cross",
            5,
            [(9_000.0, 0.0), (9_105.3, 0.0), (9_210.5, 0.0), (9_315.8, 0.0)],
            16,
            "out of range",
        ),
        # Al rebotar vuelve a poner el nivel cancelado, que no cabe: denegado, y el grid se para.
        ("rebound", "cross", 2, [(9_000.0, 0.02162)], 20, f"order denied: {margin.REJECTED}"),
        (
            "rebound",
            "cross",
            3,
            [(9_000.0, 0.0), (9_105.3, 0.0)],
            18,
            f"order denied: {margin.REJECTED}",
        ),
        # En isolated, lo que la posición pierde no toca lo libre: todo cabe, como antes.
        ("fall", "isolated", 5, [], 20, "out of range"),
        ("rebound", "isolated", 3, [], 25, None),
    ],
)
def test_the_default_grid_down_its_range_ends_in_cross_and_in_isolated(
    tmp_path: Path,
    path: str,
    margin_mode: str,
    leverage: int,
    canceled: list[tuple[float, float]],
    filled: int,
    stop: str | None,
) -> None:
    cfg = run_config(make_catalog(tmp_path, GRID_PATHS[path]), leverage, 1)
    params = {"lower": 9_000.0, "upper": 11_000.0, "levels": 20}
    r = runner.run(with_strategy(cfg, GRID, margin_mode, **params))
    orders = r.tables["orders"]
    cut = orders[orders.margin_canceled.notna()].sort_values("price")
    assert list(zip(cut.price, cut.filled_qty, strict=True)) == canceled
    assert r.extra_metrics["orders_margin_canceled"] == len(canceled)
    assert len(r.fills) == filled and r.liquidation is None
    assert r.extra_metrics["grid_stop_reason"] == stop
    assert r.extra_metrics["limits_skipped"] == 0
    assert r.equity.position.iloc[-1] == 0 or stop is None


def test_a_run_without_rejections_says_zero_and_warns_of_nothing(tmp_path: Path) -> None:
    r = runner.run(run_config(make_catalog(tmp_path, [10_000.0] * 4), leverage=1, exposure=1))
    assert r.extra_metrics["orders_margin_rejected"] == 0
    reasons = r.tables["orders"].reject_reason
    assert reasons.isna().all() and reasons.dtype == "str"  # de texto aunque no haya ninguno
    assert "orders_margin_rejected" not in {w["code"] for w in r.warnings}


def demo(name: str, catalog: Path) -> config.RunConfig:
    """Carga una config de configs/demo/ con sus parámetros resueltos, sin leer datos.

    Las que fijan `lower` y `upper` no leen el catálogo para resolverse: vale uno vacío.
    """
    cfg = config.load(Path(__file__).resolve().parents[1] / "configs" / "demo" / name)
    cfg = dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, catalog=str(catalog)))
    return runner.resolve_strategy(cfg, ParquetDataCatalog(str(catalog)))


def test_a_grid_that_would_be_liquidated_before_its_stop_warns(tmp_path: Path) -> None:
    # Au-5b, con los parámetros de panel-demo-market (3 niveles a 40x en isolated): con las dos
    # compras llenas, 0,27054 BTC a 98 218 de media con 664,30 de margen aislado, la liquidación
    # cae en (26 571,9 − 664,3) / (0,27054 × 0,9875) ≈ 96 975, por encima del cierre en que
    # pararía su stop (97 868 − 2 × 700 = 96 468). Las ventas, al otro lado, igual.
    found = runner.full_grid_warnings(demo("panel_demo_market.toml", tmp_path))
    assert [w["code"] for w in found] == ["grid_liquidation_before_stop"] * 2
    # Es una cota y lo dice: esa demo arranca en medio y solo tiene una compra debajo.
    assert found[0]["text"] == (
        "with every buy of the grid filled (at most: 2 levels) it would be liquidated at about "
        "96,975, before its stop at 96,468"
    )
    assert found[1]["text"].startswith(
        "with every sell of the grid filled (at most: 2 levels) it would be liquidated"
    )
    assert "grid_liquidation_before_stop" in metric_help.WARNINGS


def test_validate_warns_about_it_without_running_anything(tmp_path: Path) -> None:
    cfg = config.load(Path(__file__).resolve().parents[1] / "configs/demo/panel_demo_market.toml")
    cfg = dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, catalog=str(tmp_path)))
    with pytest.warns(UserWarning) as caught:
        runner.validate(cfg)
    texts = [str(w.message) for w in caught]
    assert len(texts) == 2 and texts[0].startswith(
        "panel-demo-market: with every buy of the grid filled (at most: 2 levels) it would be "
        "liquidated at about 96,975"
    )
    assert trials.read().events == []  # ni una prueba apuntada


def test_the_full_grid_warning_goes_with_the_run_and_is_computed_before_simulating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Un grid de 3 niveles a 40x en isolated: con sus dos compras llenas (10 000 y 9 900) se
    # liquidaría en 9 950 × 0,975 / 0,9875 ≈ 9 824, antes de su stop en 9 800. El run lo lleva en
    # sus avisos, delante de los de la ejecución.
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 3), 40, 1)
    cfg = with_strategy(cfg, GRID, "isolated", lower=9_900.0, upper=10_100.0, levels=3)
    r = runner.run(cfg)
    assert [w["code"] for w in r.warnings][:2] == ["grid_liquidation_before_stop"] * 2
    assert "at about 9,824, before its stop at 9,800" in r.warnings[0]["text"]

    # M-3: se calcula al preparar. Si fallara (otra rejilla que no cumpla su contrato), el run
    # falla antes de simular, en la fase `prepare`; tras simular dejaría como `error` un run
    # ya simulado.
    def broken(cfg: config.RunConfig) -> list[dict[str, str]]:
        raise TypeError("levels_prices() takes 2 positional arguments but 3 were given")

    monkeypatch.setattr(runner, "full_grid_warnings", broken)
    monkeypatch.setattr(runner, "simulate", lambda *args: pytest.fail("it simulated"))
    with pytest.raises(TypeError, match="levels_prices"):
        runner.run(cfg)
    assert trials.read().events[-1]["phase"] == trials.PREPARE


def test_a_grid_whose_stop_comes_first_or_another_strategy_does_not_warn(tmp_path: Path) -> None:
    # panel-demo-backstop (8 niveles a 15x): lleno de compras liquidaría hacia 93 853, más allá de
    # su stop (94 300). Se liquidó igualmente, con una vela que se saltó el stop: el aviso solo
    # compara precios. Y una estrategia que no es una rejilla no tiene nada que avisar.
    assert runner.full_grid_warnings(demo("panel_demo_backstop.toml", tmp_path)) == []
    assert runner.full_grid_warnings(run_config("unused", 10, 10)) == []


def test_in_cross_the_whole_account_backs_the_full_grid(tmp_path: Path) -> None:
    # El mismo grid de panel-demo-market en cross: respalda todo el capital (1 000) y no solo el
    # margen de cada nivel (664): la liquidación se aleja hasta (26 571,9 − 1 000) / 0,267158 ≈
    # 95 718, más allá del stop.
    cfg = demo("panel_demo_market.toml", tmp_path)
    cross = dataclasses.replace(cfg, account=dataclasses.replace(cfg.account, margin_mode="cross"))
    assert runner.full_grid_warnings(cross) == []
