"""Los trades de BTC de Hyperliquid de CryptoHFTData (CHD): leerlos como dato no fiable.

CHD da gratis un parquet por hora (docs/datos.md, "Hueco del 1m de Hyperliquid"), pero es una
sola persona y sin garantías. Cada archivo se comprueba entero antes de usarlo (como `recorded`
con el tar del servidor), y uno que no pasa no se usa ni se intenta arreglar. Con sus trades se
construyen velas de 1m (`build_minutes`); qué se hace con ellas, en `reconstruct`.
"""

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from cayiforge.data.recorded import MAX_NUMBER_CHARS, NUMBER, Candle, sha256

MINUTE = 60_000
HOUR = 3_600_000
# Las columnas de los parquets de CHD (hyperliquid_futures/<día>/<hora>/BTC_trades.parquet), tal
# como llegaron el 2026-11-11. Otro esquema no se lee: no se sabría qué significa.
SCHEMA = pa.schema(
    [
        pa.field("received_time", pa.int64(), nullable=False),  # ns, el reloj de CHD
        pa.field("event_time", pa.int64(), nullable=False),  # ms; siempre igual a trade_time
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("trade_id", pa.int64(), nullable=False),
        pa.field("price", pa.string(), nullable=False),
        pa.field("quantity", pa.string(), nullable=False),
        pa.field("trade_time", pa.int64(), nullable=False),  # ms, el de Hyperliquid
        pa.field("is_buyer_maker", pa.bool_(), nullable=False),
        pa.field("order_type", pa.string(), nullable=False),
    ]
)
# La hora de un archivo sale de su nombre: el que tiene en CHD (<día>/<hora>/BTC_trades.parquet)
# o el de lo bajado a mano (<día>_<hora>.parquet o .bin).
FILE_NAMES = (
    re.compile(
        r"(?:.*/)?(?P<day>[0-9]{4}-[0-9]{2}-[0-9]{2})/(?P<hour>[0-9]{2})/BTC_trades\.parquet"
    ),
    re.compile(r"(?:.*/)?(?P<day>[0-9]{4}-[0-9]{2}-[0-9]{2})_(?P<hour>[0-9]{2})\.(parquet|bin)"),
)
# Una hora de BTC ocupó de 65 a 170 kB, de 2 800 a 8 700 trades y de 100 a 260 kB sin comprimir
# (26 horas del 2026-11-07 y 08). Los topes, unas 12-20 veces eso, dejan pasar una hora agitada
# pero no un archivo hecho a mala fe para agotar la memoria: uno de 100 000 filas válidas retiene
# unos 75 MB (picos de 105), y uno de 2 millones costaba 2,8 GB (medido el 2026-11-13). Con
# `MAX_FILES` por ejecución, lo peor que se puede pedir son unos 2 GB.
MAX_FILE_BYTES = 3_000_000
MAX_ROWS = 100_000
MAX_UNCOMPRESSED_BYTES = 5_000_000
MAX_FILES = 24  # un día; un hueco más largo se rellena en varias ejecuciones
# CHD guarda cada trade en el archivo de la hora en que lo recibió (received_time), no en la de
# trade_time: un trade del último segundo de una hora puede estar en el de la siguiente. Medido
# en la muestra: de 0,27 a 36 s de retraso. Un trade fuera de estos márgenes no es posible, y
# con ellos se sabe qué archivos hacen falta para tener entero un minuto (`Trades.covered`).
MAX_LAG_MS = 120_000
CLOCK_SKEW_MS = 2_000


class Unusable(Exception):
    """Un archivo de CHD que no se usa: no tiene la forma esperada, o choca con otro."""


class Trade(NamedTuple):
    """Lo que mira una vela de un trade: su hora (trade_time, en ms), su precio y su tamaño."""

    time: int
    price: Decimal
    size: Decimal


@dataclass
class HourFile:
    """Un archivo de CHD ya comprobado: su hora (apertura, en ms) y sus trades, en su orden."""

    path: Path
    hour: int
    trades: list[Trade]
    # Por trade_id, todo lo del trade menos received_time: para ver si se repite igual en otro.
    ids: dict[int, tuple]
    data: bytes  # el archivo tal como se comprobó: lo que se guarda como evidencia

    @property
    def sha256(self) -> str:
        """El sha256 del archivo, en hexadecimal."""
        return sha256(self.data)


@dataclass
class Trades:
    """Los trades de los archivos de CHD que se pueden usar, sin repetir y en orden.

    El orden es (trade_time, hora del archivo, orden dentro del archivo): el que da la apertura
    y el cierre de cada minuto cuando varios trades caen en el mismo milisegundo.
    """

    trades: list[Trade]
    hours: set[int]  # las horas (en ms) de los archivos usados
    used: list[HourFile] = field(default_factory=list)
    rejected: dict[Path, str] = field(default_factory=dict)  # por archivo, por qué no se usa
    repeated: int = 0  # trades repetidos idénticos en dos archivos, contados una vez

    def covered(self, minute: int) -> bool:
        """Dice si están todos los archivos donde pueden estar los trades del minuto `minute`.

        Un trade se recibe de `CLOCK_SKEW_MS` antes a `MAX_LAG_MS` después de su trade_time, así
        que puede estar en el archivo de cualquier hora de ese rango.
        """
        first = (minute - CLOCK_SKEW_MS) // HOUR * HOUR
        last = (minute + MINUTE - 1 + MAX_LAG_MS) // HOUR * HOUR
        return all(h in self.hours for h in range(first, last + 1, HOUR))


def file_hour(path: Path) -> int:
    """Devuelve la hora (apertura, en ms) de un archivo de CHD, sacada de su nombre.

    :raises Unusable: si el nombre no es de un archivo de CHD.
    """
    for pattern in FILE_NAMES:
        if match := pattern.fullmatch(path.as_posix()):
            try:
                day = pd.Timestamp(match["day"], tz="UTC")
            except ValueError as e:
                raise Unusable(f"{match['day']} is not a date") from e
            if int(match["hour"]) > 23:
                raise Unusable(f"{match['hour']} is not an hour")
            return int(day.timestamp() * 1000) + int(match["hour"]) * HOUR
    raise Unusable("not named like a CryptoHFTData file (<day>/<hour>/BTC_trades.parquet)")


def day_hour(hour: int) -> str:
    """Escribe la hora de un archivo (en ms) como en su nombre: <AAAA-MM-DD>_<HH>."""
    return f"{pd.Timestamp(hour, unit='ms', tz='UTC'):%Y-%m-%d_%H}"


def read_file(path: Path) -> HourFile:
    """Lee y comprueba un archivo de CHD entero; no se usa nada de él si algo no cuadra.

    Comprueba su tamaño, su esquema y sus filas antes de leerlo (`MAX_*`), y luego cada trade:
    de BTC, con precio y cantidad como texto decimal positivo de hasta `MAX_NUMBER_CHARS`
    caracteres, event_time igual a trade_time, recibido dentro de la hora del archivo y con su
    trade_time entre `MAX_LAG_MS` antes y `CLOCK_SKEW_MS` después de recibirlo. Un trade_id
    repetido tiene que serlo con todo igual (salvo received_time), y entonces cuenta una vez.

    :raises Unusable: si algo no cuadra.
    """
    hour = file_hour(path)
    try:
        # Se lee una vez, en memoria: lo comprobado es justo lo que se guarda como evidencia.
        with open(path, "rb") as f:
            data = f.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise Unusable(f"more than {MAX_FILE_BYTES} bytes")
        parquet = pq.ParquetFile(pa.BufferReader(data))
        if not parquet.schema_arrow.equals(SCHEMA):
            raise Unusable(f"unexpected schema: {parquet.schema_arrow!s:.300}")
        meta = parquet.metadata
        unpacked = sum(
            meta.row_group(g).column(c).total_uncompressed_size
            for g in range(meta.num_row_groups)
            for c in range(meta.num_columns)
        )
        if meta.num_rows > MAX_ROWS or unpacked > MAX_UNCOMPRESSED_BYTES:
            raise Unusable(f"{meta.num_rows} rows and {unpacked} bytes uncompressed: too big")
        rows = parquet.read().to_pylist()
    except (OSError, pa.ArrowException, ValueError) as e:
        raise Unusable(f"not a readable parquet ({e!r:.200})") from e
    trades: list[Trade] = []
    ids: dict[int, tuple] = {}
    for row in rows:
        problem = impossible(row, hour)
        if problem:
            raise Unusable(f"{problem}: {row!r:.300}")
        content = tuple(v for k, v in row.items() if k != "received_time")
        if row["trade_id"] in ids:
            if ids[row["trade_id"]] != content:
                raise Unusable(f"trade_id {row['trade_id']} is twice, with different data")
            continue
        ids[row["trade_id"]] = content
        trades.append(Trade(row["trade_time"], Decimal(row["price"]), Decimal(row["quantity"])))
    return HourFile(path, hour, trades, ids, data)


def impossible(row: dict, hour: int) -> str | None:
    """Dice qué tiene de imposible un trade del archivo de la hora `hour`, o None si nada."""
    if row["symbol"] != "BTC":
        return "not a BTC trade"
    for name in ("price", "quantity"):
        text = row[name]
        if not (len(text) <= MAX_NUMBER_CHARS and NUMBER.fullmatch(text) and Decimal(text) > 0):
            return f"{name} is not a positive decimal number"
    if row["event_time"] != row["trade_time"]:
        return "event_time differs from trade_time"
    received = row["received_time"] // 1_000_000
    if not hour <= received < hour + HOUR:
        return "received outside the file's hour"
    if not received - MAX_LAG_MS <= row["trade_time"] <= received + CLOCK_SKEW_MS:
        return "trade_time too far from when it was received"
    return None


def load(paths: Iterable[Path]) -> Trades:
    """Lee los archivos de CHD y junta los trades de los que se pueden usar.

    No se usan los que no pasan `read_file` ni los que chocan con otro (`drop_clashes`). Un
    trade repetido idéntico en dos archivos cuenta una vez, en el de la hora anterior, y un
    archivo pasado dos veces, también.
    """
    files: list[HourFile] = []
    rejected: dict[Path, str] = {}
    for path in dict.fromkeys(paths):
        try:
            files.append(read_file(path))
        except Unusable as e:
            rejected[path] = str(e)
    files = drop_clashes(files, rejected)
    trades, repeated = merge(files)
    return Trades(trades, {f.hour for f in files}, files, rejected, repeated)


def drop_clashes(files: list[HourFile], rejected: dict[Path, str]) -> list[HourFile]:
    """Quita los archivos que chocan con otro y apunta en `rejected` por qué.

    Chocan los que dan la misma hora que otro y los que tienen un trade_id que en otro archivo
    trae otros datos (no se sabe cuál miente, así que salen todos).

    :returns: los que quedan, por hora.
    """
    hours = Counter(f.hour for f in files)
    for f in files:
        if hours[f.hour] > 1:
            rejected[f.path] = "another file is for the same hour"
    files = [f for f in files if f.path not in rejected]
    versions: dict[int, set[tuple]] = {}
    for f in files:
        for trade_id, content in f.ids.items():
            versions.setdefault(trade_id, set()).add(content)
    clashing = {trade_id for trade_id, found in versions.items() if len(found) > 1}
    for f in files:
        clash = next((trade_id for trade_id in f.ids if trade_id in clashing), None)
        if clash is not None:
            rejected[f.path] = f"trade_id {clash} is in another file with different data"
    return sorted((f for f in files if f.path not in rejected), key=lambda f: f.hour)


def merge(files: list[HourFile]) -> tuple[list[Trade], int]:
    """Junta los trades de archivos ordenados por hora, cada trade_id una vez.

    :returns: los trades en orden (`Trades`) y cuántos repetidos se han saltado.
    """
    seen: set[int] = set()
    trades: list[Trade] = []
    repeated = 0
    for f in files:
        for trade_id, trade in zip(f.ids, f.trades, strict=True):
            if trade_id in seen:
                repeated += 1
                continue
            seen.add(trade_id)
            trades.append(trade)
    trades.sort(key=lambda t: t.time)  # estable: con el mismo ms, el orden de los archivos
    return trades, repeated


def build_minutes(trades: list[Trade]) -> dict[int, Candle]:
    """Construye las velas de 1m (por apertura, en ms) de trades en orden.

    Apertura, el primer trade; cierre, el último; volumen, la suma exacta; operaciones, cuántos.
    """
    groups: dict[int, list[Trade]] = {}
    for t in trades:
        groups.setdefault(t.time // MINUTE * MINUTE, []).append(t)
    return {
        start: Candle(
            str(ts[0].price),
            str(max(t.price for t in ts)),
            str(min(t.price for t in ts)),
            str(ts[-1].price),
            str(sum((t.size for t in ts), Decimal(0))),
            len(ts),
        )
        for start, ts in groups.items()
    }


def ambiguous_minutes(trades: list[Trade]) -> set[int]:
    """Los minutos que abren o cierran en un milisegundo con trades a varios precios.

    En ellos la apertura o el cierre dependen del orden de los trades dentro del milisegundo,
    que solo da el archivo.
    """
    by_ms: dict[int, set[Decimal]] = {}
    for t in trades:
        by_ms.setdefault(t.time, set()).add(t.price)
    edges: dict[int, list[int]] = {}
    for ms in by_ms:  # en orden: los trades lo están
        edges.setdefault(ms // MINUTE * MINUTE, []).append(ms)
    return {m for m, ms in edges.items() if len(by_ms[ms[0]]) > 1 or len(by_ms[ms[-1]]) > 1}
