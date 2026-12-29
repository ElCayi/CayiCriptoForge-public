"""Indicadores técnicos sobre las velas que hay: SMA, EMA, desviación típica, Bollinger y %B.

Es la misma definición que `web/src/indicators.ts`, operación a operación y en el mismo orden de
sumas, para que una alarma o una estrategia suene en la vela donde el gráfico del panel enseña el
cruce. Una tabla compartida (`tests/fixtures/indicators-cases.json`) lo comprueba en los dos
lados.

Por eso no se usan los de Nautilus 1.231: su Bollinger va sobre el precio típico
((máximo + mínimo + cierre) / 3), su EMA se siembra con el primer valor y su RSI va de 0 a 1
(docs/nautilus-2.md, "Los indicadores").

Cada función recibe los valores en el orden de las velas y devuelve uno por vela, `None` mientras
no hay velas suficientes (el calentamiento). Un hueco de datos no los reinicia ni se rellena: se
calcula sobre las velas que hay, una tras otra.
"""

import math
from collections.abc import Sequence
from typing import NamedTuple


class Bollinger(NamedTuple):
    """Las tres líneas de las bandas de Bollinger, cada una con un valor por vela."""

    middle: list[float | None]
    upper: list[float | None]
    lower: list[float | None]


def _check_length(length: int) -> None:
    """Comprueba que `length` sirve como número de velas: un entero de 1 en adelante."""
    # bool es un int en Python, pero no en JS (Number.isInteger(true) es false).
    if not isinstance(length, int) or isinstance(length, bool) or length < 1:
        raise ValueError(f"length must be a positive integer, got {length}")


def _mean(values: Sequence[float], start: int, stop: int) -> float:
    """Calcula la media de `values` de `start` (incluida) a `stop` (excluida), sumando en orden."""
    total = 0.0
    for i in range(start, stop):
        total += values[i]
    return total / (stop - start)


def sma(values: Sequence[float], length: int) -> list[float | None]:
    """Calcula la media simple de las últimas `length` velas (`ta.sma` de TradingView)."""
    _check_length(length)
    return [
        None if i + 1 < length else _mean(values, i + 1 - length, i + 1) for i in range(len(values))
    ]


def ema(values: Sequence[float], length: int) -> list[float | None]:
    """Calcula la media exponencial de `length` velas, como `ta.ema` de TradingView.

    Alfa es 2 / (length + 1).

    Empieza en la vela `length` con la media simple de las `length` primeras, como TA-Lib; antes,
    `None`.
    """
    _check_length(length)
    alpha = 2 / (length + 1)
    out: list[float | None] = [None] * len(values)
    if len(values) < length:
        return out
    last = _mean(values, 0, length)
    out[length - 1] = last
    for i in range(length, len(values)):
        last = alpha * values[i] + (1 - alpha) * last
        out[i] = last
    return out


def stdev(values: Sequence[float], length: int) -> list[float | None]:
    """Calcula la desviación típica poblacional (entre `length`, no `length` − 1) de las últimas.

    Es `ta.stdev` de TradingView, cuyo `biased` es true de fábrica. Con todas iguales (velas
    planas), 0 exacto.
    """
    _check_length(length)
    out: list[float | None] = []
    for i in range(len(values)):
        if i + 1 < length:
            out.append(None)
            continue
        start = i + 1 - length
        # La media de 20 cierres iguales a 100000.37 no da 100000.37 en coma flotante, y quedaría
        # una desviación de 4e-11 que el %B convertiría en una posición inventada.
        if all(v == values[i] for v in values[start : i + 1]):
            out.append(0.0)
            continue
        mean = _mean(values, start, i + 1)
        squares = 0.0
        for j in range(start, i + 1):
            # d * d y no d ** 2: en CPython `** 2` pasa por `pow` de libm, que a veces difiere de
            # d * d en el último bit; en V8, `x ** 2` da exactamente `x * x` (medido en 3
            # millones de valores), así que así sale lo mismo que en web/src/indicators.ts.
            d = values[j] - mean
            squares += d * d
        out.append(math.sqrt(squares / length))
    return out


def bollinger(values: Sequence[float], length: int, mult: float) -> Bollinger:
    """Calcula las bandas de Bollinger (`ta.bb` de TradingView) sobre el cierre.

    La media simple de `length` velas y, encima y debajo, `mult` desviaciones típicas
    poblacionales de esas mismas velas.
    """
    middle = sma(values, length)
    deviation = stdev(values, length)

    def band(sign: int) -> list[float | None]:
        return [
            None if m is None or d is None else m + sign * mult * d
            for m, d in zip(middle, deviation, strict=True)
        ]

    return Bollinger(middle, band(1), band(-1))


def percent_b(
    values: Sequence[float], length: int, mult: float, bands: Bollinger | None = None
) -> list[float | None]:
    """Calcula el %B de Bollinger: dónde cierra cada vela respecto a sus bandas.

    (cierre − baja) / (alta − baja), con las bandas de `bollinger(values, length, mult)`. 0 es la
    banda baja, 1 la alta y 0,5 la media; por debajo de 0 o por encima de 1, fuera de las bandas.

    `None` en el calentamiento, como las bandas, y también con las bandas cerradas (velas planas:
    la división sería entre 0).

    :param bands: las bandas de esos mismos parámetros si ya están calculadas, para no volver a
        hacerlo.
    """
    if bands is None:
        bands = bollinger(values, length, mult)
    out: list[float | None] = []
    for close, top, bottom in zip(values, bands.upper, bands.lower, strict=True):
        if top is None or bottom is None or top == bottom:
            out.append(None)
        else:
            out.append((close - bottom) / (top - bottom))
    return out
