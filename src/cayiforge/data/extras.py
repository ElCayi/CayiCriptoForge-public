"""Lo que north graba además de velas y mark: el funding, las reglas y las comisiones.

Un archivo por petición, la respuesta de la API comprimida, `<carpeta>/<fin>.json.gz`, con `<fin>`
la hora de la petición, como las velas (docs/datos.md, "Lo de north"):

- `funding/`: una página de `fundingHistory` de BTC;
- `meta/`: la respuesta de `meta` (apalancamiento, tramos de margen y decimales de cada mercado);
- `fees/`: de `userFees`, un objeto con su `feeSchedule`, la tabla de comisiones.

Se guardan crudos: aquí solo se comprueba que tienen la forma esperada. Uno que no la tiene no se
importa, y el pull lo dice y sigue: puede que Hyperliquid haya cambiado un campo, y las velas y el
mark no tienen que esperar a eso. Nada los lee aún, y al catálogo no van: su funding sale de la API.
"""

import gzip
import io
import json
import re
import zlib

import pandas as pd

from cayiforge.data.hyperliquid import COIN
from cayiforge.data.recorded import CLOCK_MARGIN, MAX_JSON_BYTES, MAX_NUMBER_CHARS, Suspicious

EXTRA_NAME = re.compile(r"(?P<kind>funding|meta|fees)/(?P<end>\d{8}T\d{6}Z)\.json\.gz", re.ASCII)
# El primer funding de Hyperliquid es del 2023-05-12 (docs/datos.md).
FUNDING_SINCE_MS = int(pd.Timestamp("2023-05-12", tz="UTC").timestamp() * 1000)
MAX_FUNDING_ROWS = 5_000  # diez páginas de las de hoy (500 filas)
RATE = re.compile(r"-?[0-9]+(\.[0-9]+)?")  # el funding y algunas comisiones pueden ser negativos


def check_extra(kind: str, data: bytes, name: str, end: pd.Timestamp) -> str | None:
    """Comprueba que `data` es lo que north graba en la carpeta `kind`, pedido en `end`.

    :returns: None si lo es; si no tiene la forma esperada, por qué.
    :raises Suspicious: si no es un gzip entero o pasa de `MAX_JSON_BYTES`: eso no lo hace un cambio
        de la API.
    """
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as f:
            text = f.read(MAX_JSON_BYTES + 1)
        if len(text) > MAX_JSON_BYTES:
            raise Suspicious(f"{name}: more than {MAX_JSON_BYTES} bytes uncompressed")
    except (OSError, EOFError, zlib.error) as e:
        raise Suspicious(f"{name}: not a whole gzip file ({e!r:.200})") from e
    problem = {"funding": funding_problem, "meta": meta_problem, "fees": fees_problem}[kind]
    try:
        return problem(json.loads(text), end)
    except (ValueError, RecursionError) as e:
        return f"not a JSON response ({e!r:.200})"


def funding_problem(rows: object, end: pd.Timestamp) -> str | None:
    """Dice por qué `rows` no es una página de `fundingHistory` de BTC pedida en `end`, o None."""
    if not isinstance(rows, list) or not 0 < len(rows) <= MAX_FUNDING_ROWS:
        return "not a list of funding payments, or empty, or too long"
    previous = FUNDING_SINCE_MS - 1
    last = int((end + CLOCK_MARGIN).timestamp() * 1000)
    for row in rows:
        if not (
            isinstance(row, dict)
            and row.get("coin") == COIN
            and type(row.get("time")) is int
            and previous < row["time"] <= last
            and is_rate(row.get("fundingRate"))
            and is_rate(row.get("premium"))
        ):
            return f"not a possible {COIN} funding payment, in order, up to {end}: {row!r:.200}"
        previous = row["time"]
    return None


def meta_problem(meta: object, end: pd.Timestamp) -> str | None:
    """Dice por qué `meta` no es la respuesta de `meta`, con BTC una sola vez, o None si lo es."""
    if not isinstance(meta, dict) or not isinstance(meta.get("marginTables"), list):
        return "not a meta response with its marginTables"
    universe = meta.get("universe")
    if not isinstance(universe, list) or not all(isinstance(market, dict) for market in universe):
        return "its universe is not a list of markets"
    markets = [market for market in universe if market.get("name") == COIN]
    if len(markets) != 1:
        return f"{len(markets)} markets called {COIN}"
    (btc,) = markets
    if not all(type(btc.get(key)) is int and btc[key] > 0 for key in ("szDecimals", "maxLeverage")):
        return f"not possible rules for {COIN}: {btc!r:.200}"
    return None


def fees_problem(fees: object, end: pd.Timestamp) -> str | None:
    """Dice por qué `fees` no es un objeto con la tabla de comisiones (`feeSchedule`), o None."""
    schedule = fees.get("feeSchedule") if isinstance(fees, dict) else None
    if not isinstance(schedule, dict) or not isinstance(schedule.get("tiers"), dict):
        return "no feeSchedule with its tiers"
    if not all(is_rate(schedule.get(key)) for key in ("cross", "add")):
        return "its feeSchedule has no taker (cross) or maker (add) rate"
    return None


def is_rate(text: object) -> bool:
    """Dice si `text` es una tasa como las da la API: un decimal, con signo si es negativo."""
    return (
        isinstance(text, str) and len(text) <= MAX_NUMBER_CHARS and RATE.fullmatch(text) is not None
    )
