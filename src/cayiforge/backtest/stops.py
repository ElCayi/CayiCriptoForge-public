"""Cuándo se dispara un stop o un take y a qué precio se llena, en funciones puras.

Sin Nautilus y sin estado, como `margin.py`: el simulador recorre la barra (`venue.py`) y aquí
solo se decide. Los porqués y las medidas, en docs/backtest.md, "Stops y takes".

En Hyperliquid los dos los dispara el mark, que cambia cada ~3 s, y al dispararse son una orden
taker. Con velas no hay mark, así que se supone que la vela lo dice (`reached`) y que el stop se
llena peor que su disparo (`slippage`). Un take no lleva nada de más: se llena en su disparo con el
`slippage_bps` de cualquier orden taker.

Las dos cifras son constantes y no campos de la config: lo medido no es configurable, y un campo
nuevo en `Venue` cambiaría los supuestos (`trials.assumptions`) de todas las familias de hoy.

`Tally` no decide nada: cuenta lo que los stops y takes hicieron dentro de velas gruesas, y estima
cuánto ganó de más el run por no saber el orden de los precios dentro de una vela (`escaped`; puede
ser más), para que lo digan el run y el veredicto de la incubación.
"""

from dataclasses import dataclass, field

# Lo que se desliza un stop como poco, en puntos básicos de su precio.
STOP_SLIPPAGE_BPS = 5.0

# Y, si es más, esta parte de lo que la vela pasó de él: en una vela grande, el mark llega tarde y
# el libro ya se ha ido. Medida con 20 645 disparos virtuales de cinco semanas; con un tercio, los
# stops salían mejor que la realidad.
STOP_OVERSHOOT_SHARE = 0.5


def reached(side: int, stop: bool, trigger: float, low: float, high: float) -> bool:
    """Dice si un recorrido del precio entre `low` y `high` dispara la orden. Tocar basta.

    El stop de un largo (vende) y el take de un corto (compra) se disparan al bajar; los otros dos,
    al subir. Es el único sitio que lo decide: cuando el simulador tenga el mark de ese minuto, la
    regla se cambia aquí (el stop, si llega cualquiera de los dos; el take, solo si llegan los dos).

    :param side: 1 si la orden compra, −1 si vende.
    :param stop: si es un stop; si no, un take.
    """
    falling = (side < 0) == stop
    return low <= trigger if falling else high >= trigger


def slippage(side: int, ref: float, low: float, high: float, slippage_bps: float) -> float:
    """Calcula cuánto peor que `ref` se llena un stop, en USDC por BTC.

    Lo mayor de tres: los `slippage_bps` de cualquier orden taker, `STOP_SLIPPAGE_BPS` y la mitad de
    lo que la vela pasó de `ref` (`STOP_OVERSHOOT_SHARE`). El que vende se llena en `ref` menos
    esto y el que compra, en `ref` más esto.

    :param side: 1 si el stop compra, −1 si vende.
    :param ref: el precio del disparo, o la apertura si la barra abrió ya más allá.
    :param low: el mínimo de la vela entera, no solo del tramo en que se disparó; igual `high`.
    """
    overshoot = high - ref if side > 0 else ref - low
    floor = ref * max(slippage_bps, STOP_SLIPPAGE_BPS) / 10_000
    return max(floor, STOP_OVERSHOOT_SHARE * overshoot)


def escaped(
    side: int, qty: float, fill: tuple[float, float], best: float, taker_fee: float
) -> float:
    """Estima cuánto mejor sale una vela porque un stop suyo no llegó a saltar, en USDC.

    La vela abrió y cerró (o redujo) una posición del lado `side`, y llegó al disparo de un stop que
    la estrategia envió al ver un fill de ella: si el precio pasó antes por él, el stop cerró `qty`
    en vez de lo que se cobró. Es la diferencia de equity al cierre de la vela, tirando a de más con
    lo que se sabe:
    - Con los mismos fills en los dos órdenes, lo único que cambia es el del stop: vende (o compra)
      `qty` a su precio en vez de tenerlo hasta el cierre. Son `qty` × (cierre − precio) y su
      comisión, exactos.
    - Si al saltar el stop una salida ya no se llena (era reduce-only, o la estrategia la cancela),
      se pierde además lo que esa salida mejoraba el cierre. Por eso `best` es lo mejor de los dos.
    - `qty` es lo más que pudo haber abierto de ese lado, en cualquier orden, y el precio, el peor.

    **Lo que le costó al run puede ser más.** No ve los stops que la estrategia habría enviado con
    los precios en el otro orden, ni una liquidación en él, ni lo que viene después de la vela
    (docs/backtest.md, "Stops y takes", "Lo que no cubre").

    :param side: 1 si la posición es larga, −1 si es corta.
    :param fill: el precio al que saltaría el stop y lo que se desliza cada BTC.
    :param best: lo mejor para la posición entre el cierre de la vela y los precios a que se redujo.
    """
    px, slip = fill
    return qty * (side * (best - px) + slip + px * taker_fee)


def unprotected_text(metrics: dict) -> str:
    """Escribe las posiciones que acabaron sin el stop que no se les aceptó, y cuál fue el primero.

    Para el aviso del run y la negativa de `freeze`.
    """
    n = metrics["positions_without_their_stop"]
    return (
        f"{n} {'position' if n == 1 else 'positions'} ended without the stop sent for "
        f"{'it' if n == 1 else 'them'}, which was not accepted. The first one: "
        f"{metrics['first_position_without_its_stop']}"
    )


@dataclass
class Tally:
    """Cuenta lo que hicieron los stops y takes de un run, sobre todo donde no se sabe en qué orden.

    **En todo el run**: las órdenes que se llenaron, enteras o en parte (`fill`), las que al
    dispararse pasaron de su tolerancia y se quedaron descansando (`missed`) y las que no se
    aceptaron (`rejected`).

    **En velas gruesas** (`watch`, `fill`): lo que hicieron ahí. Gruesa es la vela de ejecución que
    dura más de un minuto: la que ejecuta un hueco en el modo de incubación, o todas si
    `execution_bar` no es 1m. Dentro de ella, lo que hicieron los stops y los takes se supone
    (docs/backtest.md, "Stops y takes", "Lo que no cubre").

    **En cualquier vela, también de 1m** (`escape`): las que abrieron y cerraron (o redujeron) una
    posición y además llegaron al stop que la estrategia envió al ver uno de sus fills, y una
    estimación de lo que eso mejoró el run (`escaped`). Puede ser más.

    **Los stops que pudieron salir más tarde que en vivo** por un fill de dentro de una vela
    (`answers`; cuáles, en `venue.is_late`), también de 1m, los haya alcanzado o no y acabe como
    acabe la orden, y por qué cuenta el primero (`first_answer`): con alguno, el run no se congela
    (`freeze.stops_on_fills`).

    **Las posiciones que acabaron sin el stop que no se les aceptó** (`unprotected`;
    `venue.note_unprotected`), y qué pasó con el primero: tampoco se congela
    (`freeze.positions_without_stop`).

    Solo cuenta: no cambia ningún fill.
    """

    used: bool = False  # si la estrategia envió alguno: sin ellos, el run no dice nada
    stopped: bool = False  # y si alguno era un stop
    # Los que se llenaron, por el id de la orden.
    filled_stops: set[str] = field(default_factory=set)
    filled_takes: set[str] = field(default_factory=set)
    missed: int = 0
    rejected: int = 0
    # Los minutos de cada vela gruesa, por su cierre: con alguno vivo, y de esas, con un stop
    # enviado dentro (al ver un fill suyo, o disparado al enviarlo a su cierre).
    alive: dict[int, int] = field(default_factory=dict)
    answered: dict[int, int] = field(default_factory=dict)
    # Los que se llenaron en ellas y su PnL neto.
    stops: set[str] = field(default_factory=set)
    takes: set[str] = field(default_factory=set)
    pnl: float = 0.0
    answers: int = 0
    first_answer: str = ""
    unprotected: int = 0
    first_unprotected: str = ""
    round_trips: int = 0
    optimism: float = 0.0  # lo que se estima que mejoraron el run, en USDC
    optimism_share: float = 0.0  # la suma de la de cada vela entre la equity a su cierre

    def watch(self, close: int, minutes: int, answers: bool = False) -> None:
        """Apunta que en la vela que cierra en `close` hubo alguno vivo, si es gruesa.

        :param minutes: lo que dura la vela.
        :param answers: si es un stop enviado dentro de ella.
        """
        if minutes > 1:
            self.alive[close] = minutes
            if answers:
                self.answered[close] = minutes

    def fill(self, order: str, stop: bool, minutes: int, pnl: float) -> None:
        """Apunta un fill de un stop o de un take y, si fue en una vela gruesa, lo que realizó.

        :param pnl: lo que realiza, desde el precio medio de entrada, menos su comisión y su
            deslizamiento. Sin la comisión de entrada ni el funding.
        """
        (self.filled_stops if stop else self.filled_takes).add(order)
        if minutes > 1:
            (self.stops if stop else self.takes).add(order)
            self.pnl += pnl

    def escape(self, optimism: float, equity: float, again: bool = False) -> None:
        """Apunta una vela que se saltó su stop y lo que se estima que ganó con ello (`escaped`).

        :param optimism: en USDC.
        :param equity: la de la cuenta al cierre de la vela.
        :param again: si esa vela ya está contada, y esto es lo que le añade otro stop.
        """
        self.round_trips += not again
        self.optimism += optimism
        if equity > 0:
            self.optimism_share += optimism / equity

    def metrics(self) -> dict:
        """Devuelve las métricas del run; ninguna si no envió stops ni takes."""
        if not self.used:
            return {}
        return {
            "stops_filled": len(self.filled_stops),
            "takes_filled": len(self.filled_takes),
            "stops_missed": self.missed,
            "stops_rejected": self.rejected,
            "coarse_stop_minutes": sum(self.alive.values()),
            "coarse_stop_minutes_answered": sum(self.answered.values()),
            "coarse_stops_filled": len(self.stops),
            "coarse_takes_filled": len(self.takes),
            "coarse_stops_pnl": self.pnl,
            **(
                {
                    "stops_sent_on_fills": self.answers,
                    **({"first_stop_sent_on_fill": self.first_answer} if self.answers else {}),
                    "positions_without_their_stop": self.unprotected,
                    **(
                        {"first_position_without_its_stop": self.first_unprotected}
                        if self.unprotected
                        else {}
                    ),
                    "round_trips_past_stop": self.round_trips,
                    "round_trip_estimate": self.optimism,
                    "round_trip_estimate_share": self.optimism_share,
                }
                if self.stopped
                else {}
            ),
        }
