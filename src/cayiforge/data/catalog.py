"""Escrituras idempotentes y a prueba de cortes en el catálogo Parquet de Nautilus.

Una serie se reescribe sin que el catálogo se quede nunca sin ella: la serie completa se escribe
antes en un catálogo de preparación (staging) con fsync, y luego se mueve junto a los archivos
viejos como `<nombre>.parquet.new` (un rename atómico en el mismo sistema de archivos, también con
fsync). Ese archivo es el punto de confirmación. Terminar consiste en borrar los .parquet viejos y
renombrar el .new a su sitio; si el proceso muere a mitad, el siguiente que reserva el catálogo
(`locked`) termina el trabajo a partir del .new, antes de leer nada. Mientras no existe el .new,
los archivos viejos no se tocan.
"""

import fcntl
import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from nautilus_trader.core.data import Data
from nautilus_trader.model.data import Bar
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.persistence.catalog import ParquetDataCatalog

PENDING = ".new"


@contextmanager
def locked(catalog: ParquetDataCatalog) -> Iterator[None]:
    """Reserva el catálogo para un solo proceso a la vez; un segundo falla en vez de esperar.

    También falla mientras lo lee `incubate`, una banda o una pasada de un papel (`band.reading`,
    el mismo candado en modo compartido): el mensaje los nombra (revisor del corrector del paso 4,
    m-8; revisor del papel, m-1).

    Al reservarlo, termina lo que una ejecución anterior confirmó y no terminó (`finish_pending`):
    Nautilus no lee los .new, y quien decidiera con la versión vieja borraría lo confirmado.
    """
    root = Path(catalog.path)
    root.mkdir(parents=True, exist_ok=True)
    with open(root / ".lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(
                f"Another ingest or reconstruct is writing to {root}, or an incubate, a band or a "
                f"paper pass is reading it (lock: {f.name}): run it again when it ends"
            ) from None
        finish_pending(catalog)
        yield


def upsert(catalog: ParquetDataCatalog, data_cls: type, identifier: str, new: list) -> list:
    """Fusiona `new` con lo que el catálogo guarda para (data_cls, identifier), por ts_event.

    Con la misma hora gana el registro nuevo, así que repetir una ingesta deja el catálogo igual,
    y las velas de Hyperliquid que ya han salido de la ventana de la API se conservan.

    :returns: la serie fusionada.
    :raises ValueError: si la precisión guardada y la nueva difieren.
    """
    finish_pending(catalog)
    if data_cls is Bar:
        existing = catalog.bars(bar_types=[identifier])
    else:
        existing = catalog.query(data_cls, identifiers=[identifier])
    check_precisions(identifier, existing, new)
    merged = {x.ts_event: x for x in existing}
    merged.update((x.ts_event, x) for x in new)
    series = [merged[ts] for ts in sorted(merged)]
    replace_series(catalog, series)
    return series


def remove_bars(catalog: ParquetDataCatalog, identifier: str, ts_events: set[int]) -> int:
    """Quita de la serie de barras `identifier` las de `ts_events` (ns); devuelve cuántas quitó.

    :raises ValueError: si la dejaría vacía (una serie de Hyperliquid siempre tiene las de la API).
    """
    finish_pending(catalog)
    bars = catalog.bars(bar_types=[identifier])
    kept = [b for b in bars if b.ts_event not in ts_events]
    if len(kept) < len(bars):
        if not kept:
            raise ValueError(f"{identifier}: removing {len(bars)} bars would leave it empty")
        replace_series(catalog, kept)
    return len(bars) - len(kept)


def check_precisions(identifier: str, stored: list, new: list) -> None:
    """Comprueba que lo nuevo de la serie `identifier` tiene la precisión de lo guardado.

    :raises ValueError: si difieren: no se mezclan.
    """
    if stored and new and precisions(stored[0]) != precisions(new[0]):
        raise ValueError(
            f"{identifier}: stored precision {precisions(stored[0])} differs from the new "
            f"{precisions(new[0])}; they are not mixed"
        )


def precisions(record: Data) -> tuple[int, int] | None:
    """Devuelve los decimales (precio, tamaño) de una barra; None en datos que no los tienen."""
    if isinstance(record, Bar):
        return record.open.precision, record.volume.precision
    return None


def replace_instrument(catalog: ParquetDataCatalog, instrument: Instrument) -> None:
    """Guarda la definición del instrumento: siempre una sola, aunque la ingesta se repita."""
    replace_series(catalog, [instrument])


def replace_series(catalog: ParquetDataCatalog, series: list) -> None:
    """Hace de `series` (un tipo de dato y un identificador) su único archivo, de forma atómica."""
    finish_pending(catalog)
    root = Path(catalog.path)
    staging = root / ".staging"
    shutil.rmtree(staging, ignore_errors=True)
    ParquetDataCatalog(str(staging)).write_data(series)
    (written,) = staging.rglob("*.parquet")
    fsync(written)
    target = root / written.relative_to(staging)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(written, target.with_name(target.name + PENDING))  # punto de confirmación
    fsync(target.parent)
    shutil.rmtree(staging)
    finish(target.parent)


def finish_pending(catalog: ParquetDataCatalog) -> None:
    """Completa cualquier reescritura que una ejecución anterior confirmó pero no terminó."""
    for pending in Path(catalog.path).glob(f"data/*/*/*.parquet{PENDING}"):
        finish(pending.parent)


def finish(series_dir: Path) -> None:
    """Sustituye los .parquet de `series_dir` por su .new pendiente."""
    (pending,) = series_dir.glob(f"*.parquet{PENDING}")
    for old in series_dir.glob("*.parquet"):
        old.unlink()
    pending.rename(pending.with_suffix(""))
    fsync(series_dir)


def fsync(path: Path) -> None:
    """Fuerza a disco los datos de un archivo, o las entradas de un directorio.

    Un rename por sí solo sobrevive a que el proceso muera, pero no a un apagón.
    """
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
