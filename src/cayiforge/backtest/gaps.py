"""Cuenta los huecos de una incubación según la regla sellada en la congelada (`gaps`).

La regla va dentro del archivo congelado (`freeze.gap_rule`; docs/backtest.md, "Incubación"): qué
minutos entran, de qué clase es cada uno y qué clases son hueco. Aquí solo se cuentan: compararlos
con el tope y dar el veredicto es del juez de la incubación.

Lo pesimista: sin poder leer enteros los registros con que se clasifica, se niega (`CannotCount`),
y un minuto que no sabe clasificar cuenta como hueco.

Fuera del hash del simulador (simulator.SIMULATOR): no mueve el resultado de ningún backtest.
"""

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.compute as pc
import pyarrow.dataset as ds

from cayiforge.data import ledger, reconstruct
from cayiforge.data.bars import INTERVALS, bar_type

MINUTE_NS = 60_000_000_000
MS_NS = 1_000_000

# Cómo cuenta este módulo. Un bloque sellado que diga otra cosa pide otra cuenta: se niega.
COUNTS_AS = {
    "unit": "1m",
    "counted_over": "calendar",
    "minutes_opening_in": "[start, start + days)",
    "classified_by": "catalog_bar_source",
}
# Las clases que sabe reconocer por el origen de la vela del catálogo. Cuáles son hueco lo dice el
# bloque, no esto.
MISSING, RECONSTRUCTED, RECORDED, OFFICIAL = "missing", "reconstructed", "recorded", "official"
CLASSES = (MISSING, RECONSTRUCTED, RECORDED, OFFICIAL)
UNCLASSIFIED = "unclassified"  # con vela, y los registros no dejan saber de dónde salió
GAP, CLEAN = "gap", "clean"
# Los sucesos que escribe hoy cada registro (reconstruct.py y ledger.py). Uno que no esté aquí
# podría cambiar la clase de un minuto sin que esta cuenta lo supiera, y el minuto pasaría por
# oficial: se niega. De los pulls, `revoked` e `ignored` apartan un archivo; los demás no cambian
# ninguna clase, pero se conocen para notar uno nuevo.
EVENTS = {
    reconstruct.LOG: {"filled", "revoked"},
    ledger.FILLS_LOG: {"filled", "unfilled"},
    ledger.PULLS_LOG: {"accepted", "incomplete", "incident", "revoked", "ignored"},
}
# Los registros cuyos sucesos son de un tipo de barra: quien los lee salta los de otro, y también
# el que no lo dice (`reconstruct.reconstructed`), que dejaría sus minutos como oficiales.
BY_BAR_TYPE = {reconstruct.LOG, ledger.FILLS_LOG}
BARS = "bars"  # en `Count.read`, los cierres de las velas de 1m de la ventana


class CannotCount(ValueError):
    """La cuenta se niega: no entiende la regla sellada o no puede leer entero un registro."""


@dataclass(frozen=True)
class Count:
    """Los minutos de la ventana de una incubación, por clase (`count`)."""

    minutes: int  # los contados: los de la ventana o, con `until`, los que ya habían cerrado
    # Cuántos de cada clase: las cuatro del origen de la vela y `unclassified`. Suman `minutes`.
    classes: dict[str, int]
    gaps: int  # los de las clases que la regla llama hueco; los `unclassified`, por `otherwise`
    # El sha256 de lo leído para clasificar: cada registro, por su nombre, y `bars`.
    read: dict[str, str]


def count(
    catalog: Path, start: pd.Timestamp, days: int, rule: dict, until: pd.Timestamp | None = None
) -> Count:
    """Cuenta los minutos de 1m de la ventana de una incubación, cada uno en su clase.

    Los minutos que abren en `[start, start + days)`, sobre todo el calendario: haya o no vela,
    de 1m o de la estrategia. Cada uno, en una sola clase, por el origen de su vela en el
    catálogo (la que cierra un minuto después, por `ts_init`, como las lee el runner):

    - `missing`: no hay vela;
    - `reconstructed`: consta como reconstruida y no revocada (`reconstruct.reconstructed`),
      también si después cambió en el catálogo: no se comparan sus valores;
    - `recorded`: consta como rellenada con lo grabado por el servidor (`ledger.fills_from`), de
      un archivo que no se ha revocado ni ignorado después;
    - `official`: el resto, las que dio la API;
    - `unclassified`: hay vela y los registros se contradicen: consta en los dos, o como
      rellenada con un archivo revocado o ignorado (solo si se cortó al quitarla).

    Los registros están junto al catálogo, en `<catalog>/../raw/hyperliquid`, como los busca el
    panel (`chart.reconstructed_minutes`).

    :param start: el cierre de la primera barra de la incubación (`timestamp.first_bar`).
    :param rule: el bloque `incubation.gaps` de la congelada. De él salen el instrumento y qué
        clases son hueco; `unclassified` y una clase que `classes` no nombre, lo que diga
        `otherwise` (siempre `gap`).
    :param until: si se da, solo los minutos que ya habían cerrado en ese instante: la cuenta a
        medio camino. Sin él, la ventana entera, y lo que aún no ha llegado falta.
    :raises CannotCount: si el bloque pide una cuenta que este módulo no sabe hacer, o si un
        registro falta, no se lee entero o cambia mientras se cuenta. Dice cuál.
    """
    sealed = understood(rule)
    if days < 1 or start.value % MINUTE_NS:
        raise ValueError(f"start = {start}, days = {days}: a whole minute and at least one day")
    n = days * 1440
    if until is not None:
        n = min(n, max(0, (until.value - start.value) // MINUTE_NS))
    identifier = str(bar_type(rule["instrument"], INTERVALS[rule["unit"]]))
    archive = Path(catalog).parent / "raw" / "hyperliquid"
    logs = [archive / name for name in (reconstruct.LOG, ledger.PULLS_LOG, ledger.FILLS_LOG)]
    read = {path.name: checked_sha256(path) for path in logs}
    with reading(archive / reconstruct.LOG):
        opens = reconstruct.reconstructed(archive, identifier)
        rebuilt = [(m + reconstruct.MINUTE) * MS_NS for m in opens]
    with reading(archive / ledger.PULLS_LOG):
        disowned = {name for name, _ in ledger.ignored(archive)} | ledger.revoked(archive)
    with reading(archive / ledger.FILLS_LOG):
        names = {record["file"] for record in ledger.read(archive / ledger.FILLS_LOG)}
        filled: dict[bool, list[int]] = {True: [], False: []}
        for (kind, name), closes in ledger.fills_from(archive, names).items():
            if kind == identifier:
                filled[name in disowned].extend(c * MS_NS for c in closes)
    closes = bar_closes(Path(catalog), identifier, start.value, start.value + n * MINUTE_NS)
    # Quien rellena anota antes de escribir la vela (la ingesta y `reconstruct.apply`): si los
    # registros siguen igual tras leer las velas, ninguna reconstruida o grabada pasa por oficial.
    for path in logs:
        if checked_sha256(path) != read[path.name]:
            raise CannotCount(f"{path} changed while the gaps were being counted: count again")
    read[BARS] = hashlib.sha256(closes.astype("<i8").tobytes()).hexdigest()
    bar = closing(closes, start.value, n)
    rebuilt_bar = bar & closing(rebuilt, start.value, n)
    filled_bar = bar & closing(filled[False], start.value, n)
    disowned_bar = bar & closing(filled[True], start.value, n)
    unclassified = (rebuilt_bar & filled_bar) | disowned_bar
    classes = {
        MISSING: ~bar,
        RECONSTRUCTED: rebuilt_bar & ~unclassified,
        RECORDED: filled_bar & ~unclassified,
        OFFICIAL: bar & ~rebuilt_bar & ~filled_bar & ~unclassified,
        UNCLASSIFIED: unclassified,
    }
    counted = {name: int(marked.sum()) for name, marked in classes.items()}
    gaps = sum(c for name, c in counted.items() if sealed[name] == GAP)
    return Count(minutes=n, classes=counted, gaps=gaps, read=read)


def understood(rule: dict) -> dict[str, str]:
    """Comprueba que el bloque sellado pide la cuenta que este módulo sabe hacer.

    :returns: cada clase que cuenta, también `unclassified`, con lo que el bloque dice de ella
        (`gap` o `clean`): la que `classes` no nombre, lo de `otherwise`.
    :raises CannotCount: si no, o si el bloque no dice que lo que no se sabe clasificar es hueco
        (`otherwise = "gap"`).
    """
    for key, value in COUNTS_AS.items():
        if rule.get(key) != value:
            raise CannotCount(
                f"the sealed gap rule says {key} = {rule.get(key)!r}, and this only knows how to "
                f"count with {value!r}"
            )
    classes = rule.get("classes")
    if not isinstance(classes, dict) or not isinstance(rule.get("instrument"), str):
        raise CannotCount("the sealed gap rule has no instrument or no classes")
    for name, value in classes.items():
        if name not in CLASSES:
            raise CannotCount(
                f"the sealed gap rule has the class {name!r}, and this only knows how to tell "
                f"{', '.join(CLASSES)}"
            )
        if value not in (GAP, CLEAN):
            raise CannotCount(f"the sealed gap rule says {name} = {value!r}, not {GAP} or {CLEAN}")
    if rule.get("otherwise") != GAP:
        raise CannotCount(
            f"the sealed gap rule says otherwise = {rule.get('otherwise')!r}, and this only knows "
            f"how to count a minute it cannot classify as a {GAP}"
        )
    return {name: classes.get(name, rule["otherwise"]) for name in (*CLASSES, UNCLASSIFIED)}


def checked_sha256(path: Path) -> str:
    """Devuelve el sha256 del registro `path`, tras comprobar que se lee entero.

    `ledger.read` salta las líneas que no entiende, y lo que dijera una perdida así dejaría sus
    minutos como limpios: los de un relleno reconstruido pasarían por oficiales. Aquí cada línea
    tiene que ser un suceso, y de los que este módulo conoce, con su `bar_type` si el registro
    es de tipos de barra (`BY_BAR_TYPE`).

    :raises CannotCount: si falta, no se puede leer, o alguna línea no es un suceso conocido o no
        dice su tipo de barra. Dice cuál.
    """
    try:
        data = path.read_bytes()
        lines = data.decode().splitlines()  # como las parte `ledger.read`
    except (OSError, UnicodeDecodeError) as exc:
        raise CannotCount(
            f"cannot read {path}, and the gaps are classified with it: {exc}"
        ) from exc
    known = EVENTS[path.name]
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        event = record.get("event") if isinstance(record, dict) else None
        if not isinstance(event, str) or event not in known:
            raise CannotCount(
                f"{path}, line {number}: not a record this knows how to read, and the gaps are "
                "classified with it"
            )
        assert isinstance(record, dict)  # lo dice `event`
        if path.name in BY_BAR_TYPE and not isinstance(record.get("bar_type"), str):
            raise CannotCount(
                f"{path}, line {number}: a {event!r} record without its bar_type, and the gaps "
                "are classified with it"
            )
    return hashlib.sha256(data).hexdigest()


@contextmanager
def reading(path: Path) -> Iterator[None]:
    """Convierte en `CannotCount` el fallo al leer un suceso de `path` sin la forma debida."""
    try:
        yield
    except (KeyError, TypeError, ValueError, AttributeError, IndexError) as exc:
        raise CannotCount(
            f"{path}: a record is not shaped as expected ({type(exc).__name__}: {exc}), and the "
            "gaps are classified with it"
        ) from exc


def bar_closes(catalog: Path, identifier: str, after: int, upto: int) -> np.ndarray:
    """Lee del catálogo los cierres (`ts_init`, ns) de las barras `identifier` en (after, upto].

    Con pyarrow, solo esa columna, como `hold_ref.closes`: son cientos de miles.

    :returns: en orden y sin repetidos.
    """
    files = sorted((catalog / "data" / "bar" / identifier).glob("*.parquet"))
    if not files:
        return np.array([], dtype=np.int64)
    where = (pc.field("ts_init") > after) & (pc.field("ts_init") <= upto)
    table = ds.dataset(files, format="parquet").to_table(columns=["ts_init"], filter=where)
    return np.unique(table["ts_init"].to_numpy().astype(np.int64))


def closing(closes: np.ndarray | list[int], start: int, n: int) -> np.ndarray:
    """Marca, de los `n` minutos que abren desde `start`, los que cierran en alguno de `closes`.

    Todo en ns. Lo que cae fuera de la ventana o no está en un minuto en punto no marca nada.
    """
    offset = np.asarray(closes, dtype=np.int64) - start
    k = offset // MINUTE_NS
    inside = (offset % MINUTE_NS == 0) & (k >= 1) & (k <= n)
    marked = np.zeros(n, dtype=bool)
    marked[k[inside] - 1] = True
    return marked
