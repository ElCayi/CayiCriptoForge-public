"""Las funciones puras de los stops y los takes, y la tolerancia de su precio límite.

Las cifras son las de los ejemplos del diseño: un stop a 9 900 de un largo, y su espejo.
"""

import math
import random
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal

import pytest
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.objects import Price

from cayiforge.backtest import stops
from cayiforge.backtest.exchange_rules import hl_price, tolerance_price

BUY, SELL = 1, -1


@pytest.mark.parametrize(
    ("side", "stop", "near", "touch", "far"),
    [
        # (mínimo, máximo) que se queda a un tick, que toca justo y que pasa, con disparo en 9 900.
        (SELL, True, (9_900.1, 9_950.0), (9_900.0, 9_950.0), (9_880.0, 9_950.0)),  # SL de un largo
        (BUY, False, (9_900.1, 9_950.0), (9_900.0, 9_950.0), (9_880.0, 9_950.0)),  # TP de un corto
        (BUY, True, (9_850.0, 9_899.9), (9_850.0, 9_900.0), (9_850.0, 9_920.0)),  # SL de un corto
        (SELL, False, (9_850.0, 9_899.9), (9_850.0, 9_900.0), (9_850.0, 9_920.0)),  # TP de un largo
    ],
)
def test_a_trigger_is_reached_by_touching_it(
    side: int,
    stop: bool,
    near: tuple[float, float],
    touch: tuple[float, float],
    far: tuple[float, float],
) -> None:
    assert not stops.reached(side, stop, 9_900.0, *near)
    assert stops.reached(side, stop, 9_900.0, *touch)
    assert stops.reached(side, stop, 9_900.0, *far)


def test_a_price_already_beyond_the_trigger_reaches_it() -> None:
    # Una barra que abre y se queda más allá: nunca pisa el disparo, y lo dispara igual.
    assert stops.reached(SELL, True, 9_900.0, 9_780.0, 9_810.0)
    assert not stops.reached(SELL, False, 9_900.0, 9_780.0, 9_810.0)
    assert stops.reached(BUY, True, 9_900.0, 9_990.0, 10_020.0)


@pytest.mark.parametrize(
    ("ref", "low", "bps", "filled"),
    [
        (9_900.0, 9_880.0, 1.5, 9_890.0),  # la mitad de los 20 que pasó
        (9_900.0, 9_780.0, 1.5, 9_840.0),
        (9_870.0, 9_860.0, 1.5, 9_865.0),  # abrió ya más allá: desde la apertura
        (9_800.0, 9_780.0, 1.5, 9_790.0),
        (9_200.0, 9_000.0, 1.5, 9_100.0),
        (9_200.0, 9_150.0, 1.5, 9_175.0),
        (9_900.0, 9_900.0, 1.5, 9_895.05),  # solo tocó: 5 pb
        (9_900.0, 9_891.0, 1.5, 9_895.05),  # la mitad de 9 es menos que 5 pb
        (9_900.0, 9_900.0, 8.0, 9_892.08),  # con más `slippage_bps`, esos (revisor, M6)
        (9_900.0, 9_880.0, 8.0, 9_890.0),
    ],
)
def test_a_stop_slips_the_largest_of_three(
    ref: float, low: float, bps: float, filled: float
) -> None:
    # El máximo de la vela no cuenta para el que vende, ni el mínimo para el que compra.
    assert ref - stops.slippage(SELL, ref, low, 12_000.0, bps) == pytest.approx(filled)
    high = 2 * ref - low
    assert ref + stops.slippage(BUY, ref, 5_000.0, high, bps) == pytest.approx(2 * ref - filled)


def adapter(trigger: Decimal, buys: bool, bps: int, decimals: int) -> Decimal:
    """Transcribe el límite que el adaptador de Nautilus 1.231 deriva de un disparo.

    De `crates/adapters/hyperliquid/src/common/parse.rs`, tag v1.231.0, función a función:
    `derive_limit_from_trigger`, `round_to_sig_figs(…, 5)` y `clamp_price_to_precision`. No se
    puede llamar al de verdad: no sale a Python, y su cliente solo lo usa al enviar la orden.
    """
    slippage = Decimal(bps).scaleb(-4)
    price = (trigger * (1 + slippage if buys else 1 - slippage)).normalize()
    _, digits, exponent = price.as_tuple()
    assert isinstance(exponent, int)
    mantissa = int("".join(map(str, digits)))
    shift = 5 - 1 - (math.floor(math.log10(mantissa)) + exponent)
    factor = Decimal(10 ** abs(shift))
    scaled = price * factor if shift >= 0 else price / factor
    rounded = scaled.to_integral_value(ROUND_HALF_EVEN)  # el `round()` de rust_decimal
    five = rounded / factor if shift >= 0 else rounded * factor
    scale = Decimal(10**decimals)
    return (five * scale).to_integral_value(ROUND_CEILING if buys else ROUND_FLOOR) / scale


# Los casos de `test_derive_market_order_price`, del propio adaptador, con los decimales de BTC (1)
# o menos: con más, `tolerance_price` corta en 1, la regla de Hyperliquid para BTC.
ADAPTER_CASES = [
    ("104567.3", True, 1, "105090"),
    ("104500.0", False, 1, "103980"),
    ("50000", True, 0, "50250"),
    ("49900", False, 0, "49650"),
]


@pytest.mark.parametrize(("trigger", "buys", "decimals", "expected"), ADAPTER_CASES)
def test_the_tolerance_gives_the_adapters_own_cases(
    trigger: str, buys: bool, decimals: int, expected: str
) -> None:
    price, side = Price.from_str(trigger), OrderSide.BUY if buys else OrderSide.SELL
    assert price.precision == decimals
    assert adapter(price.as_decimal(), buys, 50, decimals) == Decimal(expected)
    assert tolerance_price(price, side, bps=50).as_decimal() == Decimal(expected)


def test_the_tolerance_is_the_one_of_the_nautilus_adapter() -> None:
    rng = random.Random(0)
    for _ in range(20_000):
        decimals = rng.choice((0, 1))
        trigger = Price(rng.uniform(1_000, 250_000), decimals)
        buys, bps = rng.random() < 0.5, rng.choice((0, 1, 50, 800, 1_000))
        got = tolerance_price(trigger, OrderSide.BUY if buys else OrderSide.SELL, bps=bps)
        assert got.as_decimal() == adapter(trigger.as_decimal(), buys, bps, decimals)
        assert got.precision == decimals
        if decimals:  # y es un precio que Hyperliquid acepta tal cual
            assert hl_price(round(got.as_double(), 1)) == round(got.as_double(), 1)


def test_the_tolerance_of_the_examples() -> None:
    # El stop a 9 900 del diseño: el de un bot (±0,5 %) y el de la web (±10 %). Con dos decimales,
    # como los precios de Binance, igual.
    for text in ("9900.0", "9900.00"):
        trigger = Price.from_str(text)
        assert tolerance_price(trigger, OrderSide.SELL, bps=50).as_double() == 9_850.5
        assert tolerance_price(trigger, OrderSide.BUY, bps=50).as_double() == 9_949.5
        assert tolerance_price(trigger, OrderSide.SELL, bps=1_000).as_double() == 8_910.0
        assert tolerance_price(trigger, OrderSide.SELL, bps=50).precision == trigger.precision


def test_the_tolerance_must_leave_a_price() -> None:
    trigger = Price.from_str("9900.0")
    for side, bps in ((OrderSide.BUY, -1), (OrderSide.SELL, -1), (OrderSide.SELL, 10_000)):
        with pytest.raises(ValueError, match="does not leave a valid limit price"):
            tolerance_price(trigger, side, bps=bps)
    with pytest.raises(TypeError, match="bps"):  # quien envía, elige
        tolerance_price(trigger, OrderSide.SELL)  # pyright: ignore[reportCallIssue]
