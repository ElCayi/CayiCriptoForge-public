"""Alarma de %B de Bollinger: suena cuando el cierre sale de las bandas.

    [alarm]
    path = "cayiforge.alarms.bollinger:PercentB"
    params = { length = 20, mult = 2.0 }             # los de fábrica del estudio del panel
    trigger = "cross"

- `above_upper`: con `"cross"` (por defecto), el %B pasa de ≤ 1 a > 1 (cierra por encima de la
  banda alta); con `"while"`, en cada vela con %B > 1.
- `below_lower`: con `"cross"`, de ≥ 0 a < 0 (por debajo de la baja); con `"while"`, %B < 0.

El %B es el de `cayiforge.indicators`, el mismo que pinta el panel, sobre el cierre. Sin valor
(en el calentamiento, o con las bandas cerradas por velas planas) no suena ni cuenta como la vela
anterior de un `"cross"`. Necesita `length` velas y, con `"cross"`, una más antes (`lead_for`):
`length` llega hasta 4998 con `"cross"` y hasta 4999 con `"while"`.
"""

from collections import deque
from collections.abc import Mapping
from typing import Any, ClassVar

from cayiforge import indicators
from cayiforge.alarms.base import Alarm, Candle, integer, no_extra, number

LENGTH, MULT = 20, 2.0  # los de fábrica del estudio %B del panel (web/src/studies.ts)


class PercentB(Alarm):
    """Suena cuando el %B sale de las bandas (ayuda en el docstring del módulo)."""

    RULES: ClassVar[tuple[str, ...]] = ("above_upper", "below_lower")

    @classmethod
    def resolve_params(cls, params: Mapping[str, Any], trigger: str) -> dict[str, Any]:
        """Valida `length` (entero, 2 o más) y `mult` (positivo), con los de por defecto puestos."""
        no_extra(params, {"length", "mult"})
        given = {"length": LENGTH, "mult": MULT, **params}
        # Con 1 vela la desviación es 0 y las bandas están siempre cerradas: el %B nunca vale.
        return {
            "length": integer(given, "length", minimum=2),
            "mult": number(given, "mult", positive=True),
        }

    @classmethod
    def warmup_for(cls, params: Mapping[str, Any], trigger: str) -> int:
        """`length` velas: las de la media y la desviación de la última."""
        return params["length"]

    @classmethod
    def lead_for(cls, params: Mapping[str, Any], trigger: str) -> int:
        """`length` - 1 para su %B y, con `"cross"`, una más: compara con el de la vela anterior."""
        return params["length"] - 1 if trigger == "while" else params["length"]

    def evaluate(self, window: deque[Candle]) -> None:
        """Calcula el %B de la última vela y aplica el `trigger` a las dos reglas.

        Con solo las `length` últimas velas sale el mismo número que con la serie entera: la
        media y la desviación de una vela solo miran esas.
        """
        length, mult = self.params["length"], self.params["mult"]
        closes = [c.close for c in window]
        bands = indicators.bollinger(closes, length, mult)
        pct_b = indicators.percent_b(closes, length, mult, bands)[-1]
        values = {"pct_b": pct_b, "upper": bands.upper[-1], "lower": bands.lower[-1]}
        self.edge("above_upper", None if pct_b is None else pct_b > 1, values)
        self.edge("below_lower", None if pct_b is None else pct_b < 0, values)
