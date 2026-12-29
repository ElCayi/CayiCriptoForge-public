"""Los stops y los takes dentro de la barra, con cifras que se calculan a mano.

Casi todo sale de 1 BTC comprado al cierre de una vela plana a 10 000, con 1,5 pb de deslizamiento,
y de lo que le hace la vela siguiente: el resultado es lo que cambia la equity de un cierre al otro,
sin el coste de la entrada. Cada caso va también en su espejo (un corto, con los precios vistos
desde 10 000), en isolated y en cross. Las reglas y su porqué, en docs/backtest.md, "Stops y takes".
Qué órdenes se admiten y cuáles no, en `test_order_gate.py`.
"""

import dataclasses
import itertools
import random
from collections.abc import Sequence
from itertools import pairwise
from pathlib import Path
from typing import NamedTuple

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from nautilus_trader.model.data import Bar
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import (
    OrderCanceled,
    OrderEvent,
    OrderFilled,
    OrderRejected,
    PositionEvent,
)
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.orders import Order

from cayiforge.backtest import (
    config,
    incubate,
    metric_help,
    metrics,
    paper,
    runner,
    store,
    trials,
    venue,
)
from cayiforge.panel.api import create_app
from test_backtest import (
    FEE,
    T0,
    Ohlc,
    Orders,
    OrdersConfig,
    flat,
    incubation_run,
    make_catalog,
    ohlc_catalog,
    path_minutes,
    quarters_catalog,
    quarters_config,
    run_config,
    without_the_cap,
)

FLAT = flat(10_000.0)
MAKER = 0.00015


class Protected(Orders):
    """`Orders`, que además envía stops y takes ("SELL 1.00000 STOP 9900 9850.5").

    El segundo precio es el límite de tolerancia. Lo de `on_fill` se envía al ver el primer fill de
    una límite, o el que diga `answers`.
    """

    config: "ProtectedConfig"
    seen: list[str] = []  # los eventos de la última que se creó, en el orden en que los ve

    def on_start(self) -> None:
        super().on_start()
        self.limits = 0  # los fills de límites que ha visto
        type(self).seen = []

    def on_bar(self, bar: Bar) -> None:
        planned = self.config.orders[self.n] if self.n < len(self.config.orders) else ""
        self.n += 1
        self.send(planned)

    def send(self, planned: str) -> None:
        """Envía las órdenes de `planned`, separadas por `;`."""
        for action in filter(None, planned.split(";")):
            self.submit_order(self.order_of(*action.split()))

    def order_of(self, name: str, qty: str, *rest: str) -> Order:
        """Construye una orden: a mercado, límite (`@ precio`) o stop y take (disparo y límite)."""
        iid, size = self.config.instrument_id, Quantity.from_str(qty)
        side, reduce_only = OrderSide[name.removesuffix("RO")], name.endswith("RO")
        if not rest:
            return self.order_factory.market(iid, side, size, reduce_only=reduce_only)
        kind, *prices = rest
        price, trigger = to_price(prices[-1]), to_price(prices[0])
        if kind == "@":
            return self.order_factory.limit(iid, side, size, price, reduce_only=reduce_only)
        make = {"STOP": self.order_factory.stop_limit, "TAKE": self.order_factory.limit_if_touched}
        return make[kind](
            iid, side, size, price=price, trigger_price=trigger, reduce_only=True
        )  # fmt: skip

    def on_order_event(self, event: OrderEvent) -> None:
        self.seen.append(type(event).__name__)
        if isinstance(event, OrderFilled) and event.order_type.name == "LIMIT":
            self.limits += 1
            if self.limits == self.config.answers:
                self.send(self.config.on_fill)

    def on_position_event(self, event: PositionEvent) -> None:
        self.seen.append(type(event).__name__)


class ProtectedConfig(OrdersConfig, frozen=True):
    """La de `Orders`, y lo que se envía al ver un fill de una límite, y al ver cuál."""

    on_fill: str = ""
    answers: int = 1
    then: str = ""  # lo que `Leaves` responde a un stop lleno
    on_reject: str = ""  # y `Reacts`, al primero que le rechazan
    leaves: bool = False  # si `Reacts` lo cierra todo al acabar


def to_price(text: str) -> Price:
    """Lee un precio, al centavo; con más decimales, tal cual, que Nautilus no lo acepta."""
    return Price.from_str(text) if len(text.partition(".")[2]) > 2 else Price(float(text), 2)


def mirror(plan: str) -> str:
    """Da el espejo de unas órdenes: el otro lado, y cada precio a la misma distancia de 10 000."""
    out = []
    for action in filter(None, plan.split(";")):
        name, qty, *rest = action.split()
        side = "BUY" if name.startswith("SELL") else "SELL"
        prices = [f"{20_000 - float(p):.2f}" for p in rest[1:]]
        out.append(" ".join([side + name[4 if side == "BUY" else 3 :], qty, *rest[:1], *prices]))
    return ";".join(out)


def mirrored(row: Ohlc) -> Ohlc:
    """Da la vela vista desde 10 000: el máximo es el mínimo."""
    o, h, low, c = (20_000 - x for x in row)
    return o, low, h, c


def stops_run(
    tmp_path: Path,
    plan: str | tuple[str, ...],
    *rows: Ohlc,
    short: bool = False,
    leverage: float = 3,
    mode: str = "isolated",
    on_fill: str = "",
    answers: int = 1,
    slippage_bps: float = 1.5,
    strategy: str = f"{__name__}:Protected",
    **params: str,
) -> runner.Result:
    """Ejecuta `Protected` sobre una vela plana a 10 000 y después las de `rows`.

    :param plan: las órdenes de la primera vela, o las de cada una.
    :param short: si es el espejo de lo que se pide.
    :param answers: el fill de una límite, contando desde 1, al que responde `on_fill`.
    :param params: los demás parámetros de `strategy`.
    """
    plans = (plan,) if isinstance(plan, str) else plan
    if short:
        plans, rows = tuple(map(mirror, plans)), tuple(map(mirrored, rows))
        on_fill = mirror(on_fill)
    cfg = run_config(ohlc_catalog(tmp_path, [FLAT, *rows]), leverage, 1, slippage_bps)
    return runner.run(
        dataclasses.replace(
            cfg,
            account=dataclasses.replace(cfg.account, margin_mode=mode),
            strategy=config.Strategy(
                strategy, {"orders": plans, "on_fill": on_fill, "answers": answers, **params}
            ),
        )
    )


def change(r: runner.Result, bars: int = 1) -> float:
    """Lo que cambia la equity en las `bars` velas que siguen a la primera."""
    return r.equity.equity.iloc[bars] - r.equity.equity.iloc[0]


def fee(short: bool, px: float, rate: float = FEE, qty: float = 1.0) -> float:
    """La comisión de un fill a `px`, o a su espejo."""
    return qty * (20_000 - px if short else px) * rate


def stop(trigger: float = 9_900, limit: float = 9_850.5, qty: str = "1.00000") -> str:
    """Un stop de un largo."""
    return f"SELL {qty} STOP {trigger} {limit}"


both_sides = pytest.mark.parametrize("short", [False, True], ids=["long", "short"])
both_modes = pytest.mark.parametrize("mode", ["isolated", "cross"])
WIDE = stop(limit=8_910)  # la tolerancia de la web, ±10 %
TAKE = ";SELL 1.00000 TAKE 10100 10049.5"


@pytest.mark.parametrize(
    ("orders", "candle", "px", "slip", "result"),
    [
        # Baja 20 más allá del stop: se desliza la mitad.
        (stop(), (10_000, 10_020, 9_880, 9_950), 9_900, 10, -114.46),
        # Solo lo toca: los 5 pb de siempre.
        (stop(), (10_000, 10_000, 9_900, 9_950), 9_900, 0, -109.41),
        # Pasa de su tolerancia (9 840) y el precio vuelve: vale lo peor, llenarse justo en el
        # límite (M5). Descansando se habría llenado en el mismo sitio, como maker: -150,98.
        (stop(), (10_000, 10_000, 9_780, 9_870), 9_900, 49.5, -153.96),
        (WIDE, (10_000, 10_000, 9_780, 9_800), 9_900, 60, -164.46),
        # Abre ya más allá del stop: desde la apertura.
        (stop(), (9_870, 9_880, 9_860, 9_870), 9_870, 5, -139.44),
        # Abre justo en él.
        (stop(), (9_900, 10_050, 9_880, 9_950), 9_900, 10, -114.46),
        # El stop y el take en la misma vela: el peor camino baja antes.
        (stop() + TAKE, (10_000, 10_110, 9_880, 10_000), 9_900, 10, -114.46),
    ],
    ids=["normal", "touch", "back-past-the-limit", "wide", "gap", "opens-on-it", "with-a-take"],
)
@both_sides
@both_modes
def test_a_stop_closes_worse_than_its_trigger(
    tmp_path: Path, orders: str, candle: Ohlc, px: float, slip: float, result: float,
    short: bool, mode: str,
) -> None:  # fmt: skip
    r = stops_run(tmp_path, "BUY 1.00000;" + orders, candle, short=short, mode=mode)
    _, fill = r.fills.itertuples()
    at = 20_000 - px if short else px
    slip = max(slip, at * 0.0005)  # 5 pb como poco, que en el espejo son algo más
    lost = 10_000 - px + slip
    assert (fill.order_type, fill.liquidity_side, fill.quantity) == ("STOP_LIMIT", "TAKER", 1.0)
    assert (fill.price, fill.slippage) == (at, pytest.approx(slip))
    assert fill.commission == pytest.approx(at * FEE)
    assert change(r) == pytest.approx(-lost - at * FEE)
    if not short:
        assert change(r) == pytest.approx(result, abs=0.006)
    assert r.equity.position.iloc[-1] == 0.0
    # La posición no vio lo que pasó después de cerrarse.
    assert r.trades.mae.iloc[0] == pytest.approx(-lost)


@both_sides
@both_modes
@pytest.mark.parametrize(
    "candle",
    [(10_000, 10_100, 9_950, 10_000), (10_200, 10_250, 10_150, 10_200), (10_100,) * 4],
    ids=["touch", "gap", "opens-on-it"],
)
def test_a_take_fills_at_its_trigger_and_never_better(
    tmp_path: Path, candle: Ohlc, short: bool, mode: str
) -> None:
    # Basta con tocarlo, y aunque la vela abra más allá se llena en él: +93,94.
    orders = "BUY 1.00000" + TAKE
    r = stops_run(tmp_path, orders, candle, short=short, mode=mode)
    _, fill = r.fills.itertuples()
    at = 9_900 if short else 10_100
    assert (fill.order_type, fill.liquidity_side, fill.price) == ("LIMIT_IF_TOUCHED", "TAKER", at)
    assert fill.slippage == pytest.approx(at * 0.00015)
    assert change(r) == pytest.approx(100 - at * 0.00015 - at * FEE)
    if not short:
        assert change(r) == pytest.approx(93.94, abs=0.005)


@both_sides
def test_a_stop_a_tick_away_waits(tmp_path: Path, short: bool) -> None:
    r = stops_run(tmp_path, "BUY 1.00000;" + stop(), (10_000, 10_000, 9_900.01, 9_950), short=short)
    assert len(r.fills) == 1 and change(r) == pytest.approx(-50)
    assert r.tables["orders"].status.iloc[-1] == "ACCEPTED"


@both_sides
@both_modes
@pytest.mark.parametrize(
    ("candle", "close"),
    [((10_000, 10_000, 9_780, 9_800), 9_800), ((9_800, 9_810, 9_780, 9_790), 9_790)],
    ids=["falls-through", "gap"],
)
def test_a_stop_past_its_tolerance_rests_until_the_price_comes_back(
    tmp_path: Path, candle: Ohlc, close: float, short: bool, mode: str
) -> None:
    # Sigue abierta con una venta en 9 850,5. Tocarla no basta; al atravesarla se llena ahí, maker.
    touches, through = (9_800, 9_850.5, 9_790, 9_800), (9_800, 9_860, 9_790, 9_800)
    rows = (candle, touches, through)
    r = stops_run(tmp_path, "BUY 1.00000;" + stop(), *rows, short=short, mode=mode)
    assert change(r) == pytest.approx(close - 10_000)
    assert change(r, 2) == pytest.approx(-200)
    assert change(r, 3) == pytest.approx(-149.5 - fee(short, 9_850.5, MAKER))
    fill = r.fills.iloc[-1]
    assert (fill.liquidity_side, fill.slippage) == ("MAKER", 0.0)
    assert fill.ts_event == r.equity.ts.iloc[3]
    assert r.extra_metrics["limits_skipped"] == 0
    assert list(r.tables["orders"].status) == ["FILLED", "FILLED"]
    # Y mientras descansa, la posición sigue viendo lo peor de cada vela.
    assert r.trades.mae.iloc[0] == pytest.approx(-220)
    r = stops_run(tmp_path / "one", "BUY 1.00000;" + stop(), candle, short=short, mode=mode)
    assert r.tables["orders"].status.iloc[-1] == "TRIGGERED"


@both_sides
def test_a_resting_stop_dies_with_its_position(tmp_path: Path, short: bool) -> None:
    # La estrategia cierra a mercado: la que descansaba ya no vende nada al volver el precio.
    plan = ("BUY 1.00000;" + stop(), "SELL 1.00000")
    rows = (
        (10_000, 10_000, 9_780, 9_800),
        (9_800, 9_800, 9_800, 9_800),
        (9_800, 10_000, 9_800, 9_900),
    )
    r = stops_run(tmp_path, plan, *rows, short=short)  # fmt: skip
    assert len(r.fills) == 2 and r.equity.position.iloc[-1] == 0.0
    assert sorted(r.tables["orders"].status) == ["CANCELED", "FILLED", "FILLED"]


@both_sides
def test_filling_at_the_limit_counts_when_resting_would_come_out_better(
    tmp_path: Path, short: bool
) -> None:
    # Una vela gruesa (revisor, M5; el patrón de sus semillas 3308 y 136). Largo de 1, un stop de 2
    # a 9 980 con límite en 9 930, un take a 10 010 y una compra a 9 925; vela de 10 020 a 9 840.
    # - Subiendo antes, el take cierra y la compra se queda: −82,49.
    # - Bajando antes, el stop (9 910) pasa de su límite. Si descansa, al volver vende los 2,
    #   también el recién comprado: −69,47. Con el 1m se habría llenado antes de la compra.
    # - Llenándose en 9 930: −70 − 4,49 − 85 − 1,49 = −160,98. Vale esto.
    plan = f"BUY 1.00000;{stop(9_980, 9_930, '2.00000')};SELL 1.00000 TAKE 10010 9960"
    plan += ";BUY 1.00000 @ 9925"
    r = stops_run(tmp_path, plan, (10_000, 10_020, 9_840, 9_840), short=short)
    expected = -70 - fee(short, 9_980) - 85 - fee(short, 9_925, MAKER)
    assert change(r) == pytest.approx(expected)
    if not short:
        assert change(r) == pytest.approx(-160.98, abs=0.005)
    assert abs(r.equity.position.iloc[-1]) == 1.0


@both_sides
def test_a_stop_can_rest_and_fill_in_the_same_bar(tmp_path: Path, short: bool) -> None:
    # Al revés que el de arriba: un stop de 2 con límite en 9 850,5 y una compra a 9 840; la vela
    # baja a 9 780 y cierra en 9 990. Llenándose en su límite, lo comprado seguiría abierto y
    # ganaría 150. Descansando, al volver vende los 2 a 9 850,5, como maker: es lo peor.
    plan = f"BUY 1.00000;{stop(qty='2.00000')};BUY 1.00000 @ 9840"
    r = stops_run(tmp_path, plan, (10_000, 10_000, 9_780, 9_990), short=short)
    assert list(r.fills.liquidity_side) == ["TAKER", "MAKER", "MAKER"]
    last = r.fills.iloc[-1]
    assert (last.order_type, last.quantity, last.slippage) == ("STOP_LIMIT", 2.0, 0.0)
    costs = fee(short, 9_850.5, MAKER, qty=2) + fee(short, 9_840, MAKER)
    assert change(r) == pytest.approx(-149.5 + 10.5 - costs)
    assert r.equity.position.iloc[-1] == 0.0


@both_sides
def test_a_coarse_candle_of_a_gap_is_not_kinder_than_its_minutes(
    tmp_path: Path, short: bool
) -> None:
    # La vela de 15m de un hueco (10 000 / 10 000 / 9 880 / 9 950) da los −114,46 de siempre. Con
    # sus minutos, el que lo toca baja a 9 895: 4,95 de deslizamiento y −109,41.
    candle = (10_000.0, 10_000.0, 9_880.0, 9_950.0)
    points = [10_000.0, 9_950.0, 9_895.0, 9_880.0, *([9_950.0] * 12)]
    inside = {60 + k: (a, max(a, b), min(a, b), b) for k, (a, b) in enumerate(pairwise(points))}
    minutes = {m: FLAT if m < 75 else flat(9_950.0) for m in range(120)}
    quarters = [FLAT] * 4 + [candle] + [flat(9_950.0)] * 3
    plan = ("", "", "", "BUY 1.00000;" + stop())
    if short:
        quarters, plan = [mirrored(q) for q in quarters], tuple(map(mirror, plan))
        minutes = {m: mirrored(c) for m, c in minutes.items()}
        inside = {m: mirrored(c) for m, c in inside.items()}
    got = {}
    for name, ones in (
        ("fine", minutes | inside),
        ("gap", {m: c for m, c in minutes.items() if m not in inside}),
    ):
        cfg = quarters_config(quarters_catalog(tmp_path / name, quarters, ones), plan)
        cfg = dataclasses.replace(
            cfg,
            venue=dataclasses.replace(cfg.venue, slippage_bps=1.5),
            strategy=dataclasses.replace(cfg.strategy, path=f"{__name__}:Protected"),
        )
        r = incubation_run(cfg)
        assert r.extra_metrics["gap_minutes_coarse"] == (15 if name == "gap" else 0)
        got[name] = r.equity.equity.iloc[4] - r.equity.equity.iloc[3]
    at = 10_100 if short else 9_900
    assert got["gap"] == pytest.approx(-110 - at * FEE)
    assert got["fine"] == pytest.approx(-100 - at * 0.0005 - at * FEE)


@both_sides
def test_a_stop_that_comes_late_is_a_liquidation(tmp_path: Path, short: bool) -> None:
    # A 10x en isolated liquida hacia 9 120 y el stop está en 9 200. Con mínimo en 9 000 se
    # llenaría a 9 100: ya no llegaba. Pierde su margen, 1 000 con lo que costó entrar.
    orders = "BUY 1.00000;" + stop(9_200, 8_280)
    r = stops_run(
        tmp_path / "late", orders, (10_000, 10_000, 9_000, 9_100), short=short, leverage=10
    )
    assert r.liquidation is not None and r.liquidation["backstop"]
    assert r.equity.equity.iloc[-1] == pytest.approx(9_000)
    assert "STOP_LIMIT" not in set(r.fills.order_type)
    # Con mínimo en 9 150, a 9 175: el stop llega.
    r = stops_run(tmp_path / "ok", orders, (10_000, 10_000, 9_150, 9_200), short=short, leverage=10)
    assert r.liquidation is None
    assert change(r) == pytest.approx(-825 - fee(short, 9_200))
    if not short:
        assert change(r) == pytest.approx(-829.14, abs=0.005)


def test_a_stop_whose_slippage_alone_crosses_the_liquidation_is_one(tmp_path: Path) -> None:
    # La vela solo toca el stop, 2 USD por encima de la liquidación (9 118,48 con lo que costó
    # entrar: 9 120), y los 5 pb lo dejan más allá. La vela sola no la liquidaba.
    entry = 10_000 * (0.00015 + FEE)
    liq = (9_000 + entry) / (1 - 0.0125)
    trigger = round(liq + 2, 2)
    candle = (10_000, 10_000, trigger, 9_300)
    r = stops_run(tmp_path, "BUY 1.00000;" + stop(trigger, 8_200), candle, leverage=10)
    assert r.liquidation is not None and not r.liquidation["backstop"]
    assert r.liquidation["price"] == pytest.approx(liq)
    # La distancia, al precio al que se habría llenado: negativa, como la de toda liquidación.
    assert r.trades.liq_distance_worst.iloc[0] == pytest.approx(1 - liq / (trigger * 0.9995))
    assert r.equity.liq_distance_worst.iloc[-1] == r.trades.liq_distance_worst.iloc[0]


def slide(start: int, end: int, step: int = 10) -> list[Ohlc]:
    """Da el tramo recto de `start` a `end` en velas de `step`: la vela gruesa, minuto a minuto."""
    way = 1 if end > start else -1
    prices = [float(p) for p in range(start, end + way, way * step)]
    return [(a, max(a, b), min(a, b), b) for a, b in pairwise(prices)]


@pytest.mark.parametrize(
    ("plan", "low", "before", "now", "fine"),
    [
        # El stop cierra todo. Con la mitad del sobrepaso iría a 9 100, más allá de la liquidación
        # (9 120): la posición perdía su margen y la compra de 9 250 no llegaba a nada. Con velas
        # finas sale a 9 295 y son los 2 BTC de esa compra los que pierden: 700. Vale lleno justo
        # antes de liquidarse: 9 994 − 880 − 4,19 − 2,78 − 700.
        (stop(9_300, 8_300) + ";BUY 2.00000 @ 9250", 8_900, 9_000, 8_407.04, 8_582.39),
        # Lo mismo cerrando la mitad: lleno justo antes de liquidarse, entra la compra de 9 250 y
        # son 1,5 BTC a 9 500 los que bajan a 8 900: 9 994 − 350 − 90 − 2,09 − 1,39 − 900.
        (
            stop(9_300, 8_300, "0.50000") + ";BUY 1.00000 @ 9250",
            8_900, 9_000, 8_650.52, 8_738.20,
        ),
        # La mitad, más arriba: los 350 por BTC que se desliza salen con lo cerrado y la otra mitad
        # aguanta. 9 994 − 250 − 175 − 2,14 − 1,42 − 1 250. Cargados al resto, como hasta la 3e, se
        # liquidaba antes de la compra (9 372) o, con el stop a 9 495,25, después (8 427).
        (
            stop(9_500, 8_300, "0.50000") + ";BUY 1.00000 @ 9450",
            8_800, 9_372, 8_315.45, 8_488.07,
        ),
    ],
    ids=["whole", "half", "half-that-holds"],
)  # fmt: skip
@both_sides
def test_a_liquidation_caused_by_the_slippage_of_a_stop_spares_nothing(
    tmp_path: Path, plan: str, low: int, before: float, now: float, fine: float, short: bool
) -> None:
    # Los siete casos de las semillas con stops ya puestos (3d). En isolated, a 10x: lo que se
    # desliza un stop en una vela grande liquida la posición, que solo pierde su margen, y las
    # límites de más allá, que perdían más, no llegaban a llenarse.
    plan = "BUY 1.00000;" + plan
    candle = (10_000, 10_000, low, low)
    whole = stops_run(tmp_path / "one", plan, candle, short=short, leverage=10)
    parts = stops_run(tmp_path / "many", plan, *slide(10_000, low), short=short, leverage=10)
    got, true = whole.equity.equity.iloc[-1], parts.equity.equity.iloc[-1]
    assert got < true + 0.01 and true < before
    assert "LIMIT" in set(whole.fills.order_type)
    if not short:
        assert (got, true) == (pytest.approx(now, abs=0.01), pytest.approx(fine, abs=0.01))


@both_sides
def test_two_stops_that_rest_leave_less_than_their_fine_candles(
    tmp_path: Path, short: bool
) -> None:
    # Otra semilla (11470 a 10x, 3d), con tolerancias de 50 USD. 2 BTC a 10 000, 1 más a 9 900 que
    # la apertura salta, y dos stops de 2, a 9 880 y a 9 470. La vela abre en 9 700, baja a 9 270,
    # sube a 9 870 y vuelve. Con la mitad del sobrepaso, los dos pasan de su tolerancia, descansan y
    # cierran todo a la vuelta, en 9 420 y 9 830: 8 752,21 USD. En velas de 10 USD, el segundo sí se
    # llena, en 9 465,27, y el BTC que queda sale en 9 830: 8 837,05. (Hasta la 3e lo que costaba
    # cerrar los 2 salía del margen de ese BTC, que se liquidaba: 8 444,48.)
    plan = "BUY 2.00000;BUY 1.00000 @ 9900;"
    plan += stop(9_880, 9_830, "2.00000") + ";" + stop(9_470, 9_420, "2.00000")
    candle = (9_700, 9_870, 9_270, 9_270)
    down = [*slide(9_700, 9_270), *slide(9_270, 9_870), *slide(9_870, 9_270)]
    up = [*slide(9_700, 9_870), *slide(9_870, 9_270)]
    whole = stops_run(tmp_path / "one", plan, candle, short=short, leverage=10)
    got = whole.equity.equity.iloc[-1]
    for name, rows in {"down": down, "up": up}.items():
        parts = stops_run(tmp_path / name, plan, *rows, short=short, leverage=10)
        assert got < parts.equity.equity.iloc[-1]
        if name == "down" and not short:
            assert parts.equity.equity.iloc[-1] == pytest.approx(8_837.05, abs=0.01)
    if not short:
        assert got == pytest.approx(8_752.21, abs=0.01)


@both_sides
def test_a_stop_that_rests_and_one_that_liquidates_are_seen_filled_near_their_triggers(
    tmp_path: Path, short: bool
) -> None:
    # 2 BTC a 10 000 a 10x, un stop de 1 a 9 700 con 10 USD de tolerancia, otro de 1 a 9 300 con un
    # 10 % y una compra de 5 a 9 100; la vela baja a 8 800. Con la mitad del sobrepaso, el primero
    # descansa y el segundo llega a 9 050, más allá de la liquidación: se pierden 2 000 y la compra
    # no se llena. Llenos en su límite, liquida el segundo; justo antes de liquidarse, descansa el
    # primero. Solo cerca de su disparo cierran los dos y se llena la compra, que pierde más, igual
    # que en velas de 10 USD (sesión principal, 2026-12-28: pidió el caso que lo justificase).
    plan = "BUY 2.00000;BUY 5.00000 @ 9100;"
    plan += stop(9_700, 9_690) + ";" + stop(9_300, 8_370)
    candle = (10_000, 10_000, 8_800, 8_800)
    whole = stops_run(tmp_path / "one", plan, candle, short=short, leverage=10)
    parts = stops_run(tmp_path / "ten", plan, *slide(10_000, 8_800), short=short, leverage=10)
    assert whole.liquidation is None and list(whole.fills.order_type).count("STOP_LIMIT") == 2
    got = whole.equity.equity.iloc[-1]
    assert got == pytest.approx(7_459.88 if short else 7_463.12, abs=0.01)
    assert got <= parts.equity.equity.iloc[-1] + 0.01


class Seed(NamedTuple):
    """Una semilla de las sondas de los stops: órdenes a las 00:15 y la vela de 01:00 a 01:15."""

    leverage: float
    plan: str
    points: tuple[float, ...]  # por dónde pasa la vela, subiendo antes
    on_fill: str = ""
    mode: str = "isolated"


# Las que salían mejores con los stops ya puestos, hasta un 19,86 % de la cuenta. Las dos últimas,
# que cierran solo una parte (11073 y 10213), con el margen isolated medido (3e): cuánto le queda a
# la otra ya no depende de lo deslizado.
KINDER = {
    11073: Seed(
        20,
        "SELL 5.57406;BUY 2.78703 STOP 10018.18 11020.00;BUY 5.57406 STOP 10240.99 11265.09;"
        "BUY 27.87030 TAKE 9968.38 10965.22;BUY 2.84223 @ 9631;SELL 10.48450 @ 10112;"
        "SELL 10.35280 @ 10465",
        (10_000, 10_563, 9_493, 10_475),
    ),
    10509: Seed(
        5,
        "SELL 0.89769;BUY 0.89769 STOP 11417.51 12559.26;BUY 0.44884 TAKE 9663.33 10629.66;"
        "BUY 0.12986 @ 7992;SELL 1.60196 @ 11458;SELL 2.00016 @ 12715;BUY 1.10227 @ 7445;"
        "BUY 2.20859 @ 7660",
        (10_657, 13_344, 10_657, 12_799),
    ),
    11279: Seed(
        20,
        "SELL 4.51251;BUY 22.56255 STOP 10013.67 11015.04;BUY 22.56255 STOP 10558.69 11614.56;"
        "BUY 4.51251 TAKE 9638.13 10601.94;SELL 3.76388 @ 10477;BUY 8.76681 @ 9707;"
        "BUY 1.86511 @ 9636",
        (10_267, 10_929, 9_691, 10_605),
    ),
    10234: Seed(
        40,
        "SELL 8.64998;BUY 4.32499 STOP 10313.21 11344.53;BUY 4.32499 STOP 10041.11 11045.22;"
        "BUY 8.64998 TAKE 9910.34 10901.37;BUY 13.91566 @ 9724;BUY 11.02498 @ 9827;"
        "BUY 12.15558 @ 9835;SELL 20.48526 @ 10080",
        (10_000, 10_310, 10_000, 10_239),
    ),
    10213: Seed(
        10,
        "BUY 0.72044;SELL 3.60220 STOP 8899.82 8009.84;SELL 0.36022 STOP 9850.07 8865.06;"
        "BUY 1.05220 @ 9433",
        (9_714, 9_714, 8_800),
    ),
    10619: Seed(
        20,
        "SELL 3.06456;BUY 15.32280 STOP 10584.78 11643.26;BUY 15.32280 STOP 10444.08 11488.48;"
        "SELL 7.31452 @ 10451;SELL 5.95792 @ 10221",
        (10_164, 10_751, 10_164, 10_751),
    ),
    10723: Seed(
        3,
        "SELL 0.37454;BUY 0.18727 STOP 10763.26 11839.58;BUY 0.18727 STOP 11544.42 12698.86;"
        "BUY 0.37454 TAKE 5876.79 6464.47;BUY 0.10094 @ 8795;SELL 0.36815 @ 13986;"
        "BUY 0.73205 @ 7992;SELL 0.43496 @ 14473",
        (10_975, 15_544, 10_975, 15_544),
    ),
    # Esta, bajada de 20x a 10x: un stop de tolerancia estrecha que descansaba.
    11470: Seed(
        10,
        "SELL 2.41043;BUY 2.41043 STOP 10121.06 10171.66;BUY 2.41043 STOP 10532.39 10585.06;"
        "BUY 12.05215 TAKE 9763.11 9811.93;SELL 1.01087 @ 10090;BUY 5.08193 @ 9795;"
        "BUY 2.19750 @ 9696;BUY 2.22422 @ 9945",
        (10_293, 10_730, 10_131, 10_730),
    ),
}
# Las que fallaban: "index -1 is out of bounds" y, la última, "1 position cycles".
BROKEN = {
    20157: Seed(
        20,
        "SELL 7.31288;BUY 7.31288 STOP 10456.38 11502.02;BUY 7.31288 TAKE 9581.72 10539.90;"
        "BUY 15.94277 @ 9869;BUY 9.36242 @ 9853;SELL 8.25342 @ 10063",
        (10_285, 10_952, 9_641),
        "BUY 36.56440 STOP 10376.02 11413.62",
        "cross",
    ),
    10108: Seed(
        40,
        "SELL 18.08073;BUY 9.04036 STOP 10028.63 10078.77;BUY 9.04036 TAKE 9878.52 9927.91;"
        "SELL 3.30075 @ 10091;SELL 35.74007 @ 10221;BUY 2.32584 @ 9724;BUY 35.66331 @ 9807",
        (10_000, 10_154, 9_788),
        "BUY 90.40365 STOP 10285.94 10337.37",
    ),
    11202: Seed(
        20,
        "SELL 4.27105;BUY 21.35525 STOP 10035.40 10085.58;BUY 2.13552 TAKE 9927.42 9977.06;"
        "SELL 4.24573 @ 10541;SELL 6.32793 @ 10104;BUY 8.50227 @ 9649;SELL 7.42522 @ 10705;"
        "BUY 4.67408 @ 9805",
        (10_000, 10_533, 9_409),
        "BUY 21.35525 STOP 10612.27 10665.33",
    ),
    10350: Seed(
        40,
        "SELL 28.75357 @ 10188;BUY 14.49061 @ 9971",
        (9_952, 10_213, 9_773, 10_213),
        "BUY 143.76785 STOP 10089.74 10140.19",
    ),
}


def seed_runs(tmp_path: Path, seed: Seed) -> tuple[runner.Result, list[runner.Result]]:
    """Corre la vela de 15m de un hueco, y su 1m subiendo antes y, si no es la misma, bajando."""
    start, high, low, *rest = seed.points
    end = rest[0] if rest else low
    candle, ways = (start, high, low, end), [seed.points]
    if start not in (high, low):
        ways.append((start, low, high) if end == high else (start, low, high, end))
    quarters = [FLAT] * 4 + [candle] + [flat(end)] * 7
    ones = {m: flat(10_000.0 if m < 60 else end) for m in range(180)}
    hole = {m: c for m, c in ones.items() if not 60 <= m < 75}
    runs = []
    for n, minutes in enumerate([hole, *(ones | path_minutes(way) for way in ways)]):
        cfg = quarters_config(quarters_catalog(tmp_path / str(n), quarters, minutes), ())
        cfg = dataclasses.replace(
            cfg,
            account=dataclasses.replace(cfg.account, leverage=seed.leverage, margin_mode=seed.mode),
            strategy=config.Strategy(
                f"{__name__}:Protected", {"orders": (seed.plan,), "on_fill": seed.on_fill}
            ),
        )
        runs.append(incubation_run(cfg))
    return runs[0], runs[1:]


@pytest.mark.parametrize("seed", [*KINDER, *BROKEN])
def test_the_seeds_that_failed(tmp_path: Path, seed: int) -> None:
    # Enteras, como salieron de las sondas (3 800 escenarios forzados; docs/backtest.md). Las
    # reducidas, con sus cuentas, en los tests de alrededor.
    case = (KINDER | BROKEN)[seed]
    gap, fine = seed_runs(tmp_path, case)
    better = gap.equity.equity.iloc[-1] - min(r.equity.equity.iloc[-1] for r in fine)
    assert better <= 0.01
    assert (gap.liquidation is not None) == gap.trades.liquidated.any()
    if gap.trades.closed.all():
        assert gap.trades.net_pnl.sum() == pytest.approx(gap.equity.equity.iloc[-1] - 10_000)


@both_sides
@pytest.mark.parametrize("stops_first", [True, False], ids=["two-stops", "at-market"])
def test_what_is_left_of_a_position_keeps_its_share_of_the_margin(
    tmp_path: Path, stops_first: bool, short: bool
) -> None:
    # A 1x, donde nada debería liquidarse. Dos stops de medio, redondeados a su lote, dejan 0,00001
    # BTC, y una venta a mercado de casi todo, igual. Le quedan sus 10 centavos de margen, y el run
    # sigue. Hasta la 3e, lo que costaba cerrar lo demás salía de ellos: −0,68 y −0,89, y se
    # liquidaba.
    row = (10_000, 10_000, 9_990, 9_995)
    halves = ";".join(stop(px, 9_000, "0.08214") for px in (9_999.42, 9_999.03))
    plans = ("BUY 0.16429;" + halves,) if stops_first else ("BUY 0.16429", "SELL 0.16428")
    r = stops_run(tmp_path, plans, row, FLAT, FLAT, short=short, leverage=1)
    assert r.liquidation is None and abs(r.equity.position.iloc[-1]) == 1e-05
    assert r.equity.isolated_margin.iloc[-1] == pytest.approx(0.0999, abs=1e-4)
    if not short:
        equity = 9_997.33 if stops_first else 9_997.21
        assert r.equity.equity.iloc[-1] == pytest.approx(equity, abs=0.005)


def test_a_jump_over_a_stop_a_tick_from_the_liquidation_changes_almost_nothing(
    tmp_path: Path,
) -> None:
    # Un minuto de verdad (15-dic-2026, 10:34; precios en base 10 000), a 3x y con la posición
    # llevada a posta casi a su liquidación. El stop cierra medio, a 10 002,21, y la liquidación
    # está en 10 007,48. En segundos, el precio saltó de 10 001,10 a 10 002,87: el stop sale más
    # allá y se liquida todo, 7 960,56 USD. En 1m sale con sus 5 pb, a 10 007,21, 27 centavos antes;
    # pero el resto liquida casi donde antes, en 10 005,26, y el minuto llega a 10 009,49: 7 962,25.
    # Hasta la 3e, el 1m daba 8 421,56, un 4,61 % mejor: el peor de los 5 004 minutos de
    # docs/backtest.md.
    plan = ("SELL 0.84442", "BUY 0.42221 STOP 10002.21 11002.43")
    start = flat(7_602.85), flat(10_000.0)
    minute = (10_000.0, 10_009.49, 10_000.0, 10_001.10)
    seconds = (10_000.0, 10_001.10, 10_000.0, 10_000.88), (10_002.87, 10_009.49, 10_001.1, 10_001.1)
    got = []
    for name, rows in (("minute", [minute]), ("seconds", seconds)):
        cfg = run_config(ohlc_catalog(tmp_path / name, [*start, *rows]), 3, 1, 1.5)
        cfg = dataclasses.replace(
            cfg,
            account=dataclasses.replace(cfg.account, margin_mode="isolated"),
            strategy=config.Strategy(f"{__name__}:Protected", {"orders": plan}),
        )
        got.append(runner.simulate(runner.prepare(cfg), name, T0).equity.equity.iloc[-1])
    assert got == [pytest.approx(7_962.25, abs=0.01), pytest.approx(7_960.56, abs=0.01)]


@both_sides
@both_modes
def test_a_stop_of_fixed_size_leaves_what_the_limits_added(
    tmp_path: Path, short: bool, mode: str
) -> None:
    # 0,5 a 10 000, otra compra de 0,5 a 9 800 y un stop de 0,5 a 9 750, con la vela hasta 9 700:
    # bajando se llena la compra (1 BTC a 9 900) y el stop cierra solo medio, a 9 725.
    plan = "BUY 0.50000;BUY 0.50000 @ 9800;" + stop(9_750, 8_775, "0.50000")
    r = stops_run(tmp_path, plan, (10_000, 10_000, 9_700, 9_800), short=short, mode=mode)
    assert list(r.fills.order_type) == ["MARKET", "LIMIT", "STOP_LIMIT"]
    closed = 0.5 * -175 - fee(short, 9_750, qty=0.5)
    left = 0.5 * -100 - fee(short, 9_800, MAKER, qty=0.5)
    assert change(r) == pytest.approx(closed + left)
    assert abs(r.equity.position.iloc[-1]) == 0.5
    assert r.trades.mae.iloc[0] == pytest.approx(-175)  # 1 BTC hasta 9 725; medio, hasta 9 700


@both_sides
def test_the_stop_of_a_whole_grid_closes_all_of_it(tmp_path: Path, short: bool) -> None:
    # El mismo, del tamaño de la rejilla llena desde el principio: cierra lo que haya (nota de B1).
    plan = "BUY 0.50000;BUY 0.50000 @ 9800;" + stop(9_750, 8_775, "5.00000")
    r = stops_run(tmp_path, plan, (10_000, 10_000, 9_700, 9_800), short=short)
    costs = fee(short, 9_750) + fee(short, 9_800, MAKER, qty=0.5)
    assert change(r) == pytest.approx(-175 - costs)
    last = r.fills.iloc[-1]
    assert (last.order_type, last.quantity) == ("STOP_LIMIT", 1.0)


@both_sides
def test_two_stops_close_in_the_order_of_their_prices(tmp_path: Path, short: bool) -> None:
    # A 9 950 y a 9 900, con mínimo en 9 880: 35 y 10 de deslizamiento.
    plan = "BUY 1.00000;" + stop(9_900, 8_910, "0.50000") + ";" + stop(9_950, 8_955, "0.50000")
    r = stops_run(tmp_path, plan, (10_000, 10_000, 9_880, 9_950), short=short)
    assert list(r.fills.price.iloc[1:]) == ([10_050, 10_100] if short else [9_950, 9_900])
    assert list(r.fills.slippage.iloc[1:]) == pytest.approx([17.5, 5.0])
    costs = fee(short, 9_950, qty=0.5) + fee(short, 9_900, qty=0.5)
    assert change(r) == pytest.approx(-0.5 * 85 - 0.5 * 110 - costs)


@both_sides
def test_the_limits_a_gap_jumps_fill_before_the_stop(tmp_path: Path, short: bool) -> None:
    # Abre en 9 700, por debajo de la compra (9 900) y del stop (9 800): se llena la compra y el
    # stop vende los 2 desde la apertura, a 9 690.
    plan = "BUY 1.00000;BUY 1.00000 @ 9900;" + stop(9_800, 8_820, "5.00000")
    r = stops_run(tmp_path, plan, (9_700, 9_750, 9_680, 9_700), short=short)
    assert list(r.fills.order_type) == ["MARKET", "LIMIT", "STOP_LIMIT"]
    costs = fee(short, 9_900, MAKER) + fee(short, 9_700, qty=2)
    assert change(r) == pytest.approx(2 * (9_690 - 9_950) - costs)


@both_sides
def test_the_other_leg_is_canceled_when_the_position_closes(tmp_path: Path, short: bool) -> None:
    # El take ya no vende nada, aunque la vela siguiente pase por él, y la estrategia ve antes el
    # fill que la cancelación, y la cancelación antes que el cierre de la posición.
    orders = "BUY 1.00000;" + stop() + TAKE
    rows = ((10_000, 10_020, 9_880, 9_950), (9_950, 10_200, 9_950, 10_000))
    r = stops_run(tmp_path, orders, *rows, short=short)
    assert list(r.tables["orders"].type) == ["MARKET", "STOP_LIMIT", "LIMIT_IF_TOUCHED"]
    assert list(r.tables["orders"].status) == ["FILLED", "FILLED", "CANCELED"]
    assert Protected.seen[-3:] == ["OrderFilled", "OrderCanceled", "PositionClosed"]
    assert r.equity.position.iloc[-1] == 0.0


@both_sides
def test_a_position_that_turns_loses_its_stops(tmp_path: Path, short: bool) -> None:
    # Una venta de 2 a 10 050 da la vuelta al largo de 1. Subiendo antes, el stop ya no está cuando
    # el precio baja; bajando antes, cierra el largo y la venta abre un corto de 2. Vale lo peor:
    # −105 y −4,46 del stop, y el corto de 2 a 10 050 en 10 060, −20 y su comisión.
    plan = "BUY 1.00000;SELL 2.00000 @ 10050;" + stop(9_900, 8_910)
    r = stops_run(tmp_path, plan, (10_000, 10_060, 9_890, 10_060), short=short)
    assert list(r.fills.order_type) == ["MARKET", "STOP_LIMIT", "LIMIT"]
    slip = 5.05 if short else 5.0  # el espejo, a 10 100: mandan los 5 pb
    costs = fee(short, 9_900) + fee(short, 10_050, MAKER, qty=2)
    assert change(r) == pytest.approx(-100 - slip - 20 - costs)
    # Sin tocar el stop, la vuelta lo cancela en el acto.
    r = stops_run(tmp_path / "up", plan, (10_000, 10_060, 9_950, 10_000), short=short)
    assert list(r.tables["orders"].status) == ["FILLED", "FILLED", "CANCELED"]
    assert abs(r.equity.position.iloc[-1]) == 1.0


@both_sides
def test_a_market_close_cancels_the_stops_too(tmp_path: Path, short: bool) -> None:
    plan = ("BUY 1.00000;" + stop(), "SELL 1.00000")
    r = stops_run(tmp_path, plan, FLAT, (10_000, 10_000, 9_800, 9_900), short=short)
    assert list(r.tables["orders"].status) == ["FILLED", "CANCELED", "FILLED"]
    assert len(r.fills) == 2


def test_a_reduce_only_limit_outlives_its_position(tmp_path: Path) -> None:
    # Las límites solo-reducir siguen esperando (St-1, sin decidir): el stop cierra, y la venta
    # reduce-only de encima se cancela al llegarle el precio, no antes.
    plan = "BUY 1.00000;SELLRO 1.00000 @ 10050;" + stop()
    rows: Sequence[Ohlc] = ((10_000, 10_020, 9_880, 9_950), (9_950, 10_060, 9_950, 10_000))
    r = stops_run(tmp_path, plan, rows[0])
    assert list(r.tables["orders"].status) == ["FILLED", "ACCEPTED", "FILLED"]
    r = stops_run(tmp_path / "later", plan, *rows)
    assert list(r.tables["orders"].status) == ["FILLED", "CANCELED", "FILLED"]
    assert len(r.fills) == 2


def test_a_stop_asks_for_no_margin(tmp_path: Path) -> None:
    # A 1x no cabe nada más, y el stop y el take entran; una compra después, no.
    orders = "BUY 0.99000;" + stop() + ";SELL 1.00000 TAKE 10100 10049.5;BUY 0.50000 @ 9950"
    r = stops_run(tmp_path, orders, FLAT, leverage=1)
    assert list(r.tables["orders"].status) == ["FILLED", "ACCEPTED", "ACCEPTED", "DENIED"]


def test_the_distance_to_liquidation_stops_at_the_stop(tmp_path: Path) -> None:
    # Con mínimo en 9 000 habría liquidado; cerrada a 9 400, nunca estuvo tan cerca. Se mide donde
    # se llenó: 9 800 menos los 400 que se deslizó, la mitad de los 800 que pasó la vela.
    orders, candle = "BUY 1.00000;" + stop(9_800, 8_820), (10_000, 10_000, 9_000, 9_100)
    r = stops_run(tmp_path, orders, candle, leverage=10)
    liq = (9_000 + 10_000 * (0.00015 + FEE)) / (1 - 0.0125)
    assert r.liquidation is None
    assert r.trades.liq_distance_worst.iloc[0] == pytest.approx((9_400 - liq) / 9_400)
    assert r.trades.mae.iloc[0] == pytest.approx(-600)


# La barra que abre la posición y en la que su stop ya tenía que vigilar: baja a 9 800 y vuelve.
DIP = (10_000.0, 10_010.0, 9_800.0, 9_950.0)


@both_sides
@both_modes
def test_the_stop_of_a_position_opened_in_the_bar_watches_the_rest_of_it(
    tmp_path: Path, short: bool, mode: str
) -> None:
    # Una compra a 9 900 y, al ver el fill, un stop a 9 850. El precio bajó a 9 800: se llena a
    # 9 825. Sin la regla, +48,52 sin realizar; con ella, −80,92.
    r = stops_run(
        tmp_path,
        "BUY 1.00000 @ 9900",
        DIP,
        FLAT,
        short=short,
        mode=mode,
        on_fill=stop(9_850, 8_865),
    )
    _, second = r.fills.itertuples()
    assert list(r.fills.ts_event) == [r.equity.ts.iloc[1]] * 2
    assert (second.order_type, second.liquidity_side) == ("STOP_LIMIT", "TAKER")
    assert second.slippage == pytest.approx(25)
    costs = fee(short, 9_900, MAKER) + fee(short, 9_850)
    assert change(r) == pytest.approx(-75 - costs)
    if not short:
        assert change(r) == pytest.approx(-80.92, abs=0.005)
    assert r.equity.position.iloc[1] == 0.0
    # El precio pudo ir a lo peor antes de que se llenase: la MAE se queda ahí.
    assert r.trades.mae.iloc[0] == pytest.approx(-100)


@both_sides
def test_a_new_stop_past_its_tolerance_fills_at_its_limit(tmp_path: Path, short: bool) -> None:
    # Con límite en 9 840 (se llenaría a 9 825): el cierre ya está del otro lado, así que se llenó.
    r = stops_run(tmp_path, "BUY 1.00000 @ 9900", DIP, short=short, on_fill=stop(9_850, 9_840))
    costs = fee(short, 9_900, MAKER) + fee(short, 9_850)
    assert change(r) == pytest.approx(-60 - costs)


@both_sides
@pytest.mark.parametrize("limit", [9_800.75, 8_865], ids=["0.5%", "10%"])
def test_a_new_stop_already_passed_by_the_fill_closes_there_whatever_its_tolerance(
    tmp_path: Path, limit: float, short: bool
) -> None:
    # Compra a 9 700 con el stop a 9 850: en vivo se rechaza y se cierra a mercado (revisor, M2).
    # Desde 9 700 y con la mitad de 10 de deslizamiento: −5 − 1,46 − 4,37 = −10,82. Con ±0,5 % se
    # llenaba en su límite, 9 800,75, mejor que cualquier precio de después del fill: +94,88.
    candle = (10_000, 10_000, 9_690, 9_900)
    on_fill = stop(9_850, limit)
    r = stops_run(tmp_path, "BUY 1.00000 @ 9700", candle, short=short, on_fill=on_fill)
    last = r.fills.iloc[-1]
    slip = 10_300 * 0.0005 if short else 5.0  # el espejo, a 10 300: mandan los 5 pb
    assert (last.price, last.slippage) == (10_300 if short else 9_700, pytest.approx(slip))
    costs = fee(short, 9_700, MAKER) + fee(short, 9_700)
    assert change(r) == pytest.approx(-slip - costs)
    if not short:
        assert change(r) == pytest.approx(-10.82, abs=0.005)


@both_sides
@pytest.mark.parametrize("limit", [9_840, 8_865], ids=["narrow", "wide"])
def test_a_new_stop_fires_from_the_open_if_the_bar_jumped_the_limit(
    tmp_path: Path, limit: float, short: bool
) -> None:
    # La vela abre en 9 820, más allá de la compra (9 900) y del stop: desde ahí, a 9 810, también
    # si su tolerancia acaba en 9 840.
    candle = (9_820, 9_960, 9_800, 9_950)
    r = stops_run(tmp_path, "BUY 1.00000 @ 9900", candle, short=short, on_fill=stop(9_850, limit))
    *_, last = r.fills.itertuples()
    assert last.price == pytest.approx(10_180 if short else 9_820)
    costs = fee(short, 9_900, MAKER) + fee(short, 9_820)
    assert change(r) == pytest.approx(-90 - costs)


@both_sides
def test_a_new_stop_that_the_bar_does_not_reach_waits(tmp_path: Path, short: bool) -> None:
    # Un tick antes del stop no pasa nada. Si la vela cierra más allá, el exchange lo rechaza:
    # `test_a_position_left_without_its_rejected_stop_fails_the_run`.
    candle = (10_000.0, 10_010.0, 9_850.01, 9_950.0)
    r = stops_run(tmp_path, "BUY 1.00000 @ 9900", candle, short=short, on_fill=stop(9_850, 8_865))
    assert len(r.fills) == 1 and abs(r.equity.position.iloc[-1]) == 1.0
    assert r.tables["orders"].status.iloc[-1] == "ACCEPTED"


def test_a_new_stop_that_comes_late_is_a_liquidation(tmp_path: Path) -> None:
    # A 10x, comprado a 9 900: liquida a 9 024,29. La vela baja justo al stop, 2 USD por encima, y
    # aguanta; los 5 pb del stop, no.
    liq = (9_900 - (990 - 9_900 * MAKER)) / (1 - 0.0125)
    trigger = round(liq + 2, 2)
    candle, on_fill = (10_000.0, 10_000.0, trigger, 9_500.0), stop(trigger, 8_200)
    r = stops_run(tmp_path, "BUY 1.00000 @ 9900", candle, FLAT, leverage=10, on_fill=on_fill)
    assert r.liquidation is not None and not r.liquidation["backstop"]
    assert r.liquidation["price"] == pytest.approx(liq)
    assert len(r.equity) == 2  # el run se para en esa misma barra


@pytest.mark.parametrize(
    ("mode", "leverage", "plan", "candle", "on_fill"),
    [
        # Semilla 20157, en cross: un corto que crece y se liquida al subir. La compra de 16 no la
        # llenó la barra: sin él, dejaba un largo de 1.
        (
            "cross", 20, "SELL 7.00000;SELL 8.00000 @ 10060;BUY 16.00000 @ 9870",
            (10_000, 10_950, 9_640, 9_640), "BUY 15.00000 STOP 10380 11410",
        ),
        # 10108, en isolated: a mercado, no de backstop.
        (
            "isolated", 40, "SELL 18.00000;SELL 3.00000 @ 10090;BUY 35.00000 @ 9810",
            (10_000, 10_150, 9_790, 9_790), "BUY 21.00000 STOP 10200 10250",
        ),
        # 11202: le dan la vuelta entre dos compras.
        (
            "isolated", 20,
            "SELL 4.00000;SELL 6.00000 @ 10100;BUY 8.00000 @ 9650;BUY 5.00000 @ 9800",
            (10_000, 10_530, 9_410, 9_410), "BUY 10.00000 STOP 10610 10660",
        ),
        # 10350: la liquidada se abrió en esa misma barra. Fallaba con otro mensaje: "the module saw
        # 1 position cycles and Nautilus reports 2".
        (
            "isolated", 40, "BUY 14.00000 @ 9970;SELL 28.00000 @ 10190",
            (9_950, 10_210, 9_770, 10_210), "SELL 14.00000 STOP 9700 9600",
        ),
        # Y sin ningún stop: la estrategia repone una límite, como un grid.
        (
            "isolated", 40, "BUY 14.00000 @ 9970;SELL 28.00000 @ 10190",
            (9_950, 10_210, 9_770, 10_210), "BUY 0.10000 @ 9000",
        ),
    ],
    ids=["seed-20157", "seed-10108", "seed-11202", "seed-10350", "no-stops"],
)  # fmt: skip
@both_sides
def test_what_the_engine_opens_after_a_liquidation_did_not_happen(
    tmp_path: Path, mode: str, leverage: int, plan: str, candle: Ohlc, on_fill: str, short: bool
) -> None:
    # La estrategia responde a un fill de la barra que la liquida. Su orden queda en camino, y al
    # vaciarla el motor llena también la límite que la barra dejó sin llenar: abre otra posición con
    # la fecha de la liquidación. Tumbaba el run al montar `trades`.
    r = stops_run(
        tmp_path, plan, candle, FLAT, short=short, leverage=leverage, mode=mode, on_fill=on_fill
    )
    orders = r.tables["orders"]
    assert r.liquidation is not None and r.liquidation["after_fills"]
    assert set(orders[orders.after_liquidation].status) == {"FILLED"}  # lo que no ocurrió
    assert not set(orders[orders.after_liquidation].index) & set(r.fills.client_order_id)
    (trade,) = r.trades.itertuples()
    assert trade.liquidated and trade.side == ("long" if r.liquidation["position"] > 0 else "short")
    assert trade.quantity == abs(r.liquidation["position"])
    assert trade.exit_px == r.liquidation["price"]
    assert trade.net_pnl == pytest.approx(r.equity.equity.iloc[-1] - 10_000)
    assert len(r.equity) == 2


@pytest.mark.parametrize("snapshot", [False, True])
def test_a_new_stop_can_liquidate_in_the_first_minute(tmp_path: Path, snapshot: bool) -> None:
    # La liquidación de arriba no llega en el recorrido de la vela sino al acabarla (`process`), y
    # aquí en el primer minuto en que puede: el que sigue a la primera barra, a mitad de la
    # siguiente. En la primera no hay nada esperando: Nautilus arranca a la estrategia a su cierre.
    liq = (9_900 - (990 - 9_900 * MAKER)) / (1 - 0.0125)
    trigger = round(liq + 2, 2)
    dip = (10_000.0, 10_000.0, trigger, 9_500.0)
    minutes = {m: flat(10_000.0 if m < 15 else 9_500.0) for m in range(45)} | {15: dip}
    path = quarters_catalog(tmp_path, [FLAT, dip, flat(9_500.0)], minutes)
    cfg = quarters_config(path, (), 10)
    params = {"orders": ("BUY 1.00000 @ 9900",), "on_fill": stop(trigger, 8_200)}
    cfg = dataclasses.replace(
        cfg,
        account=dataclasses.replace(cfg.account, margin_mode="isolated"),
        strategy=config.Strategy(f"{__name__}:Protected", params),
    )
    r = runner.simulate(runner.prepare(cfg), "first", T0, snapshot=snapshot)
    assert r.liquidation is not None and r.liquidation["price"] == pytest.approx(liq)
    left, end = r.liquidation["equity"], T0 + pd.Timedelta("16min")
    rows = [[T0 + pd.Timedelta("15min"), 0.0, 10_000.0], [end, 0.0, left]]
    assert r.equity[["ts", "position", "equity"]].values.tolist() == rows
    (trade,) = r.trades.itertuples()
    assert trade.liquidated and trade.equity_at_open == 10_000
    assert trade.net_pnl == pytest.approx(left - 10_000)
    assert trade.mae == pytest.approx(liq - 9_900)
    assert list(r.fills.order_type) == ["LIMIT", "LIQUIDATION"]
    assert r.extra_metrics["limits_skipped"] == 0 and r.extra_metrics["stops_sent_on_fills"] == 1
    assert "limits_skipped" not in {w["code"] for w in r.warnings}
    out = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, 10, r.liquidation)
    assert out["liquidated"] and out["liquidation_distance_worst"] < 0
    if snapshot:
        photo = r.snapshot
        assert photo is not None and (photo.position, photo.orders) == (None, ())
        assert (photo.ts, photo.equity) == (end, left)
        assert paper.photo_at(r, end) == paper.photo_of(photo)


@both_sides
@both_modes
@pytest.mark.parametrize("on_the_fill", [False, True], ids=["at-the-close", "on-the-fill"])
def test_a_new_stop_leaves_alone_what_is_bought_at_the_close(
    tmp_path: Path, on_the_fill: bool, short: bool, mode: str
) -> None:
    # 0,2 comprados a 9 900 dentro de la vela, que baja a 9 040, y 0,7 más a mercado a su cierre, a
    # 10 000: esos no vieron la caída. A 10x, los 0,2 aguantan hasta 9 024 y el stop de 9 050 los
    # cierra a 9 045: −172,11. Antes contaba los 0,9 juntos: el enviado al ver el fill los vendía
    # todos, y en isolated los liquidaba, −898,00.
    # El segundo stop ya no tiene nada que cerrar en esta vela.
    protect = stop(9_050, 8_200) + ";" + stop(9_045, 8_100)
    plans = "BUY 0.20000 @ 9900", "BUY 0.70000" + ("" if on_the_fill else ";" + protect)
    dip = (10_000, 10_000, 9_040, 10_000)
    r = stops_run(
        tmp_path, plans, dip, FLAT, short=short, leverage=10, mode=mode,
        on_fill=protect if on_the_fill else "",
    )  # fmt: skip
    assert r.liquidation is None
    assert list(r.fills.order_type) == ["LIMIT", "MARKET", "STOP_LIMIT"]
    assert abs(r.equity.position.iloc[-1]) == pytest.approx(0.7)
    slip = max(5.0, 0.0005 * (10_950 if short else 9_050))
    lost = 0.2 * (850 + slip + fee(short, 9_900, MAKER) + fee(short, 9_050))
    assert change(r) == pytest.approx(-lost - 0.7 * (1.5 + fee(short, 10_000)))
    if not short:
        assert lost == pytest.approx(172.11, abs=0.005)


@both_modes
def test_the_stop_that_answers_a_new_one_waits_also_at_the_end_of_the_data(
    tmp_path: Path, mode: str
) -> None:
    # Un stop chico salta al enviarlo, y la estrategia le responde con otro, que con esta vela
    # liquidaría (2 USD por encima de la liquidación, y sus 5 pb). Llega al exchange una barra
    # después; pero al acabar los datos Nautilus lo vacía en el mismo instante, y saltaba con la
    # vela de antes: el AccountError salía del motor y tumbaba el run. Ahora da lo mismo que uno más
    # largo.
    trigger = round((9_900 - (990 - 9_900 * MAKER)) / (1 - 0.0125) + 2, 2)
    candle = (10_000.0, 10_000.0, trigger, 9_500.0)
    got = [
        stops_run(
            tmp_path / str(n), "BUY 1.00000 @ 9900", candle, *[flat(9_500)] * n, leverage=10,
            mode=mode, on_fill=stop(9_084, 8_200, "0.10000"), then=stop(trigger, 8_200),
            strategy=f"{__name__}:Leaves",
        )
        for n in (0, 1)
    ]  # fmt: skip
    for r in got:
        assert r.liquidation is None
        assert list(r.fills.order_type) == ["LIMIT", "STOP_LIMIT", "MARKET"]
    assert got[0].equity.equity.iloc[-1] == pytest.approx(got[1].equity.equity.iloc[-1])
    assert got[0].equity.ts.is_unique


@pytest.mark.parametrize(("more", "left"), [("", 9_823.48), ("BUY 0.70000", 9_102.0)])
def test_known_limit_a_new_stop_that_comes_late_liquidates_also_what_is_bought_at_the_close(
    tmp_path: Path, more: str, left: float
) -> None:
    # Revisor final, m1. 0,2 BTC a 9 900 a 10x, y su stop a 2 USD de la liquidación, en 9 026,29:
    # con sus 5 pb llega tarde. Se pierde su margen; pero si al cierre se compraron 0,7 más, también
    # el suyo, aunque la vela no los vio. Pesimista.
    at = 9_026.29
    r = stops_run(tmp_path, ("BUY 0.20000 @ 9900", more), (10_000, 10_000, at, 10_000), FLAT,
                  leverage=10, on_fill=stop(at, 8_200))  # fmt: skip
    assert r.liquidation is not None and r.liquidation["position"] == (0.9 if more else 0.2)
    assert r.equity.equity.iloc[-1] == pytest.approx(left, abs=0.01)


def test_known_limit_a_new_stop_fills_from_the_last_limit_and_not_from_the_one_it_answers(
    tmp_path: Path,
) -> None:
    # Revisor final, m2. El stop responde a la compra de 9 900, pero la vela llena después otra a
    # 9 800, y se supone que el precio estaba ya ahí: vende a 9 795 y no a 9 845. Pesimista.
    plan = "BUY 1.00000 @ 9900;BUY 1.00000 @ 9800"
    whole = stops_run(tmp_path / "one", plan, (10_000, 10_000, 9_790, 9_950), flat(9_950),
                      on_fill=stop(9_850, 8_865))  # fmt: skip
    parts = ((10_000, 10_000, 9_895, 9_895), (9_895, 9_895, 9_845, 9_845),
             (9_845, 9_845, 9_790, 9_790), (9_790, 9_950, 9_790, 9_950))  # fmt: skip
    fine = stops_run(tmp_path / "four", plan, *parts, on_fill=stop(9_850, 8_865))
    got = [r.equity.equity.iloc[-1] - 10_000 for r in (whole, fine)]
    assert got == [pytest.approx(37.64, abs=0.01), pytest.approx(87.69, abs=0.01)]


@both_sides
def test_a_new_take_does_not_fire_in_the_bar(tmp_path: Path, short: bool) -> None:
    # La vela pasó por 10 005 antes de la compra, no después: no se sabe, así que no se cobra.
    on_fill = "SELL 1.00000 TAKE 10005 9955"
    r = stops_run(tmp_path, "BUY 1.00000 @ 9900", DIP, short=short, on_fill=on_fill)
    assert len(r.fills) == 1 and r.tables["orders"].status.iloc[-1] == "ACCEPTED"


@both_sides
@both_modes
def test_the_new_stop_of_a_position_that_grew_covers_what_it_added(
    tmp_path: Path, short: bool, mode: str
) -> None:
    # El contraejemplo del revisor (B1). Medio BTC a 10 000 con su stop de medio a 9 850 y otra
    # compra de medio a 9 900; al ver el fill, un stop del total. La vela baja a 9 800 y cierra en
    # 9 980. El viejo cierra medio a 9 825; el otro medio se quedaba abierto, y sin costes salía a
    # −47,5. Con el nuevo, que ya estaba puesto al pasar por 9 850, −125.
    plan = "BUY 0.50000;BUY 0.50000 @ 9900;" + stop(9_850, 8_865, "0.50000")
    r = stops_run(
        tmp_path, plan, (10_000, 10_010, 9_800, 9_980), short=short, mode=mode,
        on_fill=stop(9_850, 8_865),
    )  # fmt: skip
    assert list(r.fills.order_type) == ["MARKET", "LIMIT", "STOP_LIMIT", "STOP_LIMIT"]
    assert list(r.fills.quantity) == [0.5] * 4
    costs = fee(short, 9_900, MAKER, qty=0.5) + fee(short, 9_850)
    # Las dos mitades: la de antes venía de 10 000 y la otra, de 9 900.
    assert change(r) == pytest.approx(-125 - costs)
    assert r.equity.position.iloc[1] == 0.0


@both_sides
@both_modes
def test_a_stop_sent_on_the_fill_closes_the_whole_position(
    tmp_path: Path, short: bool, mode: str
) -> None:
    # Un largo de 1 sin stop que crece 0,5 en la barra, y un stop de 1,5 al ver el fill (revisor,
    # M1). El precio llegó a 9 850 después de pasar por la compra: cierra todo, a 9 825.
    # −175 − 0,5 × 75 = −212,50; 0,74 de la compra y 6,65 del stop: −219,89.
    plan, on_fill = "BUY 1.00000;BUY 0.50000 @ 9900", stop(9_850, 8_865, "1.50000")
    r = stops_run(tmp_path / "one", plan, DIP, short=short, mode=mode, on_fill=on_fill)
    assert list(r.fills.quantity) == [1.0, 0.5, 1.5]
    costs = fee(short, 9_900, MAKER, qty=0.5) + fee(short, 9_850, qty=1.5)
    assert change(r) == pytest.approx(-175 - 0.5 * 75 - costs)
    if not short:
        assert change(r) == pytest.approx(-219.89, abs=0.005)
    # Con el fill en una vela y la caída en la siguiente, lo mismo.
    two = (10_000, 10_010, 9_890, 9_890), (9_890, 9_950, 9_800, 9_950)
    split = stops_run(tmp_path / "two", plan, *two, short=short, mode=mode, on_fill=on_fill)
    assert change(split, 2) == pytest.approx(change(r))
    assert split.fills.ts_event.iloc[-1] > r.fills.ts_event.iloc[-1]


@both_sides
def test_a_stop_sent_on_the_fill_closes_no_more_than_its_size(tmp_path: Path, short: bool) -> None:
    # El mismo, con un stop de 0,7: 0,8 siguen abiertos.
    r = stops_run(tmp_path, "BUY 1.00000;BUY 0.50000 @ 9900", DIP, FLAT, short=short,
                  on_fill=stop(9_850, 8_865, "0.70000"))  # fmt: skip
    assert list(r.fills.quantity) == [1.0, 0.5, 0.7]
    assert abs(r.equity.position.iloc[-1]) == pytest.approx(0.8)
    assert list(r.tables["orders"].status) == ["FILLED"] * 3


@both_sides
def test_a_stop_sent_on_a_fill_that_reduced_covers_only_what_the_limits_opened(
    tmp_path: Path, short: bool
) -> None:
    # Una compra de 0,5 a 9 900 que amplía y una venta de 0,25 a 10 005 que reduce, y el stop del
    # total al ver el segundo fill. El camino sube antes: en el largo, el segundo es la compra y lo
    # peor vino después, así que cierra los 1,25. En el corto es el que reduce, y el máximo pudo ser
    # antes de él: solo el 0,5 que se abrió.
    plan = "BUY 1.00000;BUY 0.50000 @ 9900;SELL 0.25000 @ 10005"
    on_fill = stop(9_850, 8_865, "5.00000")
    r = stops_run(tmp_path, plan, DIP, short=short, on_fill=on_fill, answers=2)
    order = [1.0, 0.5, 0.25, 0.5] if short else [1.0, 0.25, 0.5, 1.25]
    assert list(r.fills.quantity) == order
    assert abs(r.equity.position.iloc[-1]) == (0.75 if short else 0.0)


@both_sides
def test_a_stop_sent_at_the_close_only_fires_for_what_the_limits_opened(
    tmp_path: Path, short: bool
) -> None:
    # El mismo stop de 1,5, enviado al ver la barra acabada y no el fill: se llena 0,5 a 9 825 y el
    # resto espera. Más sería inventar un disparo sobre la posición de antes (B1).
    plan = ("BUY 1.00000;BUY 0.50000 @ 9900", stop(9_850, 8_865, "1.50000"))
    r = stops_run(tmp_path, plan, DIP, (9_950, 9_950, 9_840, 9_900), short=short)
    assert list(r.fills.quantity) == [1.0, 0.5, 0.5, 1.0]
    assert list(abs(r.equity.position)) == [1.0, 1.0, 0.0]
    # El precio medio es 9 966,67: 0,5 a 9 825 y 1 BTC que sigue, en 9 950.
    average = (10_000 + 0.5 * 9_900) / 1.5
    costs = fee(short, 9_900, MAKER, qty=0.5) + fee(short, 9_850, qty=0.5)
    pnl = 0.5 * (9_825 - average) + (9_950 - average)
    assert change(r) == pytest.approx(pnl - costs)
    # La vela siguiente toca el disparo y se llena lo que quedaba.
    assert list(r.tables["orders"].status) == ["FILLED"] * 3


@both_sides
def test_a_stop_sent_in_a_bar_without_fills_does_not_fire_in_it(
    tmp_path: Path, short: bool
) -> None:
    # La vela pasó por 9 850, pero el stop se envía al verla acabada: empieza en la siguiente.
    plan = ("BUY 1.00000", stop(9_850, 8_865))
    r = stops_run(tmp_path, plan, DIP, short=short)
    assert len(r.fills) == 1 and r.tables["orders"].status.iloc[-1] == "ACCEPTED"


@both_sides
def test_a_stop_moved_over_an_old_position_does_not_fire(tmp_path: Path, short: bool) -> None:
    # El fill de la barra reduce (0,5 a 10 005) y la estrategia pone un stop a lo que queda: la
    # vela pasó por él, pero la posición es la de antes.
    plan = "BUY 1.00000;SELL 0.50000 @ 10005"
    r = stops_run(tmp_path, plan, DIP, short=short, on_fill=stop(9_850, 8_865, "0.50000"))
    assert len(r.fills) == 2 and r.tables["orders"].status.iloc[-1] == "ACCEPTED"


@both_sides
def test_a_turn_counts_only_for_the_new_side(tmp_path: Path, short: bool) -> None:
    # Un corto de 0,5 y una compra de 1,5 a 9 900: queda un largo de 1, y eso es lo que cierra el
    # stop de 1,5.
    plan = "SELL 0.50000;BUY 1.50000 @ 9900"
    r = stops_run(tmp_path, plan, DIP, short=short, on_fill=stop(9_850, 8_865, "1.50000"))
    assert list(r.fills.quantity) == [0.5, 1.5, 1.0]
    costs = fee(short, 9_900, MAKER, qty=1.5) + fee(short, 9_850)
    assert change(r) == pytest.approx(0.5 * 100 - 75 - costs)


@both_sides
def test_a_market_position_has_no_bar_left_for_its_stop(tmp_path: Path, short: bool) -> None:
    # La entrada a mercado se llena al cierre: su stop, enviado a la vez, empieza en la siguiente.
    plan = ("", "BUY 1.00000;" + stop(9_850, 8_865))
    r = stops_run(tmp_path, plan, DIP, FLAT, short=short)
    assert len(r.fills) == 1 and r.tables["orders"].status.iloc[-1] == "ACCEPTED"


class Scenario(NamedTuple):
    """Unas órdenes al azar y los 15 minutos que las atraviesan, de 01:00 a 01:15."""

    plan: str
    on_fill: str
    minutes: tuple[Ohlc, ...]
    leverage: float
    mode: str


def scenario(seed: int, kind: str) -> Scenario:
    """Crea un escenario al azar: una posición con uno o dos stops y a veces un take.

    El precio es un paseo desde 10 000, de 12 pasos por minuto, y la tolerancia de los stops,
    ±0,5 % o ±10 %.

    :param kind: "alone", solo eso; "grid", con límites a los dos lados y a veces sin posición; y
        "answers", además, un stop que la estrategia envía al ver el primer fill de una límite.
    """
    rng, limits = random.Random(seed), kind != "alone"
    price, minutes = 10_000.0, []
    deviation = rng.choice([3e-4, 6e-4, 12e-4])
    for _ in range(15):
        ticks = [price]
        for _ in range(12):
            ticks.append(round(ticks[-1] * (1 + rng.gauss(0, deviation)), 2))
        minutes.append((ticks[0], max(ticks), min(ticks), ticks[-1]))
        price = ticks[-1]
    held = rng.choice([1, 1, -1, -1, 0] if limits else [1, -1])
    tolerance = rng.choice([0.005, 0.1])

    def protect(kind: str, side: int, away: float, size: str) -> str:
        """Un stop (`away` negativo) o un take de una posición del lado `side`."""
        trigger = 10_000 * (1 + side * away)
        closes = "SELL" if side > 0 else "BUY"
        return f"{closes} {size} {kind} {trigger:.2f} {trigger * (1 - side * tolerance):.2f}"

    plan, on_fill = [], ""
    if held:
        plan.append(f"{'BUY' if held > 0 else 'SELL'} 1.00000")
        for _ in range(rng.randint(1, 2)):
            size = rng.choice(["0.50000", "1.00000", "5.00000"])
            plan.append(protect("STOP", held, -rng.uniform(5e-4, 0.012), size))
        if rng.random() < 0.7:
            size = rng.choice(["0.50000", "1.00000", "5.00000"])
            plan.append(protect("TAKE", held, rng.uniform(1e-3, 0.012), size))
    if limits:
        for side in ("BUY", "SELL"):
            for _ in range(rng.randint(0, 3)):
                away = rng.uniform(5e-4, 0.012) * (-1 if side == "BUY" else 1)
                size = rng.choice(["0.50000", "1.00000"])
                plan.append(f"{side} {size} @ {10_000 * (1 + away):.2f}")
        if kind == "answers":
            on_fill = protect("STOP", held or 1, -rng.uniform(5e-4, 0.012), "5.00000")
    leverage, mode = rng.choice([10, 40]), rng.choice(["isolated", "cross"])
    return Scenario(";".join(plan), on_fill, tuple(minutes), leverage, mode)


def coarse_minus_fine(tmp_path: Path, case: Scenario) -> tuple[float, dict[str, runner.Result]]:
    """Da lo que la vela de 15m sale mejor que sus minutos, en equity a la 01:15, y los dos runs."""
    opens, highs, lows, closes = zip(*case.minutes, strict=True)
    candle = (opens[0], max(highs), min(lows), closes[-1])
    end = flat(closes[-1])
    ones = {m: FLAT if m < 60 else end for m in range(90) if not 60 <= m < 75}
    fine = ones | {60 + k: minute for k, minute in enumerate(case.minutes)}
    equity, runs = {}, {}
    for name, minutes in (("fine", fine), ("coarse", ones)):
        path = quarters_catalog(tmp_path / name, [*[FLAT] * 4, candle, end], minutes)
        cfg = quarters_config(path, (), case.leverage)
        cfg = dataclasses.replace(
            cfg,
            account=dataclasses.replace(cfg.account, margin_mode=case.mode),
            venue=dataclasses.replace(cfg.venue, slippage_bps=1.5),
            strategy=config.Strategy(
                f"{__name__}:Protected",
                {"orders": ("", "", "", case.plan), "on_fill": case.on_fill},
            ),
        )
        runs[name] = r = incubation_run(cfg)
        # Liquidado, la curva acaba ahí.
        until = r.equity[r.equity.ts <= T0 + pd.Timedelta(minutes=75)]
        equity[name] = until.equity.iloc[-1]
    return equity["coarse"] - equity["fine"], runs


@pytest.mark.parametrize("kind", ["alone", "grid"])
def test_a_coarse_candle_is_no_better_than_its_minutes_in_a_sample(
    tmp_path: Path, kind: str
) -> None:
    # Una muestra con semilla fija, no una garantía: en la larga (docs/backtest.md) alguna sale
    # mejor, y con "answers", bastantes más. Con la puerta de verdad: `runner.simulate` rechaza lo
    # que no se admite.
    fired = took = 0
    for seed in range(12):
        better, runs = coarse_minus_fine(tmp_path / str(seed), scenario(seed, kind))
        assert better <= 0.5, f"seed {seed}"
        fills = runs["coarse"].fills
        kinds = set() if fills.empty else set(fills.order_type)
        fired, took = fired + ("STOP_LIMIT" in kinds), took + ("LIMIT_IF_TOUCHED" in kinds)
    assert fired >= 3 and took  # que la muestra mira lo que dice


COUNTS = ["stops_filled", "takes_filled", "stops_missed", "stops_rejected"]
COARSE = [
    "coarse_stop_minutes",
    "coarse_stop_minutes_answered",
    "coarse_stops_filled",
    "coarse_takes_filled",
    "coarse_stops_pnl",
]


ANSWERS = "stops_sent_on_fills"
FIRST = "first_stop_sent_on_fill"
NAKED_ENDS = "positions_without_their_stop"
TRIPS = ["round_trips_past_stop", "round_trip_estimate", "round_trip_estimate_share"]


def counted(r: runner.Result) -> tuple[int, int]:
    """Los stops que envió un run y los que cuentan, de su línea del registro.

    Es la que lee `freeze`. Con alguno que cuente, y solo entonces, la línea dice cuál fue el
    primero.
    """
    line = trials.stops_sent(r)
    assert set(line) == {"stops_sent", ANSWERS, NAKED_ENDS} | ({FIRST} if line[ANSWERS] else set())
    assert line[NAKED_ENDS] == 0
    if line[ANSWERS]:
        assert line[FIRST].split(",")[0] in set(r.tables["orders"].client_order_id)
    return line["stops_sent"], line[ANSWERS]


def coarse(r: runner.Result) -> list[float]:
    """Lo que el run cuenta de sus stops y takes en velas gruesas, en el orden de `COARSE`."""
    naked = NAKED_ENDS, "first_position_without_its_stop"
    assert incubate.STOP_CONTEXT == (*COUNTS, *COARSE, ANSWERS, *naked, *TRIPS)
    return [r.extra_metrics[k] for k in COARSE]


@both_sides
@pytest.mark.parametrize(
    ("plan", "rows", "expected"),
    [
        ("BUY 1.00000;" + stop() + TAKE, [(10_000, 10_020, 9_880, 9_950)], [1, 0, 0, 0]),
        ("BUY 1.00000;" + stop() + TAKE, [(10_000, 10_110, 9_990, 10_000)], [0, 1, 0, 0]),
        # Pasa de su tolerancia y descansa; y si el precio vuelve, además se llena.
        ("BUY 1.00000;" + stop(), [(9_800, 9_810, 9_780, 9_790)], [0, 0, 1, 0]),
        ("BUY 1.00000;" + stop(), [(9_800, 9_810, 9_780, 9_790), FLAT], [1, 0, 1, 0]),
        # Rechazados: sin posición, y ya pasado (con otro puesto, el run sigue).
        (stop(), [FLAT], [0, 0, 0, 1]),
        (f"BUY 1.00000;{stop(9_000, 8_100)};{stop(10_050, 9_045)}", [FLAT], [0, 0, 0, 1]),
        # Dos fills de la misma orden cuentan una vez.
        (("BUY 1.00000;" + stop(qty="2.00000") + ";BUY 1.00000 @ 9840",),
         [(10_000, 10_000, 9_780, 9_990)], [1, 0, 1, 0]),
        ("BUY 1.00000;SELL 1.00000 TAKE 10100 9050", [FLAT], [0, 0, 0, 0]),
    ],
    ids=["stop", "take", "missed", "missed-and-back", "flat", "passed", "once", "waiting"],
)  # fmt: skip
def test_a_run_counts_what_became_of_its_stops_and_takes(
    tmp_path: Path, plan: str | tuple[str, ...], rows: list[Ohlc], expected: list[int], short: bool
) -> None:
    r = stops_run(tmp_path, plan, *rows, short=short)
    assert [r.extra_metrics[k] for k in COUNTS] == expected
    # Y avisa, siempre que haya enviado alguno, de que los dispara la vela.
    (found,) = [w["text"] for w in r.warnings if w["code"] == "stops_on_candles"]
    assert found == (
        "stops and takes triggered by the 1h candle, not by Hyperliquid's mark price, with a "
        "slippage measured on five weeks of it; inside a candle the price can have zigzagged "
        "between them, and then the run comes out better than it would have"
    )


def test_the_api_gives_what_a_run_keeps_of_its_stops(tmp_path: Path) -> None:
    # Lo que lee un agente sin navegador (docs/panel.md, "Leer el panel sin navegador").
    plan = f"BUY 1.00000;{stop()}{TAKE};BUY 1.00000 @ 9000"
    r = stops_run(tmp_path, plan, (10_000, 10_020, 9_880, 9_950))
    computed = metrics.compute(r.equity, r.trades, r.funding, 10_000.0, 3, r.liquidation)
    run_id = store.save(tmp_path / "runs", r, computed | r.extra_metrics).name
    client = TestClient(create_app(tmp_path), base_url="http://127.0.0.1:5173")
    run = client.get(f"/api/runs/{run_id}").json()
    assert [run["metrics"][k] for k in COUNTS] == [1, 0, 0, 0]
    assert "stops_on_candles" in [w["code"] for w in run["run"]["warnings"]]
    helped = client.get("/api/help").json()
    assert set(COUNTS) <= set(helped["metrics"]) and "stops_on_candles" in helped["warnings"]
    orders = client.get(f"/api/runs/{run_id}/tables/orders").json()
    assert orders["type"] == ["MARKET", "STOP_LIMIT", "LIMIT_IF_TOUCHED", "LIMIT"]
    assert orders["trigger_price"] == [None, 9_900.0, 10_100.0, None]
    assert orders["reduce_only"] == [False, True, True, False]
    assert orders["submitted_qty"] == [1.0] * 4
    fills = client.get(f"/api/runs/{run_id}/chart", params={"tf": "1h"}).json()["fills"]
    assert fills["order_type"] == ["MARKET", "STOP_LIMIT"]


@both_sides
def test_a_run_counts_what_its_stops_did_on_coarse_candles(tmp_path: Path, short: bool) -> None:
    # Con `execution_bar` de 1h todas son gruesas. El stop de siempre salta en la segunda: 60 min
    # con él puesto, y su PnL es el del ejemplo, −110 − 4,46 (la entrada, aparte).
    rows = ((10_000, 10_020, 9_880, 9_950), FLAT)
    r = stops_run(tmp_path / "old", "BUY 1.00000;" + stop(), *rows, short=short)
    slip = 10.0
    pnl = -100 - slip - fee(short, 9_900)
    assert coarse(r) == [60, 0, 1, 0, pytest.approx(pnl)]
    (found,) = [w["text"] for w in r.warnings if w["code"] == "stops_on_coarse_candles"]
    assert found.startswith("60 minutes executed on candles coarser than 1m with stops or takes")
    assert f"1 stops and 0 takes, net PnL {pnl:+.2f} USDC" in found
    # Enviado al ver el fill, en su misma vela: esa cuenta como respondida.
    r = stops_run(tmp_path / "new", "BUY 1.00000 @ 9900", DIP, FLAT, short=short,
                  on_fill=stop(9_850, 8_865))  # fmt: skip
    assert coarse(r) == [60, 60, 1, 0, pytest.approx(-75 - fee(short, 9_850))]
    # Un take, y el stop que muere con él; la vela de después ya no cuenta.
    r = stops_run(tmp_path / "take", "BUY 1.00000;" + stop() + TAKE,
                  (10_000, 10_110, 9_990, 10_000), FLAT, short=short)  # fmt: skip
    at = 9_900 if short else 10_100
    assert coarse(r) == [60, 0, 0, 1, pytest.approx(100 - at * 0.00015 - at * FEE)]
    # Una parte de la posición: solo lo que realiza esa parte.
    half = "BUY 1.00000;" + stop(qty="0.50000")
    r = stops_run(tmp_path / "half", half, rows[0], short=short)
    assert coarse(r)[4] == pytest.approx(pnl / 2)


def test_only_the_candles_of_a_gap_count_with_one_minute_execution(tmp_path: Path) -> None:
    # Un stop y un take lejanos, puestos a las 01:00, y un hueco de 01:15 a 01:30: cuentan esos 15
    # minutos y no los demás. Sin hueco, el run lo dice con ceros y sin aviso.
    quarters = [FLAT] * 8
    ones = {m: FLAT for m in range(120)}
    plan = ("", "", "", "BUY 1.00000;" + stop() + TAKE)
    for name, minutes, expected in (
        ("gap", {m: c for m, c in ones.items() if not 75 <= m < 90}, 15),
        ("whole", ones, 0),
    ):
        cfg = quarters_config(quarters_catalog(tmp_path / name, quarters, minutes), plan)
        r = incubation_run(
            dataclasses.replace(
                cfg, strategy=dataclasses.replace(cfg.strategy, path=f"{__name__}:Protected")
            )
        )
        assert coarse(r) == [expected, 0, 0, 0, 0.0]
        codes = {w["code"] for w in r.warnings}
        assert ("stops_on_coarse_candles" in codes) == bool(expected)


def test_a_run_without_stops_says_nothing_of_them(tmp_path: Path) -> None:
    r = stops_run(tmp_path, "BUY 1.00000;SELL 1.00000 @ 10050", DIP, FLAT)
    assert not {*COUNTS, *COARSE, ANSWERS, NAKED_ENDS, *TRIPS} & set(r.extra_metrics)
    codes = {w["code"] for w in r.warnings}
    assert not codes & {"stops_on_candles", "stops_on_coarse_candles", "round_trips_past_stop"}
    # Un take solo: no hay stop que una ida y vuelta se pueda saltar.
    r = stops_run(tmp_path / "take", "BUY 1.00000" + TAKE, FLAT)
    assert {*COUNTS, *COARSE} <= set(r.extra_metrics)
    assert not {ANSWERS, NAKED_ENDS, *TRIPS} & set(r.extra_metrics)


class AnswersAll(Protected):
    """`Protected`, que envía `on_fill` al ver el fill `answers` de los que no son de una límite."""

    def on_start(self) -> None:
        super().on_start()
        self.takers = 0

    def on_order_event(self, event: OrderEvent) -> None:
        self.seen.append(type(event).__name__)
        if isinstance(event, OrderFilled) and event.order_type.name != "LIMIT":
            self.takers += 1
            if self.takers == self.config.answers:
                self.send(self.config.on_fill)


class AnswersAllConfig(ProtectedConfig, frozen=True):
    """La de `Protected`."""


@both_sides
@pytest.mark.parametrize(
    ("plan", "candle", "on_fill", "status", "answers"),
    [
        # Salta en su vela; se rechaza al llegar (el caso A: ya no hay posición); y no llega a él.
        ("BUY 1.00000 @ 9900", DIP, stop(9_850, 8_865), "FILLED", 1),
        (
            "BUY 1.00000 @ 9950;SELL 1.00000 @ 10050",
            (10_000, 10_060, 9_880, 10_000),
            stop(9_900, 8_910),
            "REJECTED",
            1,
        ),
        ("BUY 1.00000 @ 9900", DIP, stop(9_700, 8_730), "ACCEPTED", 1),
        # Dos de una vez, y un take, que no es un stop.
        (
            "BUY 1.00000 @ 9900",
            DIP,
            stop(9_700, 8_730) + ";" + stop(9_600, 8_640) + TAKE,
            "ACCEPTED",
            2,
        ),
        # Al cierre de la barra que llenó la límite: la estrategia espera a verla acabada.
        (("BUY 1.00000 @ 9900", stop(9_700, 8_730)), DIP, "", "ACCEPTED", 0),
        # Y si además salta en ella.
        (("BUY 1.00000 @ 9900", stop(9_850, 8_865)), DIP, "", "FILLED", 0),
        # Tras una límite que cruza: se llena al cierre, como una a mercado.
        ("BUY 1.00000 @ 10100", (10_000, 10_010, 9_990, 10_000), stop(), "ACCEPTED", 0),
    ],
    ids=[
        "fired",
        "rejected",
        "not-reached",
        "two",
        "at-the-close",
        "fired-at-the-close",
        "crossing",
    ],
)
def test_a_run_counts_the_stops_sent_on_a_fill_inside_a_candle(
    tmp_path: Path, plan: str | tuple[str, ...], candle: Ohlc, on_fill: str, status: str,
    answers: int, short: bool,
) -> None:  # fmt: skip
    flat_end = flat(candle[3])
    r = stops_run(tmp_path, plan, candle, flat_end, short=short, on_fill=on_fill)
    orders = r.tables["orders"]
    stops = orders[orders.type == "STOP_LIMIT"]
    assert set(stops.status) == {status}
    assert r.extra_metrics[ANSWERS] == answers
    # Lo que va en la línea del registro, que es la que lee `freeze`.
    assert counted(r) == (len(stops), answers)


class Alarmed(Protected):
    """`Protected`, que responde con una alarma `then` ns después de cada fill desde `answers`."""

    def on_start(self) -> None:
        super().on_start()
        self.fills = 0

    def on_order_event(self, event: OrderEvent) -> None:
        self.seen.append(type(event).__name__)
        if not isinstance(event, OrderFilled) or event.order_type.name == "STOP_LIMIT":
            return
        self.fills += 1
        if self.fills >= self.config.answers:
            at = self.clock.timestamp_ns() + int(self.config.then)
            self.clock.set_time_alert_ns(
                f"late-{self.fills}", at, lambda _: self.send(self.config.on_fill)
            )


class AlarmedConfig(ProtectedConfig, frozen=True):
    """La de `Protected`, con `then` en ns."""

    then: str = "1"


CANDLE_NS = 3_600_000_000_000  # las velas de estos tests son de una hora


@both_sides
@pytest.mark.parametrize(
    "wait",
    [1, CANDLE_NS // 2, CANDLE_NS, CANDLE_NS + 1, 2 * CANDLE_NS, 3 * CANDLE_NS],
    ids=["1ns", "half", "one", "one-and-1ns", "two", "three"],
)
@pytest.mark.parametrize(
    ("entry", "fill", "answers"),
    [
        ("BUY 1.00000 @ 9950", 1, 1),
        ("BUY 0.50000;BUY 0.50000 @ 9950", 2, 1),
        ("BUY 1.00000", 1, 0),
    ],
    ids=["opened-by-a-limit", "added-to-by-a-limit", "opened-at-market"],
)
def test_a_stop_sent_by_an_alarm_counts_while_the_position_of_a_limit_lives(
    tmp_path: Path, wait: int, entry: str, fill: int, answers: int, short: bool
) -> None:
    # Revisor del stop adjunto, M3: la vela ya pasó del stop, y con la alarma nadie lo veía. Cuenta
    # sea cual sea la espera (sesión principal, 2026-12-27; revisor de la 3e, M2): hasta entonces, a
    # una vela y 1 ns ya no. A mercado se llena al cierre, y ninguna vela pasó antes que su stop.
    late = stops_run(tmp_path, entry, (10_000, 10_000, 9_880, 9_990),
                     *[flat(9_990)] * 4, short=short, on_fill=stop(9_850, 8_865), then=str(wait),
                     answers=fill, strategy=f"{__name__}:Alarmed")  # fmt: skip
    orders = late.tables["orders"]
    assert list(orders[orders.type == "STOP_LIMIT"].status) == ["ACCEPTED"]
    assert counted(late) == (1, answers)


@pytest.mark.parametrize(
    ("candles", "extra"), [(1, 0), (1, 1), (1, 60_000_000_000), (2, 0), (2, 1), (3, 0)]
)
def test_an_alarm_never_hides_the_stop_that_a_candle_jumped(
    tmp_path: Path, candles: int, extra: int
) -> None:
    # M2 del revisor final y del de la 3e: compra a 9 950, y su stop a 9 900 sale unas velas
    # después. Mientras, una baja a 9 880, y tras ella se vende a 10 050: +97,00 que en vivo quizá
    # no se cobraban, porque la alarma habría sonado hasta una vela antes. El run lo dice.
    plan = "BUY 1.00000 @ 9950;SELL 1.00000 @ 10050"
    rows = [(10_000, 10_000, 9_940, 9_990), *[flat(9_990)] * (candles - 1),
            (9_990, 10_000, 9_880, 9_990), (9_990, 10_060, 9_985, 10_000)]  # fmt: skip
    wait = str(candles * CANDLE_NS + extra)
    r = stops_run(tmp_path, plan, *rows, flat(10_000), flat(10_000), on_fill=stop(9_900, 8_910),
                  then=wait, strategy=f"{__name__}:Alarmed")  # fmt: skip
    assert change(r, -1) == pytest.approx(97.0, abs=0.01)
    assert r.extra_metrics[ANSWERS] >= 1
    # Y si la que baja llega a la vez que la venta, igual: el de la alarma se rechaza, y cuenta.
    rows = (10_000, 10_000, 9_940, 9_990), (9_990, 10_060, 9_880, 10_000), flat(10_000)
    r = stops_run(tmp_path / "both", plan, *rows, on_fill=stop(9_900, 8_910), then=str(CANDLE_NS),
                  strategy=f"{__name__}:Alarmed")  # fmt: skip
    assert change(r, 2) == pytest.approx(97.0, abs=0.01)
    assert r.extra_metrics[ANSWERS] == 2  # y el que manda la alarma de la venta


class Timed(Protected):
    """`Protected`, con un reloj de cada `then` ns que no mira los fills: protege lo que haya."""

    def on_start(self) -> None:
        super().on_start()
        self.done = False
        self.clock.set_timer_ns("routine", int(self.config.then), 0, 0, lambda _: self.protect())

    def on_order_event(self, event: OrderEvent) -> None:
        self.seen.append(type(event).__name__)

    def protect(self) -> None:
        """Envía `on_fill` una vez, si hay posición."""
        if not self.done and self.portfolio.net_position(self.config.instrument_id):
            self.done = True
            self.send(self.config.on_fill)


class TimedConfig(ProtectedConfig, frozen=True):
    """La de `Protected`, con `then` en ns."""


@pytest.mark.parametrize(
    ("entry", "answers"), [("BUY 1.00000 @ 9900", 1), ("BUY 1.00000", 0)], ids=["limit", "market"]
)
def test_known_excess_a_routine_timer_counts_if_a_limit_made_the_position(
    tmp_path: Path, entry: str, answers: int
) -> None:
    # Cuenta de más, a propósito (revisor de la 3e, m1): este reloj suena a cada cierre y no
    # responde a ningún fill, pero el simulador no puede saberlo.
    r = stops_run(tmp_path, entry, (10_000, 10_000, 9_890, 9_950), *[flat(9_950)] * 3,
                  on_fill=stop(9_700, 8_730), then=str(CANDLE_NS),
                  strategy=f"{__name__}:Timed")  # fmt: skip
    assert counted(r) == (1, answers)


@pytest.mark.parametrize("missing", [False, True], ids=["whole", "without-its-last-minute"])
def test_a_stop_sent_at_the_close_does_not_count_even_if_its_last_minute_is_missing(
    tmp_path: Path, missing: bool
) -> None:
    # Revisor final, m3. La compra se llena a las 01:14, y el stop sale al ver acabar la vela de las
    # 01:15. Sin el 1m que la cierra, la última de ejecución tenía otra hora, y contaba.
    ones = {m: FLAT for m in range(120)} | {73: (10_000, 10_000, 9_890, 10_000)}
    if missing:
        del ones[74]
    quarters = [FLAT] * 4 + [(10_000, 10_000, 9_890, 10_000)] + [FLAT] * 3
    cfg = quarters_config(quarters_catalog(tmp_path, quarters, ones), ())
    plan = ("", "", "", "BUY 1.00000 @ 9900", stop(9_700, 8_730))
    cfg = dataclasses.replace(
        cfg,
        data=dataclasses.replace(cfg.data, max_unwatched_share=0.5),
        strategy=config.Strategy(f"{__name__}:Protected", {"orders": plan, "on_fill": ""}),
    )
    r = runner.run(cfg)
    assert list(r.tables["orders"].type) == ["LIMIT", "STOP_LIMIT"]
    assert counted(r) == (1, 0)


@pytest.mark.parametrize(("waits", "answers"), [(0, 1), (1, 1), (2, 0)])
def test_known_excess_a_market_entry_right_after_a_limit_exit_counts(
    tmp_path: Path, waits: int, answers: int
) -> None:
    # Un caso sano que cuenta, a propósito (revisor de la 5b, M1; sesión principal, 2026-12-28): una
    # SMA a mercado con su take límite, que vuelve a entrar en el `on_bar` de la vela en que el take
    # se llenó, o en el siguiente, y pone el stop al ver esa entrada. En la misma llamada de
    # `on_bar` que la entrada, no cuenta.
    enters, sent = "BUY 1.00000", stop(9_900, 8_910)
    plan = ("BUY 1.00000;SELLRO 1.00000 @ 10050", *[""] * waits)
    rows = (10_000, 10_060, 9_990, 10_040), *[flat(10_040)] * 4
    r = stops_run(tmp_path / "on-the-fill", (*plan, enters), *rows, on_fill=sent, answers=2,
                  strategy=f"{__name__}:AnswersAll")  # fmt: skip
    assert counted(r) == (1, answers)
    r = stops_run(tmp_path / "with-it", (*plan, f"{enters};{sent}"), *rows)
    assert counted(r) == (1, 0) and "REJECTED" not in set(r.tables["orders"].status)


class Unfilled(Protected):
    """`Protected`, que al ver una cancelación espera `then` ns y envía el stop.

    Con `then` a 0, en el acto; y si hay otra compra puesta, la cancela y lo envía al ver esa otra.
    """

    def on_order_event(self, event: OrderEvent) -> None:
        self.seen.append(type(event).__name__)
        if not isinstance(event, OrderCanceled):
            return
        if others := self.cache.orders_open(instrument_id=self.config.instrument_id):
            self.cancel_order(others[0])
        elif wait := int(self.config.then):
            at = self.clock.timestamp_ns() + wait
            self.clock.set_time_alert_ns("late", at, lambda _: self.send(self.config.on_fill))
        else:
            self.send(self.config.on_fill)


class UnfilledConfig(ProtectedConfig, frozen=True):
    """La de `Protected`, con `then` en ns."""


@pytest.mark.parametrize("other", ["", ";BUY 0.01000 @ 5000"], ids=["alone", "chained"])
@pytest.mark.parametrize("then", ["0", "1", str(3 * CANDLE_NS)], ids=["now", "1ns", "three"])
def test_a_limit_canceled_for_margin_inside_a_candle_counts_as_a_fill_of_it(
    tmp_path: Path, then: str, other: str
) -> None:
    # Sospecha del revisor de la 5b: con 2 BTC en cross, la compra de 7 400 ya no cabe cuando llega
    # el precio, y se cancela dentro de la vela sin ningún fill. La estrategia ya sabe que el precio
    # estuvo allí, y su stop sale tarde igual. Con una alarma, o cancelando otra, no contaba.
    r = stops_run(tmp_path, "BUY 2.00000;BUY 0.40000 @ 7400" + other,
                  (10_000, 10_000, 7_390, 7_600), *[flat(7_600)] * 4, mode="cross",
                  on_fill=stop(7_000, 6_300, "2.00000"), then=then,
                  strategy=f"{__name__}:Unfilled")  # fmt: skip
    assert list(r.fills.order_type) == ["MARKET"] and r.extra_metrics["orders_margin_canceled"] == 1
    assert counted(r) == (1, 1)


class Forges(Protected):
    """`Protected`, que tras el fill de una límite publica en el bus, con una alarma, una vela suya.

    Y envía el stop al recibirla en su `on_bar`. Sin `on_fill`, lo envía desde el tema de los fills.
    """

    def on_start(self) -> None:
        super().on_start()
        self.forging = False
        if self.config.then == "topic":
            self.msgbus.subscribe("events.fills.*", lambda _: self.send(self.config.on_fill))

    def on_bar(self, bar: Bar) -> None:
        if self.forging:
            self.send(self.config.on_fill)
        else:
            super().on_bar(bar)

    def on_order_event(self, event: OrderEvent) -> None:
        self.seen.append(type(event).__name__)
        if isinstance(event, OrderFilled) and self.config.then == "bar":
            at = self.clock.timestamp_ns() + 1
            self.clock.set_time_alert_ns("forgery", at, lambda _: self.forgery())

    def forgery(self) -> None:
        """Publica la última vela, la de verdad, como si acabara de llegar."""
        self.forging, kind = True, self.config.bar_type
        self.msgbus.publish(f"data.bars.{kind}", self.cache.bar(kind))
        self.forging = False


class ForgesConfig(ProtectedConfig, frozen=True):
    """La de `Protected`, con `then` "bar" o "topic"."""


@pytest.mark.parametrize(
    ("then", "said"),
    [("bar", "with no bar or order event being delivered"), ("topic", "after the OrderFilled of")],
)
def test_neither_a_bar_of_its_own_nor_the_topic_of_the_fills_hides_a_stop(
    tmp_path: Path, then: str, said: str
) -> None:
    # Revisor de la 5b, m1 y m2: la vela que publica la propia estrategia pasaba por la del motor, y
    # con el tema de los fills el texto no decía cuál.
    r = stops_run(tmp_path, "BUY 1.00000 @ 9900", DIP, flat(9_950), on_fill=stop(9_700, 8_730),
                  then=then, strategy=f"{__name__}:Forges")  # fmt: skip
    assert counted(r) == (1, 1)
    entry = r.fills.client_order_id.iloc[0]
    assert said in r.extra_metrics[FIRST]
    assert f"the last fill inside a candle was that of {entry} (BUY" in r.extra_metrics[FIRST]


class Washes(Protected):
    """`Protected`, que al llenarse su límite cierra y reabre a mercado, y luego compra algo más.

    Lo compra una alarma, y el stop sale al ver esa compra.
    """

    def on_order_event(self, event: OrderEvent) -> None:
        self.seen.append(type(event).__name__)
        if not isinstance(event, OrderFilled):
            return
        self.limits += 1
        if self.limits == 1:
            self.send("SELL 1.00000;BUY 1.00000")
        elif self.limits == 3:
            at = self.clock.timestamp_ns() + int(self.config.then)
            self.clock.set_time_alert_ns("more", at, lambda _: self.send("BUY 0.01000"))
        elif self.limits == 4:
            self.send(self.config.on_fill)


class WashesConfig(ProtectedConfig, frozen=True):
    """La de `Protected`, con `then` en ns."""


def test_a_position_reopened_at_market_and_an_alarm_that_buys_do_not_hide_the_stop(
    tmp_path: Path,
) -> None:
    # La posición de ahora la abrió una orden a mercado, y el stop responde a un fill al cierre,
    # pero de lo que compró una alarma, y ella viene del fill de la límite (revisor de la 5b).
    r = stops_run(tmp_path, "BUY 1.00000 @ 9950", (10_000, 10_000, 9_940, 9_990),
                  *[flat(9_990)] * 4, on_fill=stop(9_900, 8_910), then=str(CANDLE_NS + 1),
                  strategy=f"{__name__}:Washes")  # fmt: skip
    assert len(r.fills) == 4 and counted(r) == (1, 1)


@pytest.mark.parametrize(
    ("candle", "gets", "live"),
    [
        # Pasa por la salida y sigue: al cierre, la límite cruza y vende a 10 100 en vez de a 9 950.
        ((10_000, 10_110, 9_890, 10_100), 192.45, 47.02),
        # Pasa y vuelve: al cierre, la límite espera, y en vivo ya habría vendido.
        ((9_920, 9_990, 9_890, 9_910), 8.52, 47.02),
    ],
    ids=["goes-on", "comes-back"],
)
def test_known_limit_an_exit_limit_sent_on_a_fill_leaves_at_the_close_too(
    tmp_path: Path, candle: Ohlc, gets: float, live: float
) -> None:
    # Revisor de la 5b: con una límite de salida al ver el fill pasa lo que con un stop, en los dos
    # sentidos (+145,43 y −38,50 USD), y no se cuenta. Cuánto pesa está por medir (caducidades.md).
    r = stops_run(tmp_path, "BUY 1.00000 @ 9900", candle, flat(candle[3]),
                  on_fill="SELLRO 1.00000 @ 9950")  # fmt: skip
    assert change(r) == pytest.approx(gets, abs=0.01)
    in_real_life = 50 - fee(False, 9_900, MAKER) - fee(False, 9_950, MAKER)
    assert in_real_life == pytest.approx(live, abs=0.01)
    assert not {ANSWERS, NAKED_ENDS} & set(r.extra_metrics)


def test_a_grid_that_sends_its_stops_from_on_bar_counts_none(tmp_path: Path) -> None:
    # En 15m ejecutado en 1m: dos compras y una venta puestas, una se llena a mitad de la vela, y
    # los stops salen al cierre de esa vela y dos después (revisor de la 3f).
    low = (10_000, 10_000, 9_940, 9_990)
    ones = {m: low if m == 20 else flat(10_000 if m < 20 else 9_990) for m in range(120)}
    quarters = [FLAT, low, *[flat(9_990)] * 6]
    grid = "BUY 1.00000 @ 9950;BUY 1.00000 @ 9900;SELL 1.00000 @ 10100"
    cfg = quarters_config(quarters_catalog(tmp_path, quarters, ones), ())
    params = {"orders": (grid, stop(9_900, 8_910), "", stop(9_850, 8_865))}
    r = runner.run(
        dataclasses.replace(cfg, strategy=config.Strategy(f"{__name__}:Protected", params))
    )
    assert list(r.fills.order_type) == ["LIMIT"] and counted(r) == (2, 0)


def test_a_stop_sent_on_a_market_fill_does_not_count(tmp_path: Path) -> None:
    r = stops_run(tmp_path, "BUY 1.00000", FLAT, on_fill=stop(), strategy=f"{__name__}:AnswersAll")
    assert "STOP_LIMIT" in set(r.tables["orders"].type) and r.extra_metrics[ANSWERS] == 0


@both_sides
def test_a_stop_that_answers_a_stop_fired_inside_the_candle_counts(
    tmp_path: Path, short: bool
) -> None:
    # Medio stop puesto al cierre que salta en esa misma vela: su fill es de dentro de ella, y a él
    # responde otro. También si estaba ya puesto y salta por el camino.
    half, other = stop(9_850, 8_865, "0.50000"), stop(9_700, 8_730)
    answers = f"{__name__}:AnswersAll"
    late = stops_run(tmp_path / "late", ("BUY 1.00000 @ 9900", half), DIP, flat(9_950),
                     short=short, on_fill=other, strategy=answers)  # fmt: skip
    first = (9_990, 9_990, 9_890, 9_950)
    before = stops_run(tmp_path / "before", ("BUY 1.00000 @ 9900", half), first, DIP, flat(9_950),
                       short=short, on_fill=other, strategy=answers)  # fmt: skip
    for r in (late, before):
        orders = r.tables["orders"]
        assert sorted(orders[orders.type == "STOP_LIMIT"].status) == ["ACCEPTED", "FILLED"]
        assert r.extra_metrics[ANSWERS] == 1


def test_a_stop_sent_on_a_fill_inside_a_one_minute_candle_counts(tmp_path: Path) -> None:
    # Ejecutado en 1m, sin ningún hueco: el minuto 65 baja a la compra, y el stop queda lejos.
    ones = {m: FLAT for m in range(120)} | {65: (10_000, 10_000, 9_890, 10_000)}
    quarters = [FLAT] * 4 + [(10_000, 10_000, 9_890, 10_000)] + [FLAT] * 3
    cfg = quarters_config(quarters_catalog(tmp_path, quarters, ones), ())
    path = f"{__name__}:Protected"
    params = {"orders": ("", "", "", "BUY 1.00000 @ 9900"), "on_fill": stop(9_700, 8_730)}
    r = incubation_run(dataclasses.replace(cfg, strategy=config.Strategy(path, params)))
    assert len(r.fills) and r.extra_metrics[ANSWERS] == 1
    assert coarse(r)[:2] == [0, 0]


def test_a_result_with_stops_and_without_their_count_says_so(tmp_path: Path) -> None:
    # `stops_sent` sale de las órdenes, y no de la métrica: sin ella, la línea no pasa por la de un
    # run sin stops.
    r = stops_run(tmp_path / "stop", "BUY 1.00000;" + stop(), FLAT)
    assert counted(r) == (1, 0)
    without = {k: v for k, v in r.extra_metrics.items() if k not in (ANSWERS, NAKED_ENDS)}
    r = dataclasses.replace(r, extra_metrics=without)
    assert trials.stops_sent(r) == {"stops_sent": 1, ANSWERS: None, NAKED_ENDS: None}
    # Y sin stops, la línea de siempre.
    r = stops_run(tmp_path / "plain", "BUY 1.00000", FLAT)
    assert trials.stops_sent(r) == {}


ROUND_TRIP = "BUY 1.00000 @ 9950;SELL 1.00000 @ 10050"


@both_sides
def test_the_estimate_of_a_round_trip_that_its_stop_would_have_cut(
    tmp_path: Path, short: bool
) -> None:
    # El caso A, el de test_known_limit_a_round_trip_...: +97,00 con la vela y −17,45 en el otro
    # orden, 114,45 de diferencia. La estimación: vender a 10 050 en vez de a 9 890, 160, y los
    # 4,46 de comisión del stop, 164,46. Cuenta también que la venta no se llene tras él.
    whole = (10_000, 10_060, 9_880, 10_000)
    r = stops_run(tmp_path, ROUND_TRIP, whole, short=short, on_fill=stop(9_900, 8_910))
    estimate = 160 + fee(short, 9_900)
    trips = [r.extra_metrics[k] for k in TRIPS]
    assert trips == [1, pytest.approx(estimate), pytest.approx(estimate / r.equity.equity.iloc[1])]
    assert estimate > 97 + 17.46
    (found,) = [w["text"] for w in r.warnings if w["code"] == "round_trips_past_stop"]
    assert found.startswith("1 candle opened and closed") and f"{estimate:.2f} USDC" in found
    # Es una estimación, y lo dice: nada la enseña como un máximo.
    assert "It can be more" in found
    shown = [
        found,
        *(f"{metric_help.METRICS[k].label} {metric_help.METRICS[k].help}" for k in TRIPS),
    ]
    shown.append(metric_help.WARNINGS["round_trips_past_stop"].help)
    for text in shown:
        for maximum in ("up to", "bound", "at most", "como mucho", "cota"):
            assert maximum not in text


@both_sides
def test_the_estimate_of_a_round_trip_that_leaves_part_of_the_position(
    tmp_path: Path, short: bool
) -> None:
    # La semilla 129 de `scenario`, reducida: compras de 1 y 0,5, un stop de 5 al ver la primera y
    # una venta de 1 arriba. En una vela, bajando antes, la venta cierra 1 y el stop solo ve el
    # medio que queda. Si el precio volvió después de tocarlo, cerró los 1,5.
    plan = "BUY 1.00000 @ 9909;BUY 0.50000 @ 9902;SELL 1.00000 @ 10085"
    on_fill = stop(9_895, 9_845, "5.00000")
    whole = (10_000, 10_180, 9_890, 10_067)
    r = stops_run(tmp_path / "one", plan, whole, short=short, on_fill=on_fill)
    halves = (10_000, 10_000, 9_890, 9_950), (9_950, 10_180, 9_950, 10_067)
    split = stops_run(tmp_path / "two", plan, *halves, short=short, on_fill=on_fill)
    better = change(r) - change(split, 2)
    assert better > 100
    assert r.extra_metrics["round_trips_past_stop"] == 1
    assert r.extra_metrics["round_trip_estimate"] > better


class Chained(Protected):
    """`Protected`, que al ver la compra cancela la de muy abajo y envía el stop al verla cancelada.

    Con `then`, envía además otro igual una alarma de esos ns después.
    """

    def on_order_event(self, event: OrderEvent) -> None:
        self.seen.append(type(event).__name__)
        order = self.cache.order(event.client_order_id)
        if isinstance(event, OrderFilled) and order.side == OrderSide.BUY:
            for other in self.cache.orders_open(instrument_id=self.config.instrument_id):
                if other.price == Price.from_str("5000.00"):
                    self.cancel_order(other)
        elif isinstance(event, OrderCanceled):
            self.send(self.config.on_fill)
            if self.config.then:
                at = self.clock.timestamp_ns() + int(self.config.then)
                self.clock.set_time_alert_ns("late", at, lambda _: self.send(self.config.on_fill))


class ChainedConfig(ProtectedConfig, frozen=True):
    """La de `Protected`, con `then` en ns."""


@pytest.mark.parametrize(("then", "answers"), [("", 1), ("1", 2)], ids=["once", "and-an-alarm"])
def test_a_stop_sent_on_seeing_the_cancellation_of_another_order_enters_the_estimate(
    tmp_path: Path, then: str, answers: int
) -> None:
    # Revisor del paso 5, B1: cancelar una orden al ver el fill y poner el stop al verla cancelada
    # deja la misma ida y vuelta sin su stop que ponerlo al ver el fill, y no se contaba. La alarma
    # vuelve a mirar la misma vela, y no la cuenta otra vez.
    candle, sent = (10_000, 10_060, 9_880, 10_000), stop(9_900, 8_910)
    direct = stops_run(tmp_path / "direct", ROUND_TRIP, candle, FLAT, on_fill=sent)
    r = stops_run(tmp_path / "chained", ROUND_TRIP + ";BUY 0.01000 @ 5000", candle, FLAT,
                  on_fill=sent, then=then, strategy=f"{__name__}:Chained")  # fmt: skip
    assert counted(direct) == (1, 1) and counted(r) == (answers, answers)
    assert r.equity.equity.iloc[-1] == direct.equity.equity.iloc[-1]
    assert [r.extra_metrics[k] for k in TRIPS] == [direct.extra_metrics[k] for k in TRIPS]
    assert r.extra_metrics[TRIPS[0]] == 1
    assert "after the OrderCanceled of" in r.extra_metrics[FIRST]


@both_sides
def test_a_round_trip_whose_candle_does_not_reach_the_stop_does_not_count(
    tmp_path: Path, short: bool
) -> None:
    short_of_it = (10_000, 10_060, 9_900.01, 10_000)
    r = stops_run(tmp_path, ROUND_TRIP, short_of_it, short=short, on_fill=stop(9_900, 8_910))
    assert [r.extra_metrics[k] for k in TRIPS] == [0, 0.0, 0.0]
    assert "round_trips_past_stop" not in {w["code"] for w in r.warnings}
    assert change(r) == pytest.approx(97.0, abs=0.005)


@both_sides
def test_only_the_quantity_that_could_be_open_enters_the_estimate(
    tmp_path: Path, short: bool
) -> None:
    # Un stop de 5 no puede cerrar más que el 1 que se compró; uno de 0,4, solo eso.
    whole = (10_000, 10_060, 9_880, 10_000)
    for size, qty in (("5.00000", 1.0), ("0.40000", 0.4)):
        r = stops_run(tmp_path / size, ROUND_TRIP, whole, short=short,
                      on_fill=stop(9_900, 8_910, size))  # fmt: skip
        assert r.extra_metrics["round_trip_estimate"] == pytest.approx(
            qty * (160 + fee(short, 9_900))
        )


@both_sides
def test_a_stop_that_fires_in_its_candle_leaves_nothing_to_estimate(
    tmp_path: Path, short: bool
) -> None:
    # Sin ida y vuelta: la compra, y su stop salta en la misma vela.
    r = stops_run(tmp_path, "BUY 1.00000 @ 9900", DIP, short=short, on_fill=stop(9_850, 8_865))
    assert [r.extra_metrics[k] for k in TRIPS] == [0, 0.0, 0.0]


def test_the_estimate_counts_what_is_left_after_the_stop_that_did_fire(tmp_path: Path) -> None:
    # Un largo de 1, una venta de 0,25 a 10 005 y una compra de 0,5 a 9 900; al ver la compra, el
    # stop de todo cierra 1,25 a 9 825. Si la compra fue antes que la venta, habría cerrado 1,5, y
    # la venta no: 1,5 × (10 005 − 9 825) y la comisión, menos lo que ya costó frente al cierre, 9
    # 950.
    plan = "BUY 1.00000;BUY 0.50000 @ 9900;SELL 0.25000 @ 10005"
    r = stops_run(tmp_path, plan, DIP, on_fill=stop(9_850, 8_865, "5.00000"), answers=2)
    fired = 1.25 * (125 + 9_850 * FEE)
    expected = 1.5 * (180 + 9_850 * FEE) - fired
    assert r.extra_metrics["round_trip_estimate"] == pytest.approx(expected)


# Lo que el simulador no cubre: cada test fija la cifra de hoy, que es optimista, y la que daría
# haber visto el orden de verdad. Si uno falla porque el optimismo desaparece, es una buena noticia:
# se cambia con su frase de "Lo que no cubre" (docs/backtest.md).


@both_sides
def test_known_limit_a_round_trip_in_the_bar_escapes_the_stop_sent_on_its_fill(
    tmp_path: Path, short: bool
) -> None:
    # Compra a 9 950 y venta a 10 050, con un stop a 9 900 al ver el fill (revisor, A). En una vela
    # el camino sube antes, y al llegar el stop ya no hay posición: +100 − 1,49 − 1,51 = +97,00.
    plan, on_fill = "BUY 1.00000 @ 9950;SELL 1.00000 @ 10050", stop(9_900, 8_910)
    whole = (10_000, 10_060, 9_880, 10_000)
    r = stops_run(tmp_path / "one", plan, whole, short=short, on_fill=on_fill)
    makers = fee(short, 9_950, MAKER) + fee(short, 10_050, MAKER)
    # En el espejo la primera orden es la venta: el segundo fill es la compra, y pasa lo mismo.
    assert change(r) == pytest.approx(100 - makers)
    assert change(r) == pytest.approx(97.0, abs=0.005)
    assert r.tables["orders"].status.iloc[-1] == "REJECTED"
    # En dos, bajando antes: el stop cierra a 9 890 (−60 − 1,49 − 4,46) y la venta abre un corto que
    # gana 50 − 1,51: −17,45.
    halves = (10_000, 10_000, 9_880, 9_920), (9_920, 10_060, 9_920, 10_000)
    split = stops_run(tmp_path / "two", plan, *halves, short=short, on_fill=on_fill)
    assert change(split, 2) == pytest.approx(-60 + 50 - makers - fee(short, 9_900))
    if not short:
        assert change(split, 2) == pytest.approx(-17.455, abs=0.005)


@both_modes
@both_sides
def test_known_limit_a_zigzag_inside_a_candle_can_be_worse_than_both_its_ways(
    tmp_path: Path, short: bool, mode: str
) -> None:
    # Con los stops ya puestos y sin liquidar nada: 1 BTC, un stop de medio a 9 900, un take de 1 a
    # 10 100 y una compra de 1 a 9 700. En una vela, subiendo antes, el take cierra todo, el stop
    # muere y la compra pierde 10: +82,49. (Bajando antes, el take vende la compra: +130,26.)
    plan = "BUY 1.00000;SELL 0.50000 STOP 9900 8910;SELL 1.00000 TAKE 10100 9090;BUY 1.00000 @ 9700"
    whole = (10_000, 10_110, 9_680, 9_690)
    r = stops_run(tmp_path / "one", plan, whole, short=short, mode=mode)
    # Baja al stop, sube al take, que solo cierra el medio que queda, y vuelve a bajar a la compra:
    # pierde con el stop y con la compra, y gana la mitad. −19,21.
    parts = (
        (10_000, 10_000, 9_890, 9_890),
        (9_890, 10_110, 9_890, 10_000),
        (10_000, 10_000, 9_680, 9_690),
    )
    split = stops_run(tmp_path / "three", plan, *parts, short=short, mode=mode)
    assert r.liquidation is None and split.liquidation is None
    lost = split.equity.equity.iloc[-1] - split.equity.equity.iloc[0]
    assert lost < change(r) - 100
    if not short:
        assert (change(r), lost) == (
            pytest.approx(82.485, abs=0.005),
            pytest.approx(-19.2125, abs=0.005),
        )


class Closes(Protected):
    """`Protected`, que cierra a mercado si le rechazan un stop."""

    def on_order_event(self, event: OrderEvent) -> None:
        super().on_order_event(event)
        if isinstance(event, OrderRejected):
            self.close_all_positions(self.config.instrument_id)


class ClosesConfig(ProtectedConfig, frozen=True):
    """La de `Protected`."""


@both_sides
def test_known_limit_a_stop_rejected_at_the_close_costs_less_than_one_that_fires(
    tmp_path: Path, short: bool
) -> None:
    # Compra a 9 900, stop a 9 850 al ver el fill y la vela hasta 9 800 (revisor, M4).
    # - Cierra en 9 851: el stop salta a 9 825, −75 − 1,49 − 4,43 = −80,92.
    # - En 9 849: se rechaza, y a mercado son −51 − 1,48 − 1,49 − 4,43 = −58,39. En vivo habría
    #   saltado también.
    got = {}
    for close in (9_851, 9_849):
        candle = (10_000, 10_000, 9_800, close)
        r = stops_run(
            tmp_path / str(close), "BUY 1.00000 @ 9900", candle, short=short,
            on_fill=stop(9_850, 8_865), strategy=f"{__name__}:Closes",
        )  # fmt: skip
        assert r.equity.position.iloc[-1] == 0.0
        got[close] = change(r)
    slip = (20_000 - 9_849 if short else 9_849) * 0.00015
    maker = fee(short, 9_900, MAKER)
    assert got[9_851] == pytest.approx(-75 - maker - fee(short, 9_850))
    assert got[9_849] == pytest.approx(-51 - slip - maker - fee(short, 9_849))
    if not short:
        assert got[9_851] == pytest.approx(-80.92, abs=0.005)
        assert got[9_849] == pytest.approx(-58.39, abs=0.005)


@both_sides
def test_known_limit_the_worst_at_the_close_can_be_the_best_later(
    tmp_path: Path, short: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    without_the_cap(monkeypatch)
    # Sin ningún stop: un largo de 1, una venta reduce-only de 2 a 10 050 y una compra a 9 950. En
    # una vela que cierra en 9 960 lo peor es subir antes (+57,00, con 1 BTC abierto) y no bajar
    # antes (+145,49, sin posición). Si después sube a 10 460, lo peor era lo otro: +557,00.
    plan = "BUY 1.00000;SELLRO 2.00000 @ 10050;BUY 1.00000 @ 9950"
    later = (9_960, 10_460, 9_960, 10_460)
    r = stops_run(tmp_path / "one", plan, (10_000, 10_060, 9_940, 9_960), later, short=short)
    parts = (10_000, 10_000, 9_940, 9_940), (9_940, 10_060, 9_940, 9_960), later
    split = stops_run(tmp_path / "two", plan, *parts, short=short)
    bought = fee(short, 9_950, MAKER)
    one = 60 - bought - fee(short, 10_050, MAKER)
    assert change(r) == pytest.approx(one)
    assert change(r, 2) == pytest.approx(one + 500)
    assert change(split, 3) == pytest.approx(150 - bought - fee(short, 10_050, MAKER, qty=2))
    assert change(r, 2) == pytest.approx(557.0, abs=0.005)
    if not short:
        assert change(split, 3) == pytest.approx(145.49, abs=0.005)


class Leaves(Protected):
    """`Protected`, que responde a cada stop lleno con `then` y al acabar lo cancela y lo cierra."""

    def on_order_event(self, event: OrderEvent) -> None:
        super().on_order_event(event)
        if isinstance(event, OrderFilled) and event.order_type.name == "STOP_LIMIT":
            if self.config.then == "cancel":
                self.cancel_all_orders(self.config.instrument_id)
            elif self.config.then == "close":
                self.close_all_positions(self.config.instrument_id)
            else:
                self.send(self.config.then)

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)


class LeavesConfig(ProtectedConfig, frozen=True):
    """La de `Protected`."""


class AlarmedLeaves(Alarmed):
    """`Alarmed`, que al acabar lo cancela y lo cierra todo."""

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)


class AlarmedLeavesConfig(AlarmedConfig, frozen=True):
    """La de `Alarmed`."""


def photos(
    path: Path,
    rows: Sequence[Ohlc],
    plan: str,
    on_fill: str,
    then: str = "",
    strategy: str = "Leaves",
) -> tuple[runner.Result, dict[int, runner.Snapshot]]:
    """Corre `Leaves`, o `strategy`, entero y cortado en cada vela de en medio, con su foto.

    Comprueba que cada foto es la que `paper.photo_at` saca del entero: es lo que compara la guarda
    del bot de papel, y si no coinciden, lo mata.
    """
    cfg = run_config(ohlc_catalog(path, rows), 3, 1, 1.5)
    params = {"orders": (plan,), "on_fill": on_fill, "then": then}
    cfg = dataclasses.replace(cfg, strategy=config.Strategy(f"{__name__}:{strategy}", params))
    whole, taken = runner.simulate(runner.prepare(cfg), "whole", T0), {}
    for n in range(1, len(rows) - 1):  # en la última, el entero ya cerró al acabar los datos
        end = (T0 + pd.Timedelta(hours=n + 2)).isoformat()
        cut = dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, end=end))
        snap = runner.simulate(runner.prepare(cut), "cut", T0, snapshot=True).snapshot
        assert snap is not None
        assert paper.photo_at(whole, snap.ts) == paper.photo_of(snap), f"cut {n}"
        taken[n] = snap
    return whole, taken


@pytest.mark.parametrize(
    "then", ["", "cancel", "close", "BUY 0.30000 @ 9700", "SELL 0.20000 STOP 9900 8900"]
)
def test_the_photo_of_a_run_with_stops_is_the_one_its_longer_run_gives_back(
    tmp_path: Path, then: str
) -> None:
    # Un stop que salta en su vela, al cierre, y otro mayor que la posición, que el motor recorta de
    # 5 a lo que quede. En la segunda vela, la respuesta al primero (cancelar, cerrar a mercado o
    # enviar otra) no llega hasta la siguiente: la foto de ese corte no puede llevarla ya hecha.
    rows = [FLAT, DIP, flat(9_950), (9_950, 9_960, 9_760, 9_940), flat(9_940),
            (9_940, 10_100, 9_930, 10_000), flat(10_000)]  # fmt: skip
    plan = "BUY 1.00000 @ 9900;BUY 1.00000 @ 9800;SELL 1.00000 @ 10050"
    on_fill = stop(9_850, 8_865, "0.40000") + ";" + stop(9_780, 8_700, "5.00000")
    whole, taken = photos(tmp_path, rows, plan, on_fill, then)
    # El corte de la segunda vela: el 0,6 que dejó el primer stop, y el segundo, como se envió.
    snap = taken[1]
    assert snap.position is not None and snap.position.qty == pytest.approx(0.6)
    big = runner.OpenOrder("SELL", 8_700.0, 5.0, "STOP_LIMIT", 9_780.0, True)
    assert big in snap.orders
    if then == "close":  # la de cerrar, enviada y aún sin llegar
        assert runner.OpenOrder("SELL", None, 0.6, "MARKET", None, True) in snap.orders
    orders = whole.tables["orders"]
    cut = orders[orders.submitted_qty == 5.0]
    assert cut[["trigger_price", "reduce_only"]].values.tolist() == [[9_780.0, True]]
    (left,) = cut.quantity.tolist()  # el motor la recorta al llenarla, y no si se cancela
    assert left == 5.0 if then in ("cancel", "close") else left < 5.0


@pytest.mark.parametrize("candles", [0, 0.5, 1, 2], ids=["1ns", "half", "one", "two"])
@pytest.mark.parametrize("sent", ["SELL 0.50000", "SELL 1.00000 STOP 9780 8700"])
def test_the_photo_sees_what_an_alarm_does_at_the_close(
    tmp_path: Path, sent: str, candles: float
) -> None:
    # Revisor final, M1. Una alarma puesta al ver un fill que suena justo al cierre de una vela:
    # Nautilus la reparte después de la barra, en su mismo instante, y con la última barra de los
    # datos también. La foto va detrás: antes no llevaba ni la venta ni el stop, y al papel lo
    # mataba un falso rojo, también sin stops.
    rows = [FLAT, (10_000, 10_010, 9_800, 9_950), *(flat(9_950 + k) for k in range(6))]
    wait = str(int(candles * 3_600_000_000_000) or 1)
    _, taken = photos(tmp_path, rows, "BUY 1.00000 @ 9900", sent, wait, "AlarmedLeaves")
    if candles == 1:  # llena en la segunda vela; suena al cierre de la tercera
        assert taken[1].position is not None and taken[1].position.qty == 1.0
        position, stopped = taken[2].position, "STOP" in sent
        assert position is not None and position.qty == (1.0 if stopped else 0.5)
        assert [o.type for o in taken[2].orders] == (["STOP_LIMIT"] if stopped else [])


class Relayed(AlarmedLeaves):
    """`AlarmedLeaves`, que tras el fill de la primera alarma pone otra que envía una compra."""

    def on_order_event(self, event: OrderEvent) -> None:
        super().on_order_event(event)
        if isinstance(event, OrderFilled) and event.order_type.name == "MARKET":
            at = self.clock.timestamp_ns() + 1
            again = "BUY 0.50000 @ 9800"
            self.clock.set_time_alert_ns("again", at, lambda _: self.send(again))


class RelayedConfig(AlarmedLeavesConfig, frozen=True):
    """La de `AlarmedLeaves`."""


def test_the_photo_sees_an_alarm_that_nautilus_delivers_late(tmp_path: Path) -> None:
    # La alarma que pone el fill de otra alarma: Nautilus 1.231 no la reparte hasta después de la
    # barra siguiente, con su hora de antes, y al acabar los datos, tras el vaciado final.
    rows = [FLAT, (10_000, 10_010, 9_800, 9_950), *(flat(9_950 + k) for k in range(4))]
    _, taken = photos(tmp_path, rows, "BUY 1.00000 @ 9900", "SELL 0.50000", "1", "Relayed")
    assert [(o.side, o.price) for o in taken[2].orders] == [("BUY", 9_800.0)]


def test_the_photo_has_a_reduce_only_limit_as_it_was_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    without_the_cap(monkeypatch)
    # Una venta reduce-only de 2 para un largo de 1: el motor la deja en 1 al llenarla.
    rows = [FLAT, flat(10_000), (10_000, 10_060, 9_990, 10_000), flat(10_000)]
    whole, taken = photos(tmp_path, rows, "BUY 1.00000;SELLRO 2.00000 @ 10050", "")
    assert taken[1].orders == (runner.OpenOrder("SELL", 10_050.0, 2.0, reduce_only=True),)
    (cut,) = whole.tables["orders"][lambda t: t.type == "LIMIT"].itertuples()
    assert (cut.quantity, cut.submitted_qty, cut.reduce_only) == (1.0, 2.0, True)
    assert pd.isna(cut.trigger_price)


def test_a_run_without_them_has_the_orders_table_of_always(tmp_path: Path) -> None:
    # Ni stops, ni takes, ni límites reduce-only: el cierre a mercado, que también lo es, no cuenta.
    r = stops_run(tmp_path, "BUY 1.00000;SELL 1.00000 @ 10050;SELLRO 1.00000", FLAT)
    assert list(r.tables["orders"].columns) == runner.ORDER_COLUMNS


def liquidating(seed: int) -> tuple[float, tuple[str, str], list[Ohlc]]:
    """Inventa un run que suele acabar liquidado: apalancamiento, órdenes y velas.

    Una entrada a mercado, límites a los dos lados (muchas le dan la vuelta), a veces un stop o, en
    la vela siguiente, una orden a mercado que también se la da, y 30 velas, algunas con salto, que
    se mueven parte de lo que aguanta esa palanca.
    """
    rng = random.Random(seed)
    leverage, side = rng.choice([5, 10, 20, 40, 40]), rng.choice([1, -1])
    qty, reach = leverage * rng.uniform(0.75, 0.9), 1 / leverage
    orders = [f"{'BUY' if side > 0 else 'SELL'} {qty:.5f}"]
    for way in (-side, rng.choice([1, -1])):
        size = qty * rng.choice([0.5, 1.001, 1.9, 1.9])
        px = 10_000 * (1 - way * rng.uniform(0.02, 0.5) * reach)
        orders.append(f"{'BUY' if way > 0 else 'SELL'} {size:.5f} @ {px:.0f}")
    if rng.random() < 0.3:
        trigger = 10_000 * (1 - side * rng.uniform(0.1, 1.2) * reach)
        name = "SELL" if side > 0 else "BUY"
        orders.append(f"{name} {qty:.5f} STOP {trigger:.0f} {trigger * (1 - side * 0.1):.0f}")
    turn = f"{'SELL' if side > 0 else 'BUY'} {1.95 * qty:.5f}" if rng.random() < 0.6 else ""
    rows, last = [], 10_000.0
    for _ in range(30):
        opens = last * (1 + rng.choice([0] * 24 + [rng.uniform(-1, 1)]) * reach)
        close = opens * (1 + rng.uniform(-0.2, 0.2) * reach)
        high = max(opens, close) * (1 + rng.uniform(0, 0.1) * reach)
        low = min(opens, close) * (1 - rng.uniform(0, 0.1) * reach)
        rows.append((round(opens), round(high), round(low), round(close)))
        last = close
    return leverage, (";".join(orders), turn), rows


def before_the_liquidation(r: runner.Result, ts: int) -> tuple[float, float, float, float, bool]:
    """Rehace con los fills la cuenta de un run justo antes de su liquidación, en la vela `ts`.

    :returns: el saldo, la posición con signo, su precio medio, el último precio que vio y si algún
        fill le dio la vuelta.
    """
    balance, q, avg, turned = 10_000.0, 0.0, 0.0, False
    last = float(r.equity.price.iloc[-2])
    fills = r.fills[r.fills.order_type != "LIQUIDATION"]
    costs = fills.commission.astype(float) + fills.slippage.astype(float)
    sizes = fills.quantity.astype(float).where(fills.order_side == "BUY", -fills.quantity)
    inside = fills.ts_event == pd.Timestamp(ts, tz="UTC")
    prices = fills.price.astype(float)
    for size, px, cost, now in zip(*(list(x) for x in (sizes, prices, costs, inside)), strict=True):
        closed = min(abs(size), abs(q)) if q * size < 0 else 0.0
        balance += closed * (px - avg) * (1 if q > 0 else -1) - cost
        after = round(q + size, 9)
        if q * after <= 0:
            turned, avg = turned or q * after < 0, px
        elif not closed:
            avg = (abs(q) * avg + abs(size) * px) / abs(after)
        q, last = after, px if now else last
    return balance, q, avg, last, turned


def test_a_liquidation_never_leaves_more_equity_than_there_was(tmp_path: Path) -> None:
    # Principal, 2026-12-27. La cuenta de justo antes se rehace aquí con los fills y nada más:
    # saldo, posición y precio medio. Se valora en dos precios, y lo que queda no pasa en ninguno:
    # - el último que la posición vio viva: el de su último fill en esa vela o, sin fills, el cierre
    #   anterior. Es el que caza un margen que nace negativo y se devuelve;
    # - el de la liquidación: lo que Hyperliquid devuelve a mercado es lo que quedaba ahí, menos sus
    #   costes. Si la vela saltó más allá de la quiebra, el de la quiebra, por el que pasó antes: en
    #   isolated no se pierde más que el margen, y en cross, más que la cuenta.
    seen = dict.fromkeys(itertools.product(("isolated", "cross"), (False, True), (False, True)), 0)
    for seed in range(150):
        leverage, plan, rows = liquidating(seed)
        for mode in ("isolated", "cross"):
            r = stops_run(tmp_path / f"{seed}-{mode}", plan, *rows, leverage=leverage, mode=mode)
            assert (r.equity.isolated_margin >= 0).all(), (seed, mode)
            liq = r.liquidation
            if liq is None:
                continue
            balance, q, avg, last, turned = before_the_liquidation(r, liq["ts"])
            assert (q, liq["avg_px"]) == (liq["position"], pytest.approx(avg)), (seed, mode)
            backing = r.equity.isolated_margin.iloc[-1] if mode == "isolated" else balance
            left, case = r.equity.equity.iloc[-1], (seed, mode, liq)
            assert left <= balance + q * (last - avg) + 1e-6, case
            there = max(backing + q * (liq["price"] - avg), 0.0)
            assert left <= balance - backing + there + 1e-6, case
            if liq["backstop"]:
                assert left == pytest.approx(balance - backing, abs=1e-6), case
            else:
                paid = there - liq["fee"] - liq["slippage"]
                assert left == pytest.approx(balance - backing + max(paid, 0.0), abs=1e-6), case
            seen[mode, liq["backstop"], turned] += 1
    assert min(seen.values()) >= 3, seen


@both_modes
def test_the_funding_that_eats_the_margin_is_not_given_back(tmp_path: Path, mode: str) -> None:
    # Un largo de 1 BTC a 40x, a 10 000, tiene detrás 244 USD. Un pago de funding de 300 se lo come
    # entero y 56 más: en la vela siguiente se liquida, y a la cuenta le queda lo que había tras
    # pagarlo, no 56 más. En cross la respalda toda la cuenta, y sigue.
    rows = [FLAT, FLAT, FLAT]
    path = make_catalog(tmp_path, [r[3] for r in rows], 0.03, ohlc=rows)
    cfg = run_config(path, 40, 1, 1.5)
    account = dataclasses.replace(cfg.account, margin_mode=mode)
    strategy = config.Strategy(f"{__name__}:Protected", {"orders": ("BUY 1.00000",), "on_fill": ""})
    r = runner.run(dataclasses.replace(cfg, account=account, strategy=strategy))
    if mode == "cross":
        assert r.liquidation is None
        return
    assert r.liquidation is not None and r.liquidation["backstop"]
    assert r.equity.isolated_margin.iloc[-1] == pytest.approx(250 - 6 - 300)
    assert r.equity.equity.iloc[-1] == pytest.approx(10_000 - 6 - 300)


def test_a_winner_whose_margin_went_in_funding_keeps_what_is_outside_it(tmp_path: Path) -> None:
    # El margen aislado puede ser negativo sin que sobre nada: a 10x, el precio sube de 10 000 a
    # 15 000 y el funding se lleva 2 000 de los 994 del margen. Lo que la posición gana lo cubre.
    # Cuando el precio vuelve, se liquida, y lo de fuera (el saldo más 1 006) es suyo de verdad.
    rows = [FLAT, (10_000, 15_000, 10_000, 15_000), flat(15_000), (15_000, 15_000, 9_000, 9_000)]
    path = make_catalog(tmp_path, [r[3] for r in rows], 0.05, ohlc=rows)
    cfg = run_config(path, 10, 1, 1.5)
    account = dataclasses.replace(cfg.account, margin_mode="isolated")
    strategy = config.Strategy(f"{__name__}:Protected", {"orders": ("BUY 1.00000",), "on_fill": ""})
    r = runner.run(dataclasses.replace(cfg, account=account, strategy=strategy))
    paid = -r.funding.payment.sum()
    margin_left, balance = 1_000 - 6 - paid, 10_000 - 6 - paid
    assert r.liquidation is not None and margin_left < 0
    assert r.equity.isolated_margin.iloc[-1] == pytest.approx(margin_left)
    assert r.equity.equity.iloc[-1] == pytest.approx(balance - margin_left)
    # Y no es más que lo que había en el precio de la liquidación.
    assert r.equity.equity.iloc[-1] <= balance + r.liquidation["price"] - 10_000


def test_the_second_new_stop_of_a_candle_sees_the_margin_that_the_first_left(
    tmp_path: Path,
) -> None:
    # Revisor de la 3e, m3. A 10x, una límite compra 1 BTC a 9 950 y la vela cae a 9 100 (liquida en
    # 9 070). Al cierre se compran 0,1 más y se envían dos stops de medio, a 9 800 y a 9 200, que
    # saltan en ella uno tras otro (`fire_new_stops`). Los 350 que se desliza el primero son PnL de
    # lo que cerró: si salieran del margen de lo que queda, su liquidación subiría a 9 249, y el
    # segundo, que cobra 9 150, llegaría tarde.
    stops = f"{stop(9_800, 8_000, '0.50000')};{stop(9_200, 8_000, '0.50000')}"
    r = stops_run(tmp_path, ("BUY 1.00000 @ 9950", "BUY 0.10000;" + stops),
                  (10_000, 10_000, 9_100, 9_990), flat(9_990), leverage=10)  # fmt: skip
    fired = r.fills[r.fills.order_type == "STOP_LIMIT"]
    assert r.liquidation is None and list(fired.quantity) == [0.5, 0.5]
    assert list(fired.price) == [9_800, 9_200]
    assert list(fired.slippage) == pytest.approx([0.5 * 350, 0.5 * 50])
    assert r.equity.position.iloc[-1] == 0.1


def test_a_way_that_foresees_another_isolated_margin_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Revisor de la 3e, m4. El camino de la barra se elige con el margen que prevé: si el de los
    # fills sale otro, aunque la cantidad y el precio medio cuadren, el run falla.
    track = venue.HyperliquidModule.track_isolated

    def off(module: venue.HyperliquidModule, *fill: float) -> None:
        track(module, *fill)
        module.isolated_margin += 0.01

    plan, rows = "BUY 1.00000 @ 9900", ((10_000, 10_000, 9_890, 9_950), flat(9_950))
    stops_run(tmp_path / "right", plan, *rows)
    monkeypatch.setattr(venue.HyperliquidModule, "track_isolated", off)
    with pytest.raises(RuntimeError, match="of isolated margin, by the way foreseen"):
        stops_run(tmp_path / "off", plan, *rows)
    stops_run(tmp_path / "cross", plan, *rows, mode="cross")  # donde ese margen no respalda nada


class Reacts(Leaves):
    """`Leaves`, que además responde con `on_reject` al primer stop que le rechazan."""

    def on_start(self) -> None:
        super().on_start()
        self.answered = False

    def send(self, planned: str) -> None:
        """Envía lo de `planned`; "CANCEL" cancela lo que haya puesto."""
        for action in planned.split(";"):
            if action == "CANCEL":
                self.cancel_all_orders(self.config.instrument_id)
            else:
                super().send(action)

    def on_order_event(self, event: OrderEvent) -> None:
        super().on_order_event(event)
        if isinstance(event, OrderRejected) and not self.answered:
            self.answered = True
            self.send(self.config.on_reject)

    def on_stop(self) -> None:
        if self.config.leaves:
            super().on_stop()


class ReactsConfig(LeavesConfig, frozen=True):
    """La de `Leaves`."""


def reacts(
    tmp_path: Path, plan: str | tuple[str, ...], *rows: Ohlc, **params: str | bool
) -> runner.Result:
    """Ejecuta `Reacts` con los `params` que se le den, como `stops_run`."""
    cfg = run_config(ohlc_catalog(tmp_path, [FLAT, *rows]), 3, 1, 1.5)
    plans = (plan,) if isinstance(plan, str) else plan
    strategy = config.Strategy(f"{__name__}:Reacts", {"orders": plans, **params})
    return runner.run(dataclasses.replace(cfg, strategy=strategy))


BEYOND = (10_000.0, 10_010.0, 9_840.0, 9_845.0)  # llena la compra de 9 900 y cierra bajo 9 850
NAKED = "stayed open without any stop"


@both_sides
@pytest.mark.parametrize("after", [(), (FLAT,)], ids=["at-the-end", "with-more-candles"])
def test_a_position_left_without_its_rejected_stop_fails_the_run(
    tmp_path: Path, after: tuple[Ohlc, ...], short: bool
) -> None:
    # Decisión M2 del diseño de los stops. El stop llega con el
    # precio ya más allá, el exchange lo rechaza y la estrategia no hace nada.
    with pytest.raises(RuntimeError) as failed:
        stops_run(tmp_path, "BUY 1.00000 @ 9900", BEYOND, *after, short=short,
                  on_fill=stop(9_850, 8_865))  # fmt: skip
    price, trigger, held = ("10155.00", "10150.00", -1) if short else ("9845.00", "9850.00", 1)
    assert str(failed.value) == (
        "the stop O-20260101-020000-001-000-2, sent at 2026-01-01 02:00:00+00:00, was rejected: "
        f"the price ({price}) was already past its trigger ({trigger}), and at 2026-01-01 "
        f"02:00:00+00:00 the position of {held} BTC stayed open without any stop. Close the "
        "position at market when its stop is rejected (on_order_rejected), or check in on_bar, "
        "before sending it, that the price has not passed its trigger"
    )
    last = trials.read().events[-1]
    assert (last["event"], last["status"]) == ("result", "error") and NAKED in last["error"]


@pytest.mark.parametrize(
    ("answer", "fails"),
    [
        ("SELL 1.00000", False),  # lo que dice el mensaje: cerrar a mercado
        ("SELL 1.00000 STOP 9800 8820", False),  # o ponerlo más lejos
        ("SELL 1.00000 @ 9000", False),  # una límite que cruza también cierra
        ("SELL 0.50000", True),
        ("SELL 1.00000 @ 9900", True),
        ("SELL 1.00000 TAKE 10100 10000", True),
    ],
    ids=["closed", "further", "crossing", "half-closed", "a-limit", "a-take"],
)
def test_what_answers_a_rejected_stop(tmp_path: Path, answer: str, fails: bool) -> None:
    plan, on_fill = "BUY 1.00000 @ 9900", stop(9_850, 8_865)
    if fails:
        with pytest.raises(RuntimeError, match=NAKED):
            reacts(tmp_path, plan, BEYOND, FLAT, on_fill=on_fill, on_reject=answer)
        return
    r = reacts(tmp_path, plan, BEYOND, FLAT, on_fill=on_fill, on_reject=answer)
    assert "REJECTED" in set(r.tables["orders"].status)


def test_a_rejected_stop_with_nothing_left_naked_does_not_fail_the_run(tmp_path: Path) -> None:
    passed, far = stop(10_050, 9_045), stop(9_000, 8_100)
    # Queda el de antes; no había nada que proteger; y se cancela el de antes, y ahora sí falla.
    r = reacts(tmp_path / "other", ("BUY 1.00000;" + far, passed), FLAT, FLAT)
    assert list(r.tables["orders"].status) == ["FILLED", "ACCEPTED", "REJECTED"]
    r = reacts(tmp_path / "flat", passed, FLAT)
    assert list(r.tables["orders"].status) == ["REJECTED"]
    with pytest.raises(RuntimeError, match=NAKED):
        reacts(tmp_path / "moved", ("BUY 1.00000;" + far, "CANCEL;" + passed), FLAT, FLAT)
    # Al acabar los datos, `on_stop` cierra en ese mismo instante.
    r = reacts(
        tmp_path / "ends", "BUY 1.00000 @ 9900", BEYOND, on_fill=stop(9_850, 8_865), leaves=True
    )
    assert len(r.fills) == 2 and r.equity.position.iloc[-1] == 0.0


@pytest.mark.parametrize("minute", [28, 29], ids=["a-minute-before", "at-the-close"])
def test_a_stop_rejected_at_the_close_of_the_strategy_bar_can_be_answered_there(
    tmp_path: Path, minute: int
) -> None:
    # El minuto que cierra a las 00:30 llena la compra y rechaza el stop, y la estrategia cierra al
    # ver su vela de 15m, a la misma hora. Con el minuto de antes, la posición pasó uno sin stop.
    ones = {m: FLAT if m < minute else flat(9_845.0) for m in range(60)} | {minute: BEYOND}
    quarters = [FLAT, (10_000.0, 10_010.0, 9_840.0, 9_845.0), *[flat(9_845.0)] * 2]
    cfg = quarters_config(quarters_catalog(tmp_path, quarters, ones), ())
    params = {"orders": ("BUY 1.00000 @ 9900", "SELL 1.00000"), "on_fill": stop(9_850, 8_865)}
    cfg = dataclasses.replace(cfg, strategy=config.Strategy(f"{__name__}:Protected", params))
    if minute == 28:
        with pytest.raises(RuntimeError, match=NAKED):
            runner.run(cfg)
    else:
        assert runner.run(cfg).equity.position.iloc[-1] == 0.0


@pytest.mark.parametrize(
    ("then", "fails"), [("close", False), ("SELL 0.50000 @ 9000", False), ("", True)]
)
def test_the_answer_to_a_stop_that_fires_at_the_close_is_still_on_its_way(
    tmp_path: Path, then: str, fails: bool
) -> None:
    # Dos stops de medio al ver el fill: el de 9 960 se rechaza (la vela cierra en 9 950) y el de
    # 9 850 salta al enviarlo. El cierre que la estrategia envía al verlo llega una vela después,
    # cosa del simulador: no cuenta como dejarla sin stop.
    on_fill = "SELL 0.50000 STOP 9960 8960;SELL 0.50000 STOP 9850 8865"
    if fails:
        with pytest.raises(RuntimeError, match=NAKED):
            reacts(tmp_path, "BUY 1.00000 @ 9900", DIP, FLAT, on_fill=on_fill, then=then)
        return
    r = reacts(tmp_path, "BUY 1.00000 @ 9900", DIP, FLAT, on_fill=on_fill, then=then)
    assert list(r.fills.quantity) == [1.0, 0.5, 0.5] and r.equity.position.iloc[-1] == 0.0


@pytest.mark.parametrize(
    ("plan", "why", "fix"),
    [
        # Con decimales de más lo deniega Nautilus antes de llegar al exchange.
        ("BUY 1.00000;SELL 1.00000 STOP 9900.12345 9850",
         "was denied: ", "make_price and make_qty"),
        ("BUY 1.00000;" + stop(10_050, 9_045),
         "was rejected: the price (10000.00) was already past its trigger (10050.00)",
         "Close the position at market when its stop is rejected (on_order_rejected)"),
        # Enviado antes que la entrada, a la vez que ella.
        (stop() + ";BUY 1.00000",
         "was rejected: there was no position for it to close when it arrived",
         "from on_bar, once the position is open"),
    ],
    ids=["decimals", "passed", "before-its-entry"],
)  # fmt: skip
def test_a_stop_not_accepted_for_any_reason_fails_the_run_and_says_which(
    tmp_path: Path, plan: str, why: str, fix: str
) -> None:
    # Sesión principal, 2026-12-28: antes solo fallaba el que llegaba con el precio ya pasado.
    with pytest.raises(RuntimeError, match=NAKED) as failed:
        stops_run(tmp_path, plan, FLAT)
    assert why in str(failed.value) and fix in str(failed.value)
    if "denied" in why:  # el motivo, con las palabras de Nautilus
        assert "9900.12345" in str(failed.value).split(why)[1]
        # Cerrarla al ver la denegación no vale: llega antes de que la entrada se llene.
        assert "on_order_denied" not in str(failed.value)


@pytest.mark.parametrize(
    ("later", "fails"),
    [((), True), ((stop(9_850, 8_865),), False), (("SELL 1.00000",), False)],
    ids=["never", "from-the-next-on-bar", "closed-there"],
)
@pytest.mark.parametrize("rejects_first", [False, True], ids=["entry-first", "stop-first"])
def test_a_stop_sent_with_its_entry_leaves_the_position_naked_if_nobody_sends_another(
    tmp_path: Path, later: tuple[str, ...], fails: bool, rejects_first: bool
) -> None:
    # En 15m ejecutado en 1m. El stop llega sin posición y se rechaza; la entrada, una límite, se
    # llena 20 minutos después. Hasta el `on_bar` siguiente no se mira: ahí es donde el mensaje pide
    # ponerlo, y quien lo hace no falla.
    low = (10_000, 10_000, 9_890, 9_950)
    ones = {m: low if m == 35 else flat(10_000 if m < 35 else 9_950) for m in range(120)}
    quarters = [FLAT, FLAT, low, *[flat(9_950)] * 5]
    both = [stop(9_850, 8_865), "BUY 1.00000 @ 9900"][:: 1 if rejects_first else -1]
    cfg = quarters_config(quarters_catalog(tmp_path, quarters, ones), ())
    params = {"orders": (";".join(both), "", *later)}
    cfg = dataclasses.replace(cfg, strategy=config.Strategy(f"{__name__}:Protected", params))
    if not fails:
        r = runner.run(cfg)
        assert r.extra_metrics["stops_rejected"] == 1 and len(r.fills) >= 1
        return
    with pytest.raises(RuntimeError, match=NAKED) as failed:
        runner.run(cfg)
    assert "there was no position for it to close when it arrived" in str(failed.value)
    assert "from on_bar, once the position is open" in str(failed.value)
    assert "00:45:00+00:00 the position of 1 BTC" in str(failed.value)


def test_known_excess_a_stop_rejected_with_nothing_to_close_is_taken_for_the_next_position(
    tmp_path: Path,
) -> None:
    # El stop llega cuando la posición ya se cerró en ese mismo instante. La entrada siguiente, otra
    # límite, no lleva ninguno: el run no falla, pero lo dice y no se congela, aunque aquel no fuera
    # para ella. Con otro aceptado a tiempo, nada.
    plan = ("BUY 1.00000", "SELL 1.00000;" + stop(), "BUY 1.00000 @ 9900")
    rows = FLAT, FLAT, DIP, flat(9_950)
    r = stops_run(tmp_path / "naked", plan, *rows)
    assert r.extra_metrics["stops_rejected"] == 1 and r.equity.position.iloc[-1] == 1.0
    assert r.extra_metrics[NAKED_ENDS] == 1
    (said,) = [w["text"] for w in r.warnings if w["code"] == "position_without_its_stop"]
    assert "then a position of 1 BTC opened and was not closed before the run ended" in said
    r = stops_run(tmp_path / "sent", (*plan, stop(9_700, 8_730)), *rows)
    assert r.extra_metrics["stops_rejected"] == 1 and counted(r) == (2, 0)


class Ticks(Protected):
    """`Protected`, con un reloj que suena a cada cierre y hace `on_fill`, si lo hay, una vez."""

    def on_start(self) -> None:
        super().on_start()
        self.done = False
        self.clock.set_timer_ns("tick", int(self.config.then), 0, 0, lambda _: self.look())

    def on_order_event(self, event: OrderEvent) -> None:
        self.seen.append(type(event).__name__)

    def look(self) -> None:
        """Hace lo de `on_fill`, si ya hay posición."""
        if not self.done and self.portfolio.net_position(self.config.instrument_id):
            self.done = True
            self.send(self.config.on_fill)


class TicksConfig(ProtectedConfig, frozen=True):
    """La de `Protected`, con `then` en ns."""


@pytest.mark.parametrize(
    ("strategy", "does", "fails"),
    [
        ("Protected", "", True),
        ("Ticks", "", True),
        ("Ticks", stop(9_850, 8_865), False),
        ("Ticks", "SELL 1.00000", False),
    ],
    ids=["no-clock", "clock", "clock-protects", "clock-closes"],
)
def test_a_clock_that_rings_at_the_close_does_not_hide_a_naked_position(
    tmp_path: Path, strategy: str, does: str, fails: bool
) -> None:
    # Revisor de la 5b: el reloj hace acabar dos veces el instante, y la segunda vez el stop enviado
    # con su entrada ya no estaba en la lista: el run pasaba. Lo que el reloj haga ahí sí cuenta.
    then = str(CANDLE_NS) if strategy == "Ticks" else ""
    plan = "BUY 1.00000 @ 9900;" + stop(9_850, 8_865)
    row = (10_000, 10_000, 9_890, 9_950)

    def run() -> runner.Result:
        return stops_run(tmp_path, plan, row, *[flat(9_950)] * 3, on_fill="" if fails else does,
                         answers=9, then=then, strategy=f"{__name__}:{strategy}")  # fmt: skip

    if fails:
        with pytest.raises(RuntimeError, match=NAKED) as failed:
            run()
        assert "2026-01-01 02:00:00+00:00 the position of 1 BTC" in str(failed.value)
        return
    assert run().extra_metrics["stops_rejected"] == 1


class OnAccount(Protected):
    """`Protected`, que envía el stop al ver el primer cambio de saldo, ya con la posición."""

    def on_start(self) -> None:
        super().on_start()
        self.waiting = True
        self.msgbus.subscribe("events.account.*", lambda _: self.look())

    def look(self) -> None:
        """Envía `on_fill`, una vez, si la posición es de una vela de antes."""
        if self.waiting and self.n > 1 and self.portfolio.is_net_long(self.config.instrument_id):
            self.waiting = False
            self.send(self.config.on_fill)


class OnAccountConfig(ProtectedConfig, frozen=True):
    """La de `Protected`."""


def test_a_stop_sent_on_the_funding_payment_counts(tmp_path: Path) -> None:
    # Revisor de la 5b, segunda vuelta, m1. El funding se paga antes de llenar la vela, y el stop
    # llega a su cierre: esa vela no la vigila nadie. La posición, a mercado, y nada más que pasara
    # dentro de una vela.
    cfg = run_config(make_catalog(tmp_path, [10_000.0] * 6, funding_rate=0.0001), 3, 1)
    params = {"orders": ("BUY 1.00000",), "on_fill": stop(9_000, 8_100)}
    strategy = config.Strategy(f"{__name__}:OnAccount", params)
    r = runner.run(dataclasses.replace(cfg, strategy=strategy))
    assert len(r.funding) and list(r.tables["orders"].status) == ["FILLED", "ACCEPTED"]
    assert counted(r) == (1, 1)
    assert "before its candle was delivered" in r.extra_metrics[FIRST]


@pytest.mark.parametrize(("size", "naked"), [("0.00100", 1), ("0.50000", 0), ("1.00000", 0)])
def test_only_a_stop_that_covers_the_position_replaces_the_refused_one(
    tmp_path: Path, size: str, naked: int
) -> None:
    # Revisor de la 5b, m2: uno mínimo borraba el rechazo. Vale el que cubre la cantidad del
    # rechazado o, como aquí el de medio, toda la posición.
    sent = stop(9_700, 8_730, size)
    plan = (stop(9_700, 8_730), "BUY 0.50000", sent, "SELL 0.50000")
    r = stops_run(tmp_path, plan, *[FLAT] * 5)
    assert r.extra_metrics["stops_rejected"] == 1 and r.equity.position.iloc[-1] == 0.0
    assert r.extra_metrics[NAKED_ENDS] == naked
    # Y el que solo cubre una posición pequeña no vale para la siguiente, la que esperaba el otro.
    small = "BUY 0.00200", stop(9_700, 8_730, "0.00200"), "SELL 0.00200"
    plan = (stop(9_700, 8_730), *small, "BUY 1.00000", "SELL 1.00000")
    r = stops_run(tmp_path / "next", plan, *[FLAT] * 7)
    assert r.extra_metrics[NAKED_ENDS] == 1


CAP = "the resting reduce-only limits add up to"
RISE = (10_000.0, 10_060.0, 10_000.0, 10_000.0)


@pytest.mark.parametrize(
    ("plan", "candle"),
    [
        ("BUY 1.00000;SELLRO 2.00000 @ 10100", FLAT),
        ("BUY 1.00000;SELLRO 0.60000 @ 10100;SELLRO 0.60000 @ 10200", FLAT),
        # La posición baja a la mitad: por una orden a mercado, por una límite dentro de la vela o
        # por un stop.
        (("BUY 1.00000;SELLRO 1.00000 @ 10100", "SELL 0.50000"), FLAT),
        ("BUY 1.00000;SELLRO 1.00000 @ 10100;SELL 0.50000 @ 10050", RISE),
        ("BUY 1.00000;SELLRO 1.00000 @ 10100;SELL 0.50000 STOP 9900 8910", DIP),
    ],
    ids=["one", "two", "at-market", "a-limit", "a-stop"],
)
@both_sides
def test_reduce_only_limits_that_add_up_to_more_than_the_position_fail_the_run(
    tmp_path: Path, plan: str | tuple[str, ...], candle: Ohlc, short: bool
) -> None:
    # Decisión M3: el tope de Hyperliquid no está modelado.
    with pytest.raises(NotImplementedError, match=CAP) as failed:
        stops_run(tmp_path, plan, candle, FLAT, short=short)
    assert "send them again with the new size (they cannot be modified here)" in str(failed.value)
    assert "send a take instead (LIMIT_IF_TOUCHED)" in str(failed.value)


@pytest.mark.parametrize(
    "plan",
    [
        "BUY 1.00000;SELLRO 0.40000 @ 10100;SELLRO 0.60000 @ 10200",
        ("BUY 1.00000;SELLRO 1.00000 @ 10100", "CANCEL;SELL 0.50000;SELLRO 0.50000 @ 10100"),
        "BUY 1.00000;SELL 5.00000 TAKE 10100 10000;SELL 5.00000 STOP 9000 8100",
        # La posición se cierra y la límite se queda esperando, como hasta ahora (St-1).
        ("BUY 1.00000;SELLRO 1.00000 @ 10100", "SELL 1.00000"),
    ],
    ids=["just-it", "resized-in-time", "takes-and-stops", "closed"],
)
def test_what_the_cap_of_the_reduce_only_limits_lets_through(
    tmp_path: Path, plan: str | tuple[str, ...]
) -> None:
    assert reacts(tmp_path, plan, FLAT, FLAT).liquidation is None


@pytest.mark.parametrize(("then", "fails"), [("cancel", False), ("", True)])
def test_the_cancel_that_answers_a_stop_fired_at_the_close_counts_for_the_cap(
    tmp_path: Path, then: str, fails: bool
) -> None:
    # El stop de medio salta nada más enviarlo y deja medio BTC con una venta reduce-only de 1. La
    # cancelación está en camino.
    on_fill = "SELL 0.50000 STOP 9850 8865;SELLRO 1.00000 @ 10100"
    if fails:
        with pytest.raises(NotImplementedError, match=CAP):
            reacts(tmp_path, "BUY 1.00000 @ 9900", DIP, FLAT, on_fill=on_fill, then=then)
        return
    r = reacts(tmp_path, "BUY 1.00000 @ 9900", DIP, FLAT, on_fill=on_fill, then=then)
    assert "CANCELED" in set(r.tables["orders"].status)
