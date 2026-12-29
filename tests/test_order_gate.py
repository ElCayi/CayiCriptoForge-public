"""Qué órdenes admite el backtest y cuáles hacen fallar el run, y con qué mensaje.

Cada caso se envía de verdad desde una estrategia, por `runner.run`: con 0,1 BTC comprados (o
vendidos) a 10 000, lo que dice `SENT`, a la barra siguiente. Las reglas y su porqué, en
docs/backtest.md, "Stops y takes".
"""

import dataclasses
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import (
    OrderSide,
    OrderType,
    TimeInForce,
    TrailingOffsetType,
    TriggerType,
)
from nautilus_trader.model.identifiers import ExecAlgorithmId, InstrumentId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.orders import Order
from nautilus_trader.trading.strategy import Strategy

from cayiforge.backtest import config, runner, trials
from test_backtest import make_catalog, run_config

QTY = Quantity.from_str("0.10000")
SELL, BUY = OrderSide.SELL, OrderSide.BUY
CLOSES = {"reduce_only": True}
UNTIL = {
    "time_in_force": TimeInForce.GTD,
    "expire_time": pd.Timestamp("2030-01-01", tz="UTC").to_pydatetime(),
}


def px(price: float) -> Price:
    """Un precio con los decimales del instrumento de los tests."""
    return Price(price, 1)


class Sends(Strategy):
    """Compra (o vende, si lo de después compra) y a la barra siguiente envía `SENT[what]`."""

    config: "SendsConfig"

    def on_start(self) -> None:
        self.subscribe_bars(self.config.bar_type)
        self.bars = 0

    def on_bar(self, bar: Bar) -> None:
        self.bars += 1
        if self.bars == 1:
            opens = SELL if self.config.what.endswith("to-buy") else BUY
            self.submit_order(self.order_factory.market(self.config.instrument_id, opens, QTY))
        elif self.bars == 2:
            SENT[self.config.what](self)

    def send(self, make: str, side: OrderSide, *prices: float, **more: object) -> Order:
        """Envía una orden de `order_factory`: `prices` son su límite y su disparo, si los tiene."""
        order = getattr(self.order_factory, make)(
            self.config.instrument_id, side, QTY, *map(px, prices), **more
        )
        self.submit_order(order)
        return order


class SendsConfig(StrategyConfig, frozen=True):
    """La clave de lo que se envía."""

    instrument_id: InstrumentId
    bar_type: BarType
    what: str


def sent(make: str, side: OrderSide, *prices: float, **more: object) -> Callable[[Sends], object]:
    """Una orden suelta: la límite y, en un stop o un take, el disparo detrás."""
    return lambda s: s.send(make, side, *prices, **more)


def trailing(make: str, *prices: float, **more: object) -> Callable[[Sends], object]:
    """Un stop que sigue al precio."""
    return sent(
        make, SELL, *prices, trigger_price=px(9_900.0), reduce_only=True,
        trailing_offset_type=TrailingOffsetType.PRICE, **more,
    )  # fmt: skip


def one_by_one(strategy: Sends) -> None:
    """La entrada de una lista con sus hijos, enviada suelta."""
    bracket = strategy.order_factory.bracket(
        strategy.config.instrument_id, BUY, QTY,
        sl_trigger_price=px(9_900.0), tp_price=px(10_100.0),
    )  # fmt: skip
    strategy.submit_order(bracket.orders[0])


def as_a_list(strategy: Sends) -> None:
    """Un stop y un take en una lista."""
    make = strategy.order_factory
    iid = strategy.config.instrument_id
    stop = make.stop_limit(iid, SELL, QTY, px(9_850.0), px(9_900.0), reduce_only=True)
    take = make.limit_if_touched(iid, SELL, QTY, px(10_050.0), px(10_100.0), reduce_only=True)
    strategy.submit_order_list(make.create_list([stop, take]))


def attached(strategy: Sends) -> None:
    """El TP/SL adjunto a su entrada: una lista límite + take + stop."""
    bracket = strategy.order_factory.bracket(
        strategy.config.instrument_id, BUY, QTY, entry_price=px(9_950.0),
        entry_order_type=OrderType.LIMIT, sl_trigger_price=px(9_900.0),
        tp_price=px(10_100.0),
    )  # fmt: skip
    strategy.submit_order_list(bracket)


def moved(strategy: Sends) -> None:
    """Un stop ya puesto, movido con una modificación. En la misma barra: ya se le ha enviado."""
    stop = strategy.send("stop_limit", SELL, 9_850.0, 9_900.0, reduce_only=True)
    strategy.modify_order(stop, trigger_price=px(9_950.0), price=px(9_900.0))


STOP, TAKE = (9_850.0, 9_900.0), (10_050.0, 10_100.0)
ADMITTED = {
    "market": sent("market", SELL),
    "limit": sent("limit", SELL, 10_100.0),
    "limit post-only": sent("limit", SELL, 10_100.0, post_only=True),
    "limit IOC": sent("limit", SELL, 9_900.0, time_in_force=TimeInForce.IOC),
    "stop": sent("stop_limit", SELL, *STOP, **CLOSES),
    "take": sent("limit_if_touched", SELL, *TAKE, **CLOSES),
    "stop with its limit at the trigger": sent("stop_limit", SELL, 9_900.0, 9_900.0, **CLOSES),
    "take with its limit at the trigger": sent(
        "limit_if_touched", SELL, 10_100.0, 10_100.0, **CLOSES
    ),
    "stop to-buy": sent("stop_limit", BUY, 10_150.0, 10_100.0, **CLOSES),
    "take to-buy": sent("limit_if_touched", BUY, 9_950.0, 9_900.0, **CLOSES),
}
WITH_ITS_LIMIT = " with its slippage tolerance as limit price: exchange_rules.tolerance_price)"
LINKED = "orders linked to others (OTO, OCO or OUO)"
BEFORE = "whose limit is not at or beyond its trigger"
REFUSED = {
    "stop market": (
        sent("stop_market", SELL, 9_900.0, **CLOSES),
        "STOP_MARKET (send a STOP_LIMIT" + WITH_ITS_LIMIT,
    ),
    "market if touched": (
        sent("market_if_touched", SELL, 10_100.0, **CLOSES),
        "MARKET_IF_TOUCHED (send a LIMIT_IF_TOUCHED" + WITH_ITS_LIMIT,
    ),
    "stop that opens": (sent("stop_limit", SELL, *STOP), "STOP_LIMIT without reduce-only"),
    "take that opens": (
        sent("limit_if_touched", SELL, *TAKE),
        "LIMIT_IF_TOUCHED without reduce-only",
    ),
    "stop that expires": (
        sent("stop_limit", SELL, *STOP, **CLOSES, **UNTIL),
        "STOP_LIMIT with time in force GTD",
    ),
    "take of the day": (
        sent("limit_if_touched", SELL, *TAKE, **CLOSES, time_in_force=TimeInForce.DAY),
        "LIMIT_IF_TOUCHED with time in force DAY",
    ),
    "stop IOC": (
        sent("stop_limit", SELL, *STOP, **CLOSES, time_in_force=TimeInForce.IOC),
        "STOP_LIMIT with time in force IOC",
    ),
    "stop post-only": (
        sent("stop_limit", SELL, *STOP, **CLOSES, post_only=True),
        "STOP_LIMIT with post-only",
    ),
    "take post-only": (
        sent("limit_if_touched", SELL, *TAKE, **CLOSES, post_only=True),
        "LIMIT_IF_TOUCHED with post-only",
    ),
    "stop limited before": (
        sent("stop_limit", SELL, 9_900.1, 9_900.0, **CLOSES),
        f"STOP_LIMIT {BEFORE}",
    ),
    "take limited before": (
        sent("limit_if_touched", SELL, 10_100.1, 10_100.0, **CLOSES),
        f"LIMIT_IF_TOUCHED {BEFORE}",
    ),
    "stop limited before to-buy": (
        sent("stop_limit", BUY, 10_099.9, 10_100.0, **CLOSES),
        f"STOP_LIMIT {BEFORE}",
    ),
    "take limited before to-buy": (
        sent("limit_if_touched", BUY, 9_899.9, 9_900.0, **CLOSES),
        f"LIMIT_IF_TOUCHED {BEFORE}",
    ),
    "trailing stop": (
        trailing("trailing_stop_market", trailing_offset=Decimal(50)),
        "TRAILING_STOP_MARKET",
    ),
    "trailing stop limit": (
        trailing(
            "trailing_stop_limit", price=px(9_850.0),
            limit_offset=Decimal(50), trailing_offset=Decimal(50),
        ),
        "TRAILING_STOP_LIMIT",
    ),
    "market to limit": (sent("market_to_limit", SELL), "MARKET_TO_LIMIT"),
    "limit that expires": (
        sent("limit", SELL, 10_100.0, **UNTIL),
        "LIMIT with time in force GTD",
    ),
    "limit of the day": (
        sent("limit", SELL, 10_100.0, time_in_force=TimeInForce.DAY),
        "LIMIT with time in force DAY",
    ),
    "limit all or nothing": (
        sent("limit", SELL, 9_900.0, time_in_force=TimeInForce.FOK),
        "LIMIT with time in force FOK",
    ),
    "limit IOC post-only": (
        sent("limit", SELL, 9_900.0, time_in_force=TimeInForce.IOC, post_only=True),
        "LIMIT IOC with post-only",
    ),
    "emulated stop": (
        sent("stop_limit", SELL, *STOP, **CLOSES, emulation_trigger=TriggerType.LAST_PRICE),
        "emulated orders",
    ),
    "algorithm": (
        sent("market", SELL, exec_algorithm_id=ExecAlgorithmId("TWAP")),
        "orders of an execution algorithm",
    ),
    "linked, one by one": (one_by_one, LINKED),
    "list": (as_a_list, "SubmitOrderList"),
    "attached": (attached, LINKED),
    "modified": (moved, "ModifyOrder"),
}  # fmt: skip
SENT = ADMITTED | {what: send for what, (send, _) in REFUSED.items()}


def gate_run(tmp_path: Path, what: str) -> runner.Result:
    """Ejecuta `Sends` sobre un precio plano, apuntándolo como cualquier run."""
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 5), 1, 1)
    strategy = config.Strategy(f"{__name__}:Sends", {"what": what})
    return runner.run(dataclasses.replace(cfg, strategy=strategy))


@pytest.mark.parametrize("what", ADMITTED)
def test_what_the_backtest_simulates(tmp_path: Path, what: str) -> None:
    r = gate_run(tmp_path, what)
    assert len(r.tables["orders"]) == 2
    assert set(r.tables["orders"].status) <= {"FILLED", "ACCEPTED"}


@pytest.mark.parametrize("what", REFUSED)
def test_what_the_backtest_refuses_fails_the_run_and_says_why(tmp_path: Path, what: str) -> None:
    why = REFUSED[what][1]
    if why in ("SubmitOrderList", "ModifyOrder"):  # fallan al enviarse, no al acabar el run
        expected = (
            f"the backtest does not check the margin of a {why}: it only simulates orders "
            "submitted one by one and never modified"
        )
    else:
        expected = (
            "the backtest only simulates market orders, limits (GTC or IOC) and reduce-only stops "
            f"and takes with a limit price, and the strategy sent {[why]}"
        )
    with pytest.raises(NotImplementedError) as failed:
        gate_run(tmp_path, what)
    assert str(failed.value) == expected
    # Y cuenta como prueba, con su motivo.
    last = trials.read().events[-1]
    assert (last["event"], last["status"]) == ("result", "error")
    assert expected in last["error"]
