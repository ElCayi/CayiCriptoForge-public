"""Reglas del exchange para las órdenes: precios de Hyperliquid y tamaños en lotes enteros.

Fuera de `cayiforge.strategies`, que no importa nada de sí mismo: el hash de una estrategia es el
de su archivo, y una lógica compartida podría cambiar sin que cambie la prueba (docs/backtest.md).
"""

import math
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal

from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Price, Quantity


def floor_lots(value: float, lot: Decimal) -> Decimal:
    """Redondea `value` hacia abajo a múltiplos de `lot` (una potencia de diez), en decimal."""
    return Decimal(repr(value)).quantize(lot, rounding=ROUND_DOWN)


def hl_price(price: float) -> float:
    """Redondea un precio a la regla de Hyperliquid para BTC: 5 cifras significativas.

    Y como mucho 1 decimal (6 menos los 5 decimales de tamaño de BTC): en BTC, enteros mientras
    valga menos de 100 000.
    """
    return round(price, min(HL_MAX_PRICE_DECIMALS, 4 - math.floor(math.log10(price))))


HL_MAX_PRICE_DECIMALS = 1


def tolerance_price(trigger: Price, side: OrderSide, *, bps: float) -> Price:
    """Devuelve el precio límite de un stop o un take: su disparo más la tolerancia `bps`.

    Es lo peor que acepta la orden una vez disparada: una venta, por debajo del disparo; una compra,
    por encima. Con 50 pb da el mismo que el adaptador de Nautilus 1.231 le pone en live a un
    STOP_MARKET, y con 1 000, la tolerancia de la web de Hyperliquid. Redondea como él: a 5
    cifras significativas, al más cercano, y después hacia fuera a los decimales del instrumento
    (docs/nautilus-2.md). Por el primer redondeo, la tolerancia puede quedar media unidad más corta.

    :param trigger: el disparo, con los decimales de precio del instrumento.
    :param side: el lado de la orden: SELL si cierra un largo.
    :param bps: la tolerancia en puntos básicos. Sin valor por defecto: la elige quien envía.
    :raises ValueError: si `bps` es negativa o deja el límite en cero o menos.
    """
    share = Decimal(str(bps)) / 10_000
    buys = side == OrderSide.BUY
    if share < 0 or (not buys and share >= 1):
        raise ValueError(f"a tolerance of {bps} bps does not leave a valid limit price")
    price = trigger.as_decimal() * (1 + share if buys else 1 - share)
    five = price.quantize(Decimal(1).scaleb(price.adjusted() - 4), rounding=ROUND_HALF_EVEN)
    decimals = Decimal(1).scaleb(-min(HL_MAX_PRICE_DECIMALS, trigger.precision))
    limit = five.quantize(decimals, rounding=ROUND_CEILING if buys else ROUND_FLOOR)
    return Price(limit, trigger.precision)


def floor_qty(instrument: Instrument, value: float) -> Quantity:
    """Redondea `value` hacia abajo a lotes enteros; puede dar cero.

    No usa make_qty(round_down=True) de Nautilus porque divide en coma flotante (2.0 BTC en lotes
    de 0.00001 sale 1.99999) y lanza una excepción en vez de devolver cero.
    """
    return Quantity.from_str(f"{floor_lots(value, instrument.size_increment.as_decimal()):f}")
