"""Alarma de precio: suena cuando el precio llega a un nivel, o lo pasa y vuelve.

    [alarm]
    path = "cayiforge.alarms.price:PriceLevel"
    params = { level = 100000.0 }                    # mode = "touch", side = "both"
    trigger = "cross"

Con `trigger = "cross"` (por defecto), un aviso cuando el precio llega al nivel desde el otro
lado, medido contra el CIERRE de la vela anterior. Llegar justo al nivel cuenta.

- `mode = "touch"` (por defecto): la mecha basta.
  `touch_up`: cierre anterior < nivel ≤ máximo. `touch_down`: cierre anterior > nivel ≥ mínimo.
- `mode = "close"`: la vela tiene que cerrar en el nivel o al otro lado.
  `close_up`: cierre anterior < nivel ≤ cierre. `close_down`: cierre anterior > nivel ≥ cierre.
- `mode = "failed_break"`: el doble check, una ruptura fallida (la trampa con mecha). La ida:
  la vela parte de un cierre anterior no por encima del nivel (≤ nivel: justo en él vale) y su
  máximo PASA el nivel (> nivel; llegar justo no arma). La vuelta: un cierre debajo (< nivel),
  en esa misma vela o en una de las `within` siguientes (5 por defecto, de 0 a 4996; con 0,
  solo la misma). Suena solo en la vuelta, `failed_break_up`, y se desarma; sin vuelta a
  tiempo, se desarma en silencio. Si entre el último cierre debajo y la vuelta hay varias idas
  (velas que cierran justo en el nivel y otra que lo pasa), cuenta la primera que esté a
  tiempo. Hacia abajo, `failed_break_down`: cierre anterior ≥ nivel, mínimo < nivel y vuelta
  con cierre > nivel. `values`: `level`, `extreme` (el máximo, o el mínimo, de la ida a la
  vuelta) y `bars` (velas de la ida a la vuelta; 0 si es la misma). Mejor en 15m o 4h: en 1m
  suena con roces de unos dólares (run 40: la mecha pasa el nivel una mediana de ~$12 en 1m,
  ~$45 en 15m y ~$222 en 4h).
- `side`: `"both"` (por defecto) vigila las dos direcciones; `"above"`, solo la subida
  (`touch_up`, `close_up` o `failed_break_up`); `"below"`, solo la bajada. Es el "Crossing
  Up/Down" de TradingView.

Como el cierre anterior está a un lado del nivel (o justo en él, y entonces no suena), una vela no
puede sonar en las dos direcciones: como mucho, un aviso por vela. Y una regla no suena en dos
velas seguidas: si la anterior ya la cumplía (el precio ronda el nivel, lo toca y vuelve a cerrar
debajo), calla; la rearma una vela que no la cumpla. Con `"close"` no hace falta: tras un
`close_up` la vela siguiente parte de encima. Con `"failed_break"`, igual: cinco mechas seguidas
que pasan el nivel y cierran de vuelta son un aviso, y una vela sin ruptura fallida lo rearma.

Con `trigger = "while"` se mira siempre el CIERRE, en cada vela mientras dure, y hay que decir el
lado (`side`, obligatorio; ni `mode` ni `within` se admiten): con `"above"`, `close_above` en cada
vela que cierra en el nivel o por encima; con `"below"`, `close_below` en cada vela que cierra en
él o por debajo.

Añadir un `mode` es añadir una entrada a `MODES`: qué precio de la vela mira al subir y al bajar.
Cualquier cambio en el código de este módulo cambia el `alarm_sha256`, y con él el `id`, de todas
las alarmas de precio, también las que ya suenan en vivo.
"""

from collections import deque
from collections.abc import Mapping, Sequence
from typing import Any, ClassVar

from cayiforge.alarms.base import (
    LIVE_CLOSED_BARS,
    Alarm,
    Candle,
    choice,
    integer,
    no_extra,
    number,
)

# mode: qué precio de la vela mira al subir y al bajar (un campo de `Candle`, que es también su
# clave en los `values`). Las reglas de "cross" son <mode>_<dirección>.
MODES: dict[str, tuple[str, str]] = {"touch": ("high", "low"), "close": ("close", "close")}
# Las dos direcciones de "cross", en el orden de los precios de `MODES`, y el `side` que vigila
# cada una.
DIRECTIONS: dict[str, str] = {"up": "above", "down": "below"}
SIDES = tuple(DIRECTIONS.values())
FAILED_BREAK = "failed_break"  # el mode del doble check; no mira un solo precio (`failed_break`)
WITHIN = 5  # velas para la vuelta, por defecto (como el "False Breakout" de LuxAlgo, run 40)
# Necesita `within` + 3 velas (`warmup_for`), y ninguna alarma más que las que ve el vivo. El tope
# general ya lo impone `AlarmSpec`; este da un error que dice qué parámetro sobra.
MAX_WITHIN = LIVE_CLOSED_BARS - 3


def reaches(direction: str, level: float, prev_close: float, price: float) -> bool:
    """Dice si `price` llega a `level` en `direction` viniendo del otro lado de `prev_close`.

    Subiendo: `prev_close` < `level` ≤ `price`; bajando: `prev_close` > `level` ≥ `price`. Llegar
    justo al nivel cuenta; un `prev_close` justo en el nivel no viene de ningún lado.
    """
    if direction == "up":
        return prev_close < level <= price
    return prev_close > level >= price


def failed_break(
    direction: str, level: float, within: int, candles: Sequence[Candle]
) -> tuple[float, int] | None:
    """Busca la ruptura fallida en `direction` que vuelve con la última de `candles`.

    Subiendo: la última cierra debajo (< `level`). Las velas que siguen al último cierre debajo
    de antes son la excursión: cierran en el nivel o encima, así que ninguna volvió antes. La ida
    es la primera de ellas, a `within` velas o menos de la última, que parte de un cierre no por
    encima del nivel (≤ `level`) y lo pasa (máximo > `level`). Bajando, lo simétrico. Solo mira
    las `within` + 2 últimas velas.

    :returns: el extremo de la ida a la vuelta (el máximo subiendo, el mínimo bajando) y cuántas
        velas van de la ida a la vuelta (0 si es la misma), o None si no suena.
    """
    up = direction == "up"

    def home(close: float) -> bool:  # en el lado de partida, estrictamente: la vuelta
        return close < level if up else close > level

    def departs(close: float) -> bool:  # el cierre del que puede salir una ida
        return close <= level if up else close >= level

    def passes(c: Candle) -> bool:
        return c.high > level if up else c.low < level

    last = len(candles) - 1
    if not home(candles[last].close):
        return None
    first = max(1, last - within)  # la ida más vieja que llega a tiempo
    for k in range(last - 1, first - 1, -1):
        if home(candles[k].close):  # la excursión empieza después
            first = k + 1
            break
    for start in range(first, last + 1):
        if departs(candles[start - 1].close) and passes(candles[start]):
            span = candles[start:]
            extreme = max(c.high for c in span) if up else min(c.low for c in span)
            return extreme, last - start
    return None


class PriceLevel(Alarm):
    """Suena cuando el precio llega a `level` (ayuda en el docstring del módulo)."""

    RULES: ClassVar[tuple[str, ...]] = (
        *(f"{mode}_{direction}" for mode in (*MODES, FAILED_BREAK) for direction in DIRECTIONS),
        "close_above",
        "close_below",
    )

    @classmethod
    def resolve_params(cls, params: Mapping[str, Any], trigger: str) -> dict[str, Any]:
        """Valida `level`, `mode`, `side` y `within` según el `trigger`, con los de por defecto.

        `within` va solo con `mode = "failed_break"`, y entonces entra siempre en los resueltos.
        """
        level = number(params, "level", positive=True)
        if trigger == "while":
            no_extra(params, {"level", "side"})
            if "side" not in params:
                raise ValueError("with trigger = 'while', params.side is required: above or below")
            return {"level": level, "side": choice(params, "side", SIDES)}
        no_extra(params, {"level", "mode", "side", "within"})
        resolved = {
            "level": level,
            "mode": choice(params, "mode", (*MODES, FAILED_BREAK), "touch"),
            "side": choice(params, "side", (*SIDES, "both"), "both"),
        }
        if resolved["mode"] == FAILED_BREAK:
            given = {"within": WITHIN, **params}
            resolved["within"] = integer(given, "within", minimum=0, maximum=MAX_WITHIN)
        elif "within" in params:
            raise ValueError(f"params.within only goes with mode = '{FAILED_BREAK}'")
        return resolved

    @classmethod
    def rules_for(cls, params: Mapping[str, Any], trigger: str) -> tuple[str, ...]:
        """Las de su `mode`, en las direcciones de su `side`; con `"while"`, la de su lado."""
        if trigger == "while":
            return ("close_above" if params["side"] == "above" else "close_below",)
        return tuple(
            f"{params['mode']}_{direction}"
            for direction, side in DIRECTIONS.items()
            if params["side"] in ("both", side)
        )

    @classmethod
    def warmup_for(cls, params: Mapping[str, Any], trigger: str) -> int:
        """Con `"cross"`, tres velas; con `"failed_break"`, `within` + 3; con `"while"`, una.

        Con `"cross"`: la última, su anterior (el cierre de referencia) y la de antes, para saber
        si la anterior ya cumplía la regla. Con `"failed_break"`: la vuelta, las `within` de antes
        en que pudo estar la ida y la anterior a la ida más vieja, que da su cierre de partida
        (`within` + 2), y una más para saber si la vela anterior ya fue una ruptura fallida. Todo
        su estado sale de esas velas, así que el Lab y el vivo suenan igual.
        """
        if trigger == "while":
            return 1
        if params["mode"] == FAILED_BREAK:
            return params["within"] + 3
        return 3

    @classmethod
    def lead_for(cls, params: Mapping[str, Any], trigger: str) -> int:
        """Las de su ventana sin la evaluada: su estado sale de ella (con `"while"`, ninguna)."""
        return cls.warmup_for(params, trigger) - 1

    def evaluate(self, window: deque[Candle]) -> None:
        """Mira si la última vela llega al nivel (o, con `"while"`, si cierra a su lado)."""
        if self.spec.trigger == "while":
            self.evaluate_while(window[-1])
        elif self.params["mode"] == FAILED_BREAK:
            self.evaluate_failed_break(list(window))
        else:
            self.evaluate_cross(window[-3], window[-2], window[-1])

    def evaluate_cross(self, before: Candle, previous: Candle, last: Candle) -> None:
        """Apunta `<mode>_up` o `<mode>_down` si `last` llega al nivel desde el cierre anterior.

        Solo si `previous` no llegaba ya (frente al cierre de `before`): la regla suena cuando
        pasa de falsa a verdadera, como `edge`. Como mucho suena una dirección: el cierre anterior
        está a un lado del nivel.
        """
        level, mode, side = self.params["level"], self.params["mode"], self.params["side"]
        for direction, field in zip(DIRECTIONS, MODES[mode], strict=True):
            if side not in ("both", DIRECTIONS[direction]):
                continue
            price = getattr(last, field)
            already = reaches(direction, level, before.close, getattr(previous, field))
            if reaches(direction, level, previous.close, price) and not already:
                values = {"level": level, "prev_close": previous.close, field: price}
                self.alert(f"{mode}_{direction}", values)

    def evaluate_failed_break(self, candles: list[Candle]) -> None:
        """Apunta `failed_break_up` o `failed_break_down` si la última vela es una vuelta.

        Solo si la vela anterior no fue ya una vuelta del mismo lado: como el toque, suena cuando
        empieza. Como mucho suena una dirección: la vuelta hacia arriba cierra debajo del nivel,
        y la de abajo, encima.
        """
        level, side, within = self.params["level"], self.params["side"], self.params["within"]
        for direction in DIRECTIONS:
            if side not in ("both", DIRECTIONS[direction]):
                continue
            if failed_break(direction, level, within, candles[:-1]):
                continue
            if found := failed_break(direction, level, within, candles):
                extreme, bars = found
                values = {"level": level, "extreme": extreme, "bars": float(bars)}
                self.alert(f"{FAILED_BREAK}_{direction}", values)

    def evaluate_while(self, last: Candle) -> None:
        """Apunta `close_above` o `close_below` (según `side`) si `last` cierra en su lado."""
        level, side = self.params["level"], self.params["side"]
        above = side == "above"
        state = last.close >= level if above else last.close <= level
        self.edge("close_above" if above else "close_below", state, {"level": level})
