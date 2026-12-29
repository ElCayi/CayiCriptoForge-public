"""La alarma: un `Actor` de Nautilus que mira cada vela cerrada y apunta un aviso si suena.

Es un `Actor` y nunca una `Strategy` (Al-forma): no hereda `submit_order`. Un test recorre el
paquete y falla si alguna clase hereda de `Strategy`, y solo se cargan alarmas de
`cayiforge.alarms` que no lo sean (`config.alarm_class`). Esto evita errores, no es una garantía:
un Actor también llega a la caché y al bus de mensajes. La garantía real es que el proceso que
repite alarmas no tiene cliente de ejecución ni claves (`replay.refuse_keys`).

La alarma solo apunta el aviso: lo entrega a un sumidero que le dan al construirla (en el Lab, la
lista de `replay`; en vivo, la bandeja). No manda nada a la red ni usa `publish_signal`, que se
ata a la 1.x y solo admite números o texto.

Una subclase declara sus reglas (`RULES`, y cuáles da con sus parámetros, `rules_for`), cuántas
velas necesita para evaluar (`warmup_for`) y
cuántas previas para sonar como con toda la historia (`lead_for`), valida sus parámetros
(`resolve_params`, con los ayudantes del final de este módulo) y, en cada vela, dice qué ha
sonado (`evaluate`). Para una condición que dura (el %B fuera de las bandas)
usa `edge`, que aplica el `trigger`: con `"cross"`, solo cuando empieza; con `"while"`, mientras
dure. La receta, en docs/alarmas.md ("Añadir una alarma").
"""

import math
from collections import deque
from collections.abc import Callable, Mapping
from typing import Any, ClassVar, NamedTuple

from nautilus_trader.common.actor import Actor
from nautilus_trader.config import ActorConfig
from nautilus_trader.model.data import Bar

from cayiforge.alarms import config
from cayiforge.alarms.alert import Alert, is_int, is_number
from cayiforge.alarms.config import AlarmSpec
from cayiforge.data.bars import INTERVALS, bar_type

Values = Mapping[str, float | None]
Sink = Callable[[Alert], None]
# Las velas cerradas que ve el vivo, como mucho: la API da las 5000 últimas y una es la que sigue
# abierta (medido; docs/datos.md). Ninguna alarma puede necesitar más (`AlarmSpec`): con más, el
# Lab vería lo que el vivo no ve.
LIVE_CLOSED_BARS = 5000 - 1


class Candle(NamedTuple):
    """Una vela cerrada en números: su cierre en ms y OHLC como los pinta el panel."""

    close_ms: int
    open: float
    high: float
    low: float
    close: float


def candle(bar: Bar) -> Candle:
    """Pasa una barra de Nautilus a `Candle`, con los precios redondeados a su precisión.

    Como `panel.chart.catalog_candles`: `as_double()` deja ruido de coma flotante
    (58998.899999999994), y el indicador tiene que ver los mismos números que el gráfico.

    :raises ValueError: si la barra no cierra en un ms entero (las del catálogo cierran en
        minutos enteros).
    """
    if bar.ts_event % 1_000_000:
        raise ValueError(f"bar closes at {bar.ts_event} ns, not on a whole ms")
    prices = (bar.open, bar.high, bar.low, bar.close)
    o, h, lo, c = (round(p.as_double(), p.precision) for p in prices)
    return Candle(bar.ts_event // 1_000_000, o, h, lo, c)


class Alarm(Actor):
    """Base de las alarmas: guarda las últimas velas, evalúa al cierre y apunta los avisos.

    "Una vez por cierre de vela": solo se evalúa con velas cerradas, y como mucho un aviso por
    (alarma, regla, vela). Antes de tener `warmup` velas no evalúa. Un hueco de datos no la
    reinicia: la vela anterior es la última que llegó.
    """

    RULES: ClassVar[tuple[str, ...]] = ()  # la lista cerrada de reglas de la clase

    def __init_subclass__(cls, **kwargs: object) -> None:
        """Toma el hash del módulo de la alarma al definirse, si nadie lo tomó antes de importarlo.

        `config.alarm_class` lo toma justo antes de importar el módulo; esto cubre el módulo que
        otro código importó antes (un test, p. ej.): el disco, recién leído al importarlo.
        """
        super().__init_subclass__(**kwargs)
        if config.own_module(cls.__module__):
            config.loaded_sha256(cls.__module__)

    def __init__(self, spec: AlarmSpec, sink: Sink, engine_sha256: str) -> None:
        """Construye la alarma de `spec` (ya resuelta), que entrega cada aviso a `sink`.

        :raises ValueError: si `spec` es de otra clase de alarma.
        """
        if config.alarm_class(spec.path) is not type(self):
            raise ValueError(f"{spec.path} is not {type(self).__name__}")
        super().__init__(ActorConfig(component_id=f"Alarm-{spec.name}"))
        self.spec = spec
        self.params: Mapping[str, Any] = spec.params
        self.sink = sink
        self.engine_sha256 = engine_sha256
        self.alarm_sha256 = spec.alarm_sha256
        self.alarm_bar_type = bar_type(spec.instrument, INTERVALS[spec.bar])
        self.window: deque[Candle] = deque(maxlen=self.warmup)
        self.previous: dict[str, bool] = {}  # el último estado evaluable de cada regla (`edge`)
        self.fired: set[str] = set()  # las reglas que ya sonaron en la vela en curso

    @classmethod
    def resolve_params(cls, params: Mapping[str, Any], trigger: str) -> dict[str, Any]:
        """Valida `params` y devuelve los resueltos, con los de por defecto puestos.

        Los resueltos entran en `alarm_sha256`: la misma alarma escrita con o sin un valor por
        defecto tiene un solo hash. Solo pueden ser `str`, `bool`, `int` o `float` finitos
        (`AlarmSpec` lo comprueba). Se le vuelven a pasar los ya resueltos (al copiar un
        `AlarmSpec` con `dataclasses.replace`), así que con ellos tiene que devolver lo mismo.

        :raises ValueError: si alguno sobra, falta o no vale.
        """
        raise NotImplementedError

    @classmethod
    def rules_for(cls, params: Mapping[str, Any], trigger: str) -> tuple[str, ...]:
        """Dice qué reglas de `RULES` da la alarma de `params` (resueltos); por defecto, todas.

        La que con sus parámetros solo puede dar algunas (el nivel de precio con `side = "above"`)
        lo dice aquí: el Lab cuenta los avisos de cada una, con sus ceros, y un cero de una regla
        que nunca puede sonar engañaría. `alert` se niega a apuntar una que no esté.
        """
        return cls.RULES

    @classmethod
    def warmup_for(cls, params: Mapping[str, Any], trigger: str) -> int:
        """Dice cuántas velas necesita la alarma de `params` (resueltos), la evaluada incluida.

        De 1 a `LIVE_CLOSED_BARS` (`AlarmSpec` lo impone). En vivo se le darán más, si caben:
        al menos 10 veces el periodo de su indicador más largo, para que una EMA olvide su inicio
        (run 38). SMA y Bollinger no dependen del inicio: les basta con esto.
        """
        raise NotImplementedError

    @classmethod
    def lead_for(cls, params: Mapping[str, Any], trigger: str) -> int:
        """Dice cuántas velas antes de la primera evaluada necesita para que suene como con más.

        Con ellas, la primera vela suena igual que si la alarma llevara toda la historia: es lo
        que lee de más el Lab antes de un tramo y lo que cuenta su aviso de calentamiento. Al
        menos `warmup_for` - 1 (las de la ventana); una más si usa `edge` con `"cross"`, que
        compara con la evaluación de la vela anterior; ninguna con una regla que solo mira la
        última vela. Hasta `LIVE_CLOSED_BARS` - 1 (`AlarmSpec` lo impone): el vivo evalúa la
        última de las velas que ve.
        """
        raise NotImplementedError

    @property
    def warmup(self) -> int:
        """Cuántas velas necesita para evaluar (`warmup_for` con sus parámetros)."""
        return self.spec.warmup

    def evaluate(self, window: deque[Candle]) -> None:
        """Mira la última vela de `window` (y las anteriores) y apunta lo que suene con `alert`."""
        raise NotImplementedError

    def on_start(self) -> None:
        """Se suscribe a las velas de su instrumento e intervalo."""
        self.subscribe_bars(self.alarm_bar_type)

    def on_bar(self, bar: Bar) -> None:
        """Guarda la vela cerrada y, con el calentamiento hecho, la evalúa."""
        self.window.append(candle(bar))
        self.fired = set()
        if len(self.window) == self.warmup:
            self.evaluate(self.window)

    def edge(self, rule: str, state: bool | None, values: Values) -> None:
        """Aplica el `trigger` a una condición que dura, y apunta el aviso si toca.

        Con `"cross"`, suena cuando `state` pasa de falso a verdadero frente a la última vela en
        que se pudo evaluar; con `"while"`, en cada vela en que es verdadero. `state` None (un
        indicador sin valor) no suena ni cuenta como "anterior".
        """
        if state is None:
            return
        before = self.previous.get(rule)
        self.previous[rule] = state
        if state and (self.spec.trigger == "while" or before is False):
            self.alert(rule, values)

    def alert(self, rule: str, values: Values) -> None:
        """Apunta el aviso de `rule` en la última vela, con sus `values`, y lo entrega al sumidero.

        :raises ValueError: si `rule` no es de `RULES` o no la pueden dar sus parámetros
            (`rules_for`), o ya sonó en esta vela.
        """
        if rule not in self.RULES:
            raise ValueError(f"{type(self).__name__} has no rule {rule!r}")
        if rule not in self.spec.rules:
            raise ValueError(
                f"{type(self).__name__} gave {rule!r}, which its params cannot give (rules_for: "
                f"{', '.join(self.spec.rules)})"
            )
        if rule in self.fired:
            raise ValueError(f"rule {rule!r} already fired on this bar")
        self.fired.add(rule)
        last = self.window[-1]
        self.sink(
            Alert(
                alarm=self.spec.name,
                alarm_sha256=self.alarm_sha256,
                engine_sha256=self.engine_sha256,
                rule=rule,
                instrument=self.spec.instrument,
                bar=self.spec.bar,
                bar_close=last.close_ms,
                close=last.close,
                values=values,
                urgent=self.spec.urgent,
            )
        )


# Ayudantes para `resolve_params`: cada uno lee y valida un parámetro, con un error que dice cuál.


def number(params: Mapping[str, Any], name: str, *, positive: bool = False) -> float:
    """Lee el parámetro `name` como número finito (un int vale; un bool, no).

    :raises ValueError: si falta, no es un número o, con `positive`, no es mayor que 0.
    """
    x = params.get(name)
    if is_number(x):
        try:
            finite = math.isfinite(x)
        except OverflowError:  # un entero que no cabe en un float
            finite = False
        if finite and not (positive and x <= 0):
            return float(x)
    kind = "a positive number" if positive else "a number"
    raise ValueError(f"params.{name} must be {kind}, got {x!r}")


def integer(
    params: Mapping[str, Any], name: str, *, minimum: int, maximum: int | None = None
) -> int:
    """Lee el parámetro `name` como entero de `minimum` (a `maximum`, si se da); un bool, no.

    :raises ValueError: si falta, no es un entero o se sale del rango.
    """
    x = params.get(name)
    if not is_int(x) or x < minimum or (maximum is not None and x > maximum):
        span = f"of {minimum} or more" if maximum is None else f"from {minimum} to {maximum}"
        raise ValueError(f"params.{name} must be an integer {span}, got {x!r}")
    return x


def choice(
    params: Mapping[str, Any], name: str, options: tuple[str, ...], default: str | None = None
) -> str:
    """Lee el parámetro `name`, que tiene que ser uno de `options`; si falta, `default` (si hay)."""
    x = params.get(name, default)
    if x not in options:
        raise ValueError(f"params.{name} must be one of {', '.join(options)}; got {x!r}")
    return str(x)


def no_extra(params: Mapping[str, Any], allowed: set[str]) -> None:
    """Falla si `params` trae alguno que no está en `allowed`."""
    if extra := sorted(set(params) - allowed):
        raise ValueError(f"unknown params: {', '.join(extra)}")
