"""Las límites que cruzan al enviarse y las IOC, con cifras que se calculan a mano.

Todo a 10 000 USDC de cierre y con 1,5 pb de deslizamiento: una compra cruza por encima de 10 000 y
una venta, por debajo, y cuestan 6 pb, como a mercado. La regla y su porqué, en docs/backtest.md,
"Cómo se simula Hyperliquid".
"""

import dataclasses
from pathlib import Path

import pandas as pd
import pytest
from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.objects import Price, Quantity

from cayiforge.backtest import config, metrics, runner
from test_backtest import (
    FEE,
    Ohlc,
    Orders,
    OrdersConfig,
    at,
    flat,
    ohlc_catalog,
    quarters_catalog,
    quarters_config,
    run_config,
)

FLAT = flat(10_000.0)


def orders_run(
    tmp_path: Path,
    plan: tuple[str, ...],
    *rows: Ohlc,
    leverage: float = 3,
    mode: str = "isolated",
    volume: float = 1000.0,
    strategy: str = "test_backtest:Orders",
) -> runner.Result:
    """Ejecuta `Orders` con `plan` sobre una vela de 1h plana a 10 000 y después las de `rows`."""
    cfg = run_config(ohlc_catalog(tmp_path, [FLAT, *rows], volume), leverage, 1, slippage_bps=1.5)
    return runner.run(
        dataclasses.replace(
            cfg,
            account=dataclasses.replace(cfg.account, margin_mode=mode),
            strategy=config.Strategy(strategy, {"orders": plan}),
        )
    )


@pytest.mark.parametrize("tif", ["GTC", "IOC"])
@pytest.mark.parametrize(
    ("side", "limit"),
    [("BUY", "10001.5"), ("SELL", "9998.5"), ("BUY", "10001.4"), ("SELL", "9998.6"),
     ("BUY", "10000.01"), ("SELL", "9999.99")],
)  # fmt: skip
def test_a_limit_past_the_close_costs_the_same_as_a_market_order(
    tmp_path: Path, side: str, limit: str, tif: str
) -> None:
    # Se llena entera al cierre, como taker, y el deslizamiento va aparte y entero: 6,00, aunque
    # su límite quede a un tick del cierre (revisor, M3: a su límite serían 4,51, y esperando,
    # 2,90 la de 10 001,4).
    r = orders_run(tmp_path / "limit", (f"{side} 1.00000 @ {limit} {tif}",), FLAT, FLAT)
    (fill,) = r.fills.itertuples()
    assert (fill.ts_event, fill.price, fill.quantity) == (r.equity.ts.iloc[0], 10_000.0, 1.0)
    assert (fill.order_type, fill.liquidity_side) == ("LIMIT", "TAKER")
    assert fill.slippage == pytest.approx(1.5)
    assert fill.commission == pytest.approx(10_000 * FEE)
    assert r.extra_metrics["limits_skipped"] == 0
    m = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, 3, r.liquidation)
    assert m["slippage_paid"] == pytest.approx(1.5)
    assert r.equity.equity.iloc[-1] == pytest.approx(10_000 - 1.5 - 4.5)
    # Lo mismo que a mercado, hasta el último céntimo de la curva.
    market = orders_run(tmp_path / "market", (f"{side} 1.00000",), FLAT, FLAT)
    pd.testing.assert_frame_equal(r.equity, market.equity)


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_an_ioc_right_at_the_close_is_canceled(tmp_path: Path, side: str) -> None:
    # Nautilus la llenaría, pero el cierre no es la otra punta del libro: en Hyperliquid,
    # `iocCancelRejected`. No vuelve a contar aunque el precio la atraviese luego.
    wide = (10_000.0, 10_100.0, 9_900.0, 10_000.0)
    r = orders_run(tmp_path, (f"{side} 1.00000 @ 10000 IOC",), wide)
    assert r.fills.empty
    orders = r.tables["orders"]
    assert list(orders.status) == ["CANCELED"] and list(orders.filled_qty) == [0.0]
    assert list(orders.last_event) == list(orders.submitted)  # en el instante de enviarla
    assert r.extra_metrics["orders_margin_canceled"] == 0
    assert r.extra_metrics["limits_skipped"] == 0


def test_an_ioc_far_from_the_price_is_canceled(tmp_path: Path) -> None:
    r = orders_run(tmp_path, ("BUY 1.00000 @ 9900 IOC",), (10_000.0, 10_000.0, 9_800.0, 9_900.0))
    assert r.fills.empty and list(r.tables["orders"].status) == ["CANCELED"]
    # Una IOC no espera dentro de ninguna barra: el aviso de las límites no va con ella.
    assert "limits_on_strategy_bars" not in {w["code"] for w in r.warnings}


@pytest.mark.parametrize(
    ("side", "limit", "through"),
    # Justo en el cierre: el ejemplo del revisor (M1).
    [("BUY", 10_000.0, (10_002.0, 10_002.0, 9_999.0, 9_999.0)),
     ("SELL", 10_000.0, (9_998.0, 10_001.0, 9_998.0, 10_001.0)),
     ("BUY", 9_999.99, (10_002.0, 10_002.0, 9_999.0, 9_999.0))],
)  # fmt: skip
def test_a_gtc_that_does_not_cross_waits_like_any_other(
    tmp_path: Path, side: str, limit: float, through: Ohlc
) -> None:
    # La barra siguiente se va sin tocarla y la otra la atraviesa: ahí se llena, a su precio y
    # como maker. En el instante de enviarla, nada, aunque el motor vuelva a mirarla.
    away = flat(10_002.0 if side == "BUY" else 9_998.0)
    r = orders_run(tmp_path, (f"{side} 1.00000 @ {limit} GTC",), away, through)
    (fill,) = r.fills.itertuples()
    assert fill.ts_event == r.equity.ts.iloc[2]
    assert (fill.price, fill.liquidity_side, fill.slippage) == (limit, "MAKER", 0.0)
    assert fill.commission == pytest.approx(limit * 0.00015)
    assert list(r.equity.position.iloc[:2]) == [0.0, 0.0]
    assert r.extra_metrics["limits_skipped"] == 0


def test_the_next_execution_bar_is_the_first_that_can_fill_it(tmp_path: Path) -> None:
    # Con velas de 15m para decidir y de 1m para ejecutar: enviada a las 00:15, se llena en el
    # minuto siguiente, que baja un poco.
    quarters = [flat(10_000.0)] * 4
    minutes = {m: flat(10_000.0) for m in range(60)}
    minutes[15] = (10_000.0, 10_000.0, 9_999.0, 10_000.0)
    cfg = quarters_config(
        quarters_catalog(tmp_path, quarters, minutes), ("BUY 1.00000 @ 10000 GTC",)
    )
    cfg = dataclasses.replace(cfg, venue=dataclasses.replace(cfg.venue, slippage_bps=1.5))
    (fill,) = runner.run(cfg).fills.itertuples()
    assert (fill.ts_event, fill.price, fill.liquidity_side) == (at(16), 10_000.0, "MAKER")


@pytest.mark.parametrize("tif", ["GTC", "IOC"])
def test_a_crossing_limit_fills_whole_whatever_the_volume(tmp_path: Path, tif: str) -> None:
    # Con 4 BTC en la vela, Nautilus solo llenaba 1 al cierre: el resto de la GTC, un tick peor, y
    # el de la IOC, cancelado.
    r = orders_run(tmp_path, (f"BUY 2.00000 @ 11000 {tif}",), FLAT, volume=4.0)
    (fill,) = r.fills.itertuples()
    assert (fill.price, fill.quantity) == (10_000.0, 2.0)
    assert list(r.tables["orders"].status) == ["FILLED"]


@pytest.mark.parametrize("mode", ["isolated", "cross"])
@pytest.mark.parametrize(
    ("order", "status"),
    [
        # Una compra pide margen a su límite, no al cierre: 0,95 × 11 000 no cabe en 10 000.
        ("BUY 0.90000 @ 11000", "FILLED"),
        ("BUY 0.95000 @ 11000", "DENIED"),
        # Una venta que abre, al cierre, no a su límite, más barato. Sin el colchón de las de
        # mercado: 1 BTC justo cabe.
        ("SELL 1.00000 @ 9000", "FILLED"),
        ("SELL 1.00001 @ 9000", "DENIED"),
        # En la franja del deslizamiento, igual: a 10 001 no cabe 1 BTC, y 0,9999 sí, aunque con lo
        # que se desliza pague más que su límite.
        ("BUY 1.00000 @ 10001", "DENIED"),
        ("BUY 0.99990 @ 10001", "FILLED"),
    ],
)
def test_a_crossing_limit_asks_for_margin_at_the_dearest_of_its_price_and_the_close(
    tmp_path: Path, mode: str, order: str, status: str
) -> None:
    for tif in ("GTC", "IOC"):
        plan = (f"{order} {tif}",)
        r = orders_run(tmp_path / tif, plan, FLAT, leverage=1, mode=mode)
        assert list(r.tables["orders"].status) == [status]
        assert r.extra_metrics["orders_margin_rejected"] == (status == "DENIED")


def test_a_crossing_limit_goes_ahead_and_an_ioc_that_does_not_cross_holds_nothing(
    tmp_path: Path,
) -> None:
    # Dos compras de 0,6 BTC a 1x: la segunda no cabe si la primera entra ya, pero sí si era una
    # IOC que se queda sin llenar (justo en el cierre).
    def statuses(name: str, first: str) -> list[str]:
        plan = (f"BUY 0.60000 @ {first};BUY 0.60000 @ 9000",)
        return list(orders_run(tmp_path / name, plan, FLAT, leverage=1).tables["orders"].status)

    assert statuses("crosses", "10001 IOC") == ["FILLED", "DENIED"]
    assert statuses("does-not", "10000 IOC")[0] == "CANCELED"
    assert statuses("holds", "10000 GTC")[1] == "DENIED"  # la que espera sí reserva
    assert "DENIED" not in statuses("does-not-2", "10000 IOC")


@pytest.mark.parametrize("tif", ["GTC", "IOC"])
def test_a_crossing_reduce_only_closes_the_position_and_no_more(tmp_path: Path, tif: str) -> None:
    # Vende 5 de un largo de 1: se llena 1, como la de Hyperliquid (0,20802 de 0,20824).
    r = orders_run(tmp_path, ("BUY 1.00000", f"SELLRO 5.00000 @ 9000 {tif}"), FLAT, FLAT)
    sold = r.fills.iloc[-1]
    assert (sold.price, sold.quantity, sold.liquidity_side) == (10_000.0, 1.0, "TAKER")
    assert r.equity.position.iloc[-1] == 0.0
    assert r.tables["orders"].status.iloc[-1] == "FILLED"


@pytest.mark.parametrize("tif", ["GTC", "IOC"])
def test_a_crossing_limit_can_turn_the_position_around(tmp_path: Path, tif: str) -> None:
    r = orders_run(tmp_path, ("BUY 1.00000", f"SELL 2.00000 @ 9998.5 {tif}"), FLAT, FLAT)
    assert list(r.trades.side) == ["long", "short"]
    assert list(r.trades.slippage) == pytest.approx([3.0, 1.5])
    assert r.equity.position.iloc[-1] == -1.0


class SendsAtStart(Orders):
    """Compra con una límite al arrancar, antes de que exista ninguna barra."""

    def on_start(self) -> None:
        super().on_start()
        name, qty, _, price, tif = self.config.orders[0].split()
        self.n = 1  # las barras no envían nada
        self.submit_order(
            self.order_factory.limit(
                self.config.instrument_id, OrderSide[name], Quantity.from_str(qty),
                Price(float(price), 2), time_in_force=TimeInForce[tif],
            )
        )  # fmt: skip


class SendsAtStartConfig(OrdersConfig, frozen=True):
    """La de `Orders`."""


@pytest.mark.parametrize("tif", ["GTC", "IOC"])
def test_a_limit_sent_before_the_first_bar_crosses_at_its_close(tmp_path: Path, tif: str) -> None:
    # Al enviarla no hay cierre con que compararla; al exchange llega con el de la primera barra.
    plan = (f"BUY 0.50000 @ 11000 {tif}",)
    r = orders_run(tmp_path, plan, FLAT, FLAT, strategy=f"{__name__}:SendsAtStart")
    (fill,) = r.fills.itertuples()
    assert (fill.ts_event, fill.price) == (r.equity.ts.iloc[0], 10_000.0)
    assert (fill.liquidity_side, fill.slippage) == ("TAKER", pytest.approx(0.75))


class ClosesWithIoc(Orders):
    """`Orders`, que al pararse vende con una IOC lo que Nautilus cree que tiene."""

    def on_stop(self) -> None:
        for position in self.cache.positions_open(instrument_id=self.config.instrument_id):
            price = Price(1_000.0, self.cache.bar(self.config.bar_type).close.precision)
            self.submit_order(
                self.order_factory.limit(
                    position.instrument_id, OrderSide.SELL, position.quantity, price,
                    time_in_force=TimeInForce.IOC, reduce_only=True,
                )
            )  # fmt: skip


class ClosesWithIocConfig(OrdersConfig, frozen=True):
    """La de `Orders`."""


@pytest.mark.parametrize("low", [9_900.0, 5_000.0], ids=["alive", "liquidated"])
def test_a_strategy_can_close_with_an_ioc_when_it_stops(tmp_path: Path, low: float) -> None:
    # Viva, vende al último cierre. Liquidada, la posición ya no existe y Nautilus no lo sabe: lo
    # que se llena entonces no ocurrió, como con el cierre a mercado de siempre.
    rows = ((10_000.0, 10_000.0, low, low), flat(low))
    r = orders_run(tmp_path, ("BUY 2.00000",), *rows, strategy=f"{__name__}:ClosesWithIoc")
    last = r.fills.iloc[-1]
    if low == 9_900.0:
        assert (last.order_type, last.price, last.quantity) == ("LIMIT", low, 2.0)
        assert r.equity.position.iloc[-1] == 0.0 and r.liquidation is None
    else:
        assert last.order_type == "LIQUIDATION" and r.liquidation is not None
        assert r.equity.equity.iloc[-1] == r.liquidation["equity"]
        assert list(r.tables["orders"].after_liquidation) == [False, True]
