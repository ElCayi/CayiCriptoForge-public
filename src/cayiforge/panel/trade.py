"""Las cuentas de la caja largo/corto del panel (docs/panel.md, "La caja largo/corto").

Fuera del hash del simulador (`panel/`), para que la caja no cambie `simulator_sha256`. Sin calcos:
lo que ya hace `backtest/margin.py` se llama, no se reescribe (`fill`, `equity`,
`margin_call_price`), y aquí solo va lo que el simulador no necesita (la cantidad por riesgo, el
resultado con costes, si el stop salta antes que la liquidación y el mayor apalancamiento con el
que lo hace, y si el margen cabe en la cuenta). Cada función tiene en `test_panel_position.py` un
test que la compara con `margin.py` en el mismo caso.

Una posición es un grid de un solo nivel: se llena al precio dado y el deslizamiento es un coste
más, como en `venue.py` (comisión y deslizamiento salen del margen aislado en `margin.fill`).
"""

import math
from dataclasses import dataclass
from typing import NamedTuple

from cayiforge.backtest import margin


@dataclass(frozen=True)
class Trade:
    """Una posición de un solo tamaño: entrada, stop y objetivo, y cómo se entra.

    `side` 1, largo; -1, corto. A mercado, la entrada paga taker y deslizamiento; con límite,
    maker y sin deslizamiento. Las dos salidas, a mercado (taker y deslizamiento), como el stop de
    Hyperliquid y como lo pesimista para el objetivo.
    """

    side: int
    entry: float
    stop: float
    target: float
    market_entry: bool = True


@dataclass(frozen=True)
class Costs:
    """Comisiones (fracciones del nocional) y deslizamiento (pb) con que se calcula."""

    taker_fee: float
    maker_fee: float
    slippage_bps: float

    @property
    def market(self) -> float:
        """Lo que cuesta un fill a mercado, como fracción de su nocional: taker + deslizamiento."""
        return self.taker_fee + self.slippage_bps / 10_000


def entry_cost(trade: Trade, costs: Costs) -> float:
    """Lo que cuesta entrar, como fracción del nocional: a mercado o con límite (maker)."""
    return costs.market if trade.market_entry else costs.maker_fee


class Outcome(NamedTuple):
    """Lo que deja cerrar una posición, en la moneda de la cuenta: neto = bruto − costes."""

    net: float
    gross: float
    costs: float


def outcome(trade: Trade, qty: float, price: float, costs: Costs) -> Outcome:
    """Lo que deja cerrar `qty` a mercado en `price`: neto, bruto y comisiones + deslizamiento.

    Bruto: el resultado sin realizar de la posición a ese precio (`margin.equity` sin saldo). Los
    costes, los de entrar y los de salir, cada uno sobre su nocional, como los cobra el simulador.
    """
    gross = margin.equity(0.0, margin.Position(trade.side * qty, trade.entry), price)
    paid = qty * (trade.entry * entry_cost(trade, costs) + price * costs.market)
    return Outcome(gross - paid, gross, paid)


def risk_qty(trade: Trade, risk: float, costs: Costs, lot: float) -> float:
    """La mayor cantidad, al lote, cuya pérdida **neta** en el stop no pasa de `risk`.

    0 si ni un lote cabe. Se redondea hacia abajo (nunca arriesga más de lo dicho).
    """
    per_unit = -outcome(trade, 1.0, trade.stop, costs).net
    if per_unit <= 0 or risk <= 0:
        return 0.0
    lots = math.floor(risk / per_unit / lot + margin.TOLERANCE)
    return round(lots * lot, 12)


def opened(trade: Trade, qty: float, leverage: float, costs: Costs) -> margin.Position:
    """La posición aislada que deja abrir `qty` (`margin.fill`), con lo que cuesta entrar."""
    paid = qty * trade.entry * entry_cost(trade, costs)
    return margin.fill(margin.Position(), trade.side * qty, trade.entry, leverage, costs=paid)


def liquidation(trade: Trade, qty: float, leverage: float, costs: Costs, maint: float) -> float:
    """El precio de liquidación de la posición que deja abrir `qty` (`margin.margin_call_price`)."""
    pos = opened(trade, qty, leverage, costs)
    return margin.margin_call_price(pos.isolated_margin, pos.qty, pos.avg_px, maint)


def stop_first(trade: Trade, liq: float) -> bool:
    """Si el stop salta antes que la liquidación (un largo baja al stop antes; un corto sube)."""
    return trade.stop > liq if trade.side > 0 else trade.stop < liq


def max_safe_leverage(
    trade: Trade, qty: float, costs: Costs, maint: float, max_leverage: float
) -> int:
    """El mayor apalancamiento entero con el stop antes de la liquidación; 0 si ninguno.

    De 1 al máximo de Hyperliquid (`max_leverage`).
    """
    for lev in range(int(max_leverage), 0, -1):
        if stop_first(trade, liquidation(trade, qty, lev, costs, maint)):
            return lev
    return 0


def check_price(trade: Trade, buffer_bps: float) -> float:
    """El precio al que el simulador comprueba el margen de la entrada (`venue.for_margin`).

    A mercado, la entrada con el colchón de envío (`margin.market_price`); con límite, la entrada.
    """
    return margin.market_price(trade.entry, buffer_bps) if trade.market_entry else trade.entry


def margin_fits(
    trade: Trade, qty: float, account: float, leverage: float, buffer_bps: float
) -> bool:
    """Si Hyperliquid y el simulador dejarían abrir `qty` en isolated con `account` (`margin.fits`).

    Sin posición ni otras órdenes: la cuenta entera está libre.
    """
    order = margin.Order(
        trade.side * qty, check_price(trade, buffer_bps), market=trade.market_entry
    )
    return margin.fits(order, [], account, margin.Position(), trade.entry, leverage, isolated=True)


def fitting_qty(
    trade: Trade, qty: float, account: float, leverage: float, buffer_bps: float, lot: float
) -> float:
    """Lo más de `qty` que cabe por margen en `account` (`margin.fitting`), al lote, hacia abajo."""
    price = check_price(trade, buffer_bps)
    room = margin.fitting(trade.side * qty, price, account, margin.Position(), leverage, True)
    return round(math.floor(room / lot + margin.TOLERANCE) * lot, 12)


def min_fitting_leverage(
    trade: Trade, qty: float, account: float, buffer_bps: float, max_leverage: float
) -> int:
    """El menor apalancamiento entero con el que `qty` cabe en `account`; 0 si ninguno.

    De 1 al máximo de Hyperliquid (`max_leverage`).
    """
    for lev in range(1, int(max_leverage) + 1):
        if margin_fits(trade, qty, account, lev, buffer_bps):
            return lev
    return 0
