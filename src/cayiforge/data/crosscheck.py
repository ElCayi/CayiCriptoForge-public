"""Cuadra lo grabado en el servidor con las velas oficiales que da hoy la API de Hyperliquid.

Un servidor comprometido podría mandar velas verosímiles pero falsas, que pasan todas las
comprobaciones de forma de `recorded`. La API da las 5000 últimas velas oficiales de cada
intervalo: de 1m unos 3,5 días, de 5m 17, de 15m 52, de 30m 104, de 1h unos 208, de 4h unos 2,3
años y de 1d toda la historia. Cada vela grabada se compara con la oficial de su mismo intervalo
mientras la API la tenga, y después, agregada con las de su tramo (apertura de la primera,
cierre de la última, máximo, mínimo, suma de volúmenes y de operaciones), con la vela oficial
del menor intervalo mayor que cubra ese tramo entero: tiene que dar **exactamente** lo mismo,
agregado como agrega Hyperliquid. Si no, es un incidente (`recorded.Suspicious`). Cuanto más
vieja, más grueso el tramo y menos se ve: un tramo agregado no dice nada del camino de dentro
(las aperturas y cierres intermedios).

Cómo agrega Hyperliquid (visto en su API el 2026-11-16, sin documentación oficial): un minuto
sin operaciones le da una vela plana al cierre anterior, con volumen y operaciones a 0, pero
si es el primero del tramo, la vela mayor abre con la primera operación real. Así que las velas
vacías del principio de un tramo no aportan apertura, máximo ni mínimo, si cada una es plana y
vale exactamente el cierre de la vela oficial anterior del mismo nivel (`flat_at`). Eso no deja
hueco: el precio de la vacía queda atado a un cierre oficial, y mover operaciones del primer
minuto al segundo es cambiar el camino de dentro. Sin vela oficial anterior (la primera de la
ventana de la API de cada nivel), o con el tramo entero vacío, se agrega como siempre: el lado
pesimista.

Lo que no se puede cuadrar no se usa: la ingesta solo toma lo que devuelve `Coverage.sources`.
No se puede con lo recién cerrado (se cuadra en el siguiente pull), con lo de un tramo al que le
faltan velas grabadas, ni con lo que no tiene vela oficial. Qué está cerrado lo decide el reloj
del PC, no el `fin`. Que las velas de un tramo con huecos no se usen nunca, aunque las demás
estén bien, es una decisión: si no, a un atacante le bastaría quitar una vela de
cada tramo para que nada fuera cuadrable y colar el resto.

Lo recién cerrado al grabarlo lo vuelve a grabar el archivo siguiente (el solape), así que solo
puede quedarse así en el más nuevo; en otro es un incidente, salvo en dos casos (`lost_reason`).
Tras un silencio del grabador en ese intervalo más largo que la ventana de la API (en 1m, unos
3,5 días; un apagón): entonces el archivo siguiente trae la ventana entera, que ya no llega a
esas velas, y ningún grabador honrado podía volver a grabarlas. O si el archivo siguiente se
ignoró al desbloquear: lo decidió una persona en el PC, y sin esa excepción el registro quedaría
bloqueado para siempre. Esas velas se cuentan aparte (`Coverage.outage`, con cada caso en
`Coverage.lost`) y no se usan nunca, como las de su tramo. No abre ningún hueco: lo que no se
cuadra no entra, y lo único que gana un servidor que finja un apagón es que unas velas suyas no
se usen, lo mismo que ya consigue quitando una vela de un tramo. Ese incidente era una alarma,
no la protección: de él queda la línea del pull que nombra cada caso.

Lo ya cuadrado en un pull aceptado queda fijado (`ledger.pinned`): si un tramo cuyas velas son
todas fijadas, y vienen del mismo archivo sin cambiar, deja de cuadrar, es que Hyperliquid ha
cambiado su vela oficial (una corrección, o una rareza de su historia agregada). Eso no es un
incidente, sino una nota (`Coverage.changes`), y la versión que vale sigue siendo la fijada (la
ingesta usa la primera cuadrada). Un tramo con alguna vela sin fijar sí lo es.

Comprobado con datos reales el 2026-11-16: todas las parejas de intervalos dan exactamente lo
oficial, con la regla de las vacías (sin ella, 1 tramo de 1m→5m de cada ~1000), salvo el 1d
del 2025-04-20, que en la API solo cubre de 08:00 a 24:00 (una anomalía de la historia
oficial). Ninguna vela de SOUTH llega a él: graba hasta 15m, y la más vieja que admite
`recorded` es de 2026-09. north graba hasta 1d, y sus velas de 4h pueden llegar
(docs/caducidades.md). docs/servidor.md, "Modelo de amenaza", dice qué cobertura queda.
"""

from dataclasses import dataclass, field
from decimal import Decimal

import pandas as pd

from cayiforge.data.bars import INTERVALS
from cayiforge.data.ledger import file_name
from cayiforge.data.recorded import API_ROWS, Candle, Suspicious

OFFICIAL = ("1m", "5m", "15m", "30m", "1h", "4h", "1d")
# Una vela se da por definitiva este rato después de cerrar: Hyperliquid ha corregido alguna vez
# el volumen de una vela ya cerrada. Las más nuevas, grabadas u oficiales, esperan a otro día.
SETTLE = pd.Timedelta("15min")
SHOWN = 20  # tramos que no cuadran que se enseñan en el aviso; los archivos se nombran todos
# Lo más que puede pasar desde el `fin` de un archivo hasta que la API arma su respuesta, según el
# grabador (server/hl-recorder/; un test lo ata): la cota dura, el TimeoutStartSec=20min con que
# systemd corta una ejecución (los timeouts de urllib son por operación, no de reloj), más su
# reloj desviado del de la API (MAX_CLOCK_SKEW_S, 60 s). Mientras, la ventana puede correrse.
REQUEST_DELAY = pd.Timedelta("21min")


class Mismatch(Suspicious):
    """Un tramo de velas grabadas que no da la vela oficial: dice de qué archivos salen.

    Son los que se pueden ignorar después (`quarantine.unblock`), si fue cosa de Hyperliquid.
    """

    def __init__(self, reason: str, files: dict[str, list[int]]) -> None:
        super().__init__(reason)
        self.files = files  # por archivo, las aperturas en ms de sus velas en el tramo


@dataclass
class Coverage:
    """Cuántas velas cerradas de un intervalo grabado se cuadraron, y por qué no las demás.

    Cerradas al grabarlas y, según el reloj del PC, hace al menos SETTLE: un `fin` en el futuro
    no adelanta ninguna.
    """

    closed: int = 0
    verified: dict[str, int] = field(default_factory=dict)  # por intervalo oficial
    fresh: int = 0  # cerradas hace menos de SETTLE al grabarlas o al comprobarlas
    incomplete: int = 0  # a su tramo le faltan velas grabadas: nunca se usan
    no_official: int = 0  # ninguna vela oficial cubre su tramo
    # Recién cerradas al grabarlas que ningún archivo podía volver a traer (`lost_reason`): fuera
    # de la ventana de la API tras un apagón, o tras un archivo ignorado. Nunca se usan.
    outage: int = 0
    lost: list[str] = field(default_factory=list)  # cuáles y por qué, un texto por caso
    changed: int = 0  # fijadas en un pull anterior, y la vela oficial ha cambiado desde entonces
    changes: list[str] = field(default_factory=list)  # qué cambió, un texto por tramo oficial
    # Las cuadradas: su apertura y el `fin` del archivo del que sale la versión cuadrada, en ms.
    # Es lo único grabado que puede usar la ingesta.
    sources: dict[int, int] = field(default_factory=dict)

    def __str__(self) -> str:
        levels = ", ".join(f"{n:,} against {o}" for o, n in self.verified.items()) or "none"
        return (
            f"{self.closed:,} closed: checked {levels}; not checkable: {self.fresh:,} too fresh, "
            f"{self.incomplete:,} in a span with missing recordings, "
            f"{self.no_official:,} with no official candle"
            + (f"; {self.changed:,} checked before, and no longer adding up to their official "
               "candle" if self.changed else "")
            + (f"; {self.outage:,} just closed when recorded and never recorded again: "
               + "; ".join(self.lost) if self.outage else "")
        )  # fmt: skip


def step_ms(name: str) -> int:
    """Duración del intervalo `name` en milisegundos."""
    return int(INTERVALS[name].delta / pd.Timedelta("1ms"))


def verify(
    recorded: dict[str, dict[int, tuple[Candle, int]]],
    official: dict[str, list[dict]],
    now: pd.Timestamp,
    pinned: dict[str, set[int]] | None = None,
    starts: dict[str, dict[int, int | None]] | None = None,
) -> dict[str, Coverage]:
    """Cuadra cada intervalo grabado con las velas oficiales.

    :param recorded: por intervalo, la última versión grabada de cada vela (por su apertura en
        ms), con el `fin` en ms del archivo de donde sale (`recorded.Pull.candles`).
    :param official: por intervalo oficial, la respuesta de `candleSnapshot` de hoy.
    :param pinned: por intervalo, las aperturas de las velas de `recorded` que vienen tal como
        se fijaron en un pull aceptado (`ledger.pinned_candles`).
    :param starts: por intervalo, la apertura en ms de la primera vela de cada archivo, o None
        si se ignoró al desbloquear, por su `fin` en ms (`recorded.Pull.starts`). Sin él, ningún
        apagón ni archivo ignorado excusa una vela recién cerrada.
    :returns: la cobertura de cada intervalo grabado.
    :raises Suspicious: si algún tramo con alguna vela sin fijar no cuadra (`Mismatch`, con
        todos los que no cuadran), o si una vela recién cerrada al grabarla no está en el
        archivo más nuevo de su intervalo y el siguiente archivo pudo traerla (`lost_reason`).
    """
    settle_ms = int(SETTLE / pd.Timedelta("1ms"))
    now_ms = int(now.timestamp() * 1000)
    settled = {
        o: {c["t"]: c for c in rows if c["t"] + step_ms(o) + settle_ms <= now_ms}
        for o, rows in official.items()
    }
    known = {o: {c["t"] for c in rows} for o, rows in official.items()}
    pinned = pinned or {}
    starts = starts or {}
    coverage: dict[str, Coverage] = {}
    failed: list[Mismatch] = []
    for interval, versions in recorded.items():
        coverage[interval], spans = verify_interval(
            interval,
            versions,
            settled,
            known,
            settle_ms,
            now_ms,
            pinned.get(interval, set()),
            starts.get(interval, {}),
        )
        failed += spans
    if failed:
        raise joined(failed)
    return coverage


def verify_interval(
    interval: str,
    versions: dict[int, tuple[Candle, int]],
    official: dict[str, dict[int, dict]],
    known: dict[str, set[int]],
    settle_ms: int,
    now_ms: int,
    pinned: set[int],
    starts: dict[int, int | None],
) -> tuple[Coverage, list[Mismatch]]:
    """Cuadra un intervalo grabado; `official` solo trae las velas oficiales ya definitivas.

    :returns: la cobertura y, de cada tramo que no cuadra, por qué.
    """
    step = step_ms(interval)
    closed = {
        t: (c, fetched)
        for t, (c, fetched) in versions.items()
        if t + step <= min(fetched, now_ms - settle_ms)
    }
    ready = {t: c for t, (c, fetched) in closed.items() if t + step + settle_ms <= fetched}
    # Lo recién cerrado al grabarlo se vuelve a grabar en el siguiente archivo (el solape de 60
    # velas), así que en uno honrado solo queda así en el más nuevo, salvo tras un apagón más
    # largo que la ventana de la API o un archivo ignorado. Si no, nunca llegaría a cuadrarse: un
    # servidor que lo manda así quiere esquivar el cuadre.
    newest = max((fetched for _, fetched in versions.values()), default=0)
    lost_by: dict[int, list[int]] = {}  # por el `fin` del archivo que no las trae
    for t, (_, fetched) in closed.items():
        if t in ready or fetched == newest:
            continue
        end = lost_reason(t, fetched, step, starts)
        if end is None:
            start = pd.Timestamp(t, unit="ms", tz="UTC")
            raise Suspicious(
                f"the server's {interval} candle opening {start:%Y-%m-%d %H:%M} UTC was only "
                "just closed when recorded, yet no newer recording has it"
            )
        lost_by.setdefault(end, []).append(t)
    lost = {t for opens in lost_by.values() for t in opens}
    coverage = Coverage(
        closed=len(closed),
        fresh=len(closed) - len(ready) - len(lost),
        outage=len(lost),
        lost=[
            lost_note(interval, end, opens, starts[end]) for end, opens in sorted(lost_by.items())
        ],
    )
    levels = [o for o in OFFICIAL if o in official and step_ms(o) >= step]
    # Por tramo oficial ya mirado: None si cuadra, la nota de que Hyperliquid lo ha cambiado, o
    # por qué no cuadra.
    checked: dict[tuple[str, int], str | Mismatch | None] = {}
    for t in ready:
        # Por qué no se pudo, si no se puede en ningún intervalo oficial. Lo que solo es reciente
        # se podrá otro día; lo incompleto, nunca.
        reasons: set[str] = set()
        for level in levels:
            span = step_ms(level)
            start = t // span * span
            if start not in known[level]:
                continue
            if start not in official[level]:
                reasons.add("fresh")
                continue
            spots = range(start, start + span, step)
            if any(m not in ready for m in spots):
                # Las perdidas ya no se grabarán: su tramo queda incompleto.
                later = all(m in closed and m not in lost for m in spots)
                reasons.add("fresh" if later else "incomplete")
                continue
            if (level, start) not in checked:
                try:
                    change = check_span(
                        interval,
                        {m: (ready[m], versions[m][1]) for m in spots},
                        level,
                        official[level][start],
                        pinned,
                        flat_at(official[level].get(start - span)),
                    )
                except Mismatch as e:
                    change = e
                checked[(level, start)] = change
                if isinstance(change, str):
                    coverage.changes.append(change)
            outcome = checked[(level, start)]
            if isinstance(outcome, Mismatch):
                break
            if outcome:
                coverage.changed += 1
                break
            coverage.verified[level] = coverage.verified.get(level, 0) + 1
            coverage.sources[t] = versions[t][1]
            break
        else:
            why_not = next((r for r in ("fresh", "incomplete") if r in reasons), "no_official")
            setattr(coverage, why_not, getattr(coverage, why_not) + 1)
    return coverage, [e for e in checked.values() if isinstance(e, Mismatch)]


def lost_reason(t: int, fetched: int, step: int, starts: dict[int, int | None]) -> int | None:
    """Dice si la vela recién cerrada `t` del archivo `fetched` se perdió sin culpa del servidor.

    Mira solo el archivo siguiente de su intervalo (por `fin`), que en uno honrado la vuelve a
    grabar (el solape). No la trae, y es inocente, en dos casos:

    - Se ignoró al desbloquear: lo decidió una persona en el PC, por nombre y sha256, y nada de
      él se mira.
    - Tras un apagón más largo que la ventana de la API: empieza después de `t` y donde empieza
      la ventana entera, así que su respuesta ya no llegaba a `t`. La ventana entera son
      `API_ROWS` velas contando la abierta en su `fin`: así viene el primer archivo tras un
      corte largo. Se le da de margen `REQUEST_DELAY`, lo que puede correrse la ventana antes de que
      la API responda. Solo se mira dónde empieza: si luego le faltan velas, sus tramos quedan
      incompletos y no se usan.

    Si el siguiente empieza tarde sin empezar donde la ventana entera (un hueco fingido), o
    empieza antes de `t` y no la tiene, pudo traerla: es un incidente.

    :param t: la apertura en ms de la vela.
    :param fetched: el `fin` en ms del archivo más nuevo que la tiene.
    :param step: la duración del intervalo en ms.
    :param starts: por `fin` en ms, la apertura en ms de la primera vela de cada archivo del
        intervalo, o None si se ignoró (`recorded.Pull.starts`).
    :returns: el `fin` del archivo siguiente si es inocente; si no, None.
    """
    end = min((e for e in starts if e > fetched), default=None)
    if end is None:
        return None
    first = starts[end]
    if first is None:
        return end
    delay = int(REQUEST_DELAY / pd.Timedelta("1ms"))
    window_start = (end + delay) // step * step - (API_ROWS - 1) * step
    return end if t < first <= window_start else None


def lost_note(interval: str, end: int, opens: list[int], first: int | None) -> str:
    """Nombra unas velas perdidas sin culpa del servidor (`lost_reason`): cuáles y por qué.

    Así se distingue un apagón nuevo de uno ya conocido, que se repite en cada pull.
    """
    since, until = (pd.Timestamp(t, unit="ms", tz="UTC") for t in (min(opens), max(opens)))
    which = f"{len(opens):,} from {since:%Y-%m-%d %H:%M} to {until:%Y-%m-%d %H:%M} UTC"
    name = file_name(interval, end)
    if first is None:
        return f"{which}, which only {name} would have recorded again, and it was ignored"
    back = pd.Timestamp(first, unit="ms", tz="UTC")
    return (
        f"{which}, gone from the API's window when the server recorded again (an outage: "
        f"{name} starts at {back:%Y-%m-%d %H:%M} UTC)"
    )


def joined(failed: list[Mismatch]) -> Mismatch:
    """Junta en un solo incidente los tramos que no cuadran, para decidir qué ignorar."""
    if len(failed) == 1:
        return failed[0]
    files: dict[str, set[int]] = {}
    for e in failed:
        for name, opens in e.files.items():
            files.setdefault(name, set()).update(opens)
    more = len(failed) - SHOWN
    return Mismatch(
        f"{len(failed)} spans do not add up:"
        + "".join(f"\n    - {e}" for e in failed[:SHOWN])
        + (f"\n    - and {more} more" if more > 0 else "")
        + f"\n    Their candles not checked before come from {', '.join(sorted(files))}",
        {name: sorted(opens) for name, opens in sorted(files.items())},
    )


def flat_at(previous: dict | None) -> Decimal | None:
    """Da el precio al que pueden estar planas las velas vacías del principio de un tramo.

    Es el cierre de la vela oficial anterior del mismo nivel, `previous`; sin ella, None, y las
    vacías se agregan como las demás. Tiene que ser la oficial: el cierre grabado anterior no se
    cuadra si su tramo está incompleto, y un atacante que quitara una vela de ese tramo podría
    poner la anterior y la vacía planas a un precio inventado.
    """
    return None if previous is None else Decimal(previous["c"])


def check_span(
    interval: str,
    members: dict[int, tuple[Candle, int]],
    level: str,
    candle: dict,
    pinned: set[int],
    flat: Decimal | None = None,
) -> str | None:
    """Comprueba que las velas grabadas `members`, agregadas, dan la oficial `candle`.

    :param members: por apertura en ms, en orden, cada vela y el `fin` en ms de su archivo.
    :param pinned: las aperturas de las velas que vienen tal como se fijaron en un pull aceptado.
    :param flat: el precio de las vacías del principio del tramo que no cuentan (`flat_at`).
    :returns: None si la dan; si no y están todas fijadas, la nota de qué ha cambiado.
    :raises Mismatch: si no la dan exactamente y alguna no está fijada. Solo nombra los archivos
        de las no fijadas: una fijada que cambia es cosa de Hyperliquid, no la causa.
    """
    mine = aggregate([c for c, _ in members.values()], with_trades="n" in candle, flat=flat)
    theirs = summary(candle, with_trades="n" in candle)
    if mine == theirs:
        return None
    start = pd.Timestamp(candle["t"], unit="ms", tz="UTC")
    if pinned.issuperset(members):
        return (
            f"the official {level} candle opening {start:%Y-%m-%d %H:%M} UTC no longer adds up: "
            f"it is now {show(theirs)}, but the server's {interval} candles for it, checked in an "
            f"earlier pull and unchanged since, add up to {show(mine)}. Hyperliquid changed it, "
            "or aggregates it in a way this check does not follow. Not an incident: the version "
            "first checked is the one used."
        )
    files: dict[str, list[int]] = {}
    before: set[str] = set()
    for t, (_, end_ms) in members.items():
        name = file_name(interval, end_ms)
        if t in pinned:
            before.add(name)
        else:
            files.setdefault(name, []).append(t)
    checked = sorted(before - set(files))
    raise Mismatch(
        f"the server's {interval} candles for the {level} span opening {start:%Y-%m-%d %H:%M} "
        f"UTC add up to {show(mine)}, but the official {level} candle is {show(theirs)} "
        f"(from {', '.join(sorted(files))}"
        + (f"; checked before: {', '.join(checked)}" if checked else "")
        + ")",
        files,
    )


def aggregate(members: list[Candle], with_trades: bool, flat: Decimal | None = None) -> tuple:
    """Agrega velas seguidas en una: (apertura, máximo, mínimo, cierre, volumen, operaciones).

    :param flat: con un precio, las velas del principio sin operaciones ni volumen y planas a
        ese precio no aportan apertura, máximo ni mínimo, salvo que lo estén todas (como agrega
        Hyperliquid, docstring del módulo).
    """
    trades = sum(m.trades for m in members) if with_trades else None
    lead = 0
    while flat is not None and lead < len(members) and empty_at(members[lead], flat):
        lead += 1
    priced = members[lead:] or members
    return (
        Decimal(priced[0].open),
        max(Decimal(m.high) for m in priced),
        min(Decimal(m.low) for m in priced),
        Decimal(members[-1].close),
        sum((Decimal(m.volume) for m in members), Decimal(0)),
        trades,
    )


def empty_at(candle: Candle, price: Decimal) -> bool:
    """Dice si `candle` no tiene operaciones ni volumen y está plana a `price`."""
    prices = (candle.open, candle.high, candle.low, candle.close)
    return (
        candle.trades == 0
        and Decimal(candle.volume) == 0
        and all(Decimal(p) == price for p in prices)
    )


def summary(candle: dict, with_trades: bool) -> tuple:
    """Resume una vela como `aggregate`, para compararlas."""
    return (
        Decimal(candle["o"]),
        Decimal(candle["h"]),
        Decimal(candle["l"]),
        Decimal(candle["c"]),
        Decimal(candle["v"]),
        candle["n"] if with_trades else None,
    )


def show(values: tuple) -> str:
    """Escribe un resumen de `aggregate` como O/H/L/C V nN."""
    o, h, low, c, v, n = values
    return f"{o}/{h}/{low}/{c} V{v}" + ("" if n is None else f" n{n}")
