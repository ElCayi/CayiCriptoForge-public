"""Lo que hay en el catálogo, para la página Data del panel: solo lee.

Cada instrumento con sus marcos (el rango de cada uno, de la apertura de su primera vela al cierre
de la última, en UTC) y el rango de su funding, y cuánto hace de la última vela de 1m de
Hyperliquid (freshness.last_close), sin umbral ni aviso: juzgar si es vieja es de `incubate`.

Solo lee los nombres de los archivos (`get_intervals`: cada uno dice qué tramo cubre), nunca las
velas, así que tarda unos milisegundos. **No coge el lock del catálogo** (`data/catalog.py`,
`locked`): una ingesta que llegara a la vez fallaría de inmediato. Si se pide en medio de una
escritura (una ventana del catálogo, docs/equipo.md), una serie puede fallar o estar a medias:
cada una se lee aparte, y la que falla o tiene su `.parquet.new` pendiente lo dice junto a su
instrumento (`problems`), con el resto a la vista; la página deja volver a pedirlo (↻). Nada se
guarda entre peticiones.
"""

from pathlib import Path
from typing import Any

import pandas as pd
from nautilus_trader.model.data import Bar, FundingRateUpdate
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.data.bars import INTERVALS, bar_type
from cayiforge.data.catalog import PENDING
from cayiforge.panel import freshness

PENDING_TEXT = "A write is pending: read it again with ↻"


def utc(ns: int) -> str:
    """Escribe un instante en nanosegundos como ISO UTC a segundos: '2026-11-30T12:00:00Z'."""
    return pd.Timestamp(ns, unit="ns", tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ")


def instruments(catalog: Path) -> list[str]:
    """Los instrumentos del catálogo: las carpetas de `data/crypto_perpetual`, en orden."""
    folder = catalog / "data" / "crypto_perpetual"
    return sorted(p.name for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []


def cannot(error: Exception) -> str:
    """Dice por qué no se pudo leer algo ahora: 'Could not read it now: ValueError: …'."""
    return f"Could not read it now: {type(error).__name__}: {error}"


def pending(folder: Path) -> bool:
    """Dice si la serie de `folder` está a medias de una reescritura (data/catalog.py).

    Desde que su `.parquet.new` existe hasta que se renombra, lo que dicen sus `.parquet` puede ser
    lo de antes o faltar del todo (Nautilus no lee los `.new`).
    """
    return any(folder.glob(f"*.parquet{PENDING}"))


def instrument_view(reader: ParquetDataCatalog, catalog: Path, instrument: str) -> dict[str, Any]:
    """Construye lo de un instrumento: sus marcos, su funding y lo que no se pudo leer bien.

    Cada serie (un marco o el funding) se lee aparte: una que falla, o que está a medias de una
    escritura, va en `problems` (`series`, su marco o 'funding', y `text`), y el resto se ve.
    """
    timeframes: list[dict[str, str]] = []
    problems: list[dict[str, str]] = []

    def spans_of(
        data_cls: type, identifier: str, folder: Path, series: str
    ) -> list[tuple[int, int]]:
        try:
            spans = reader.get_intervals(data_cls, identifier)
        except Exception as error:
            problems.append({"series": series, "text": cannot(error)})
            return []
        if pending(folder):
            problems.append({"series": series, "text": PENDING_TEXT})
        return spans

    for name, interval in INTERVALS.items():
        series = str(bar_type(instrument, interval))
        spans = spans_of(Bar, series, catalog / "data" / "bar" / series, name)
        if not spans:
            continue
        # Las barras van marcadas con su cierre (data/bars.py): la primera abre un marco antes.
        first = min(start for start, _ in spans) - interval.delta.value
        timeframes.append({"tf": name, "first": utc(first), "last": utc(max(e for _, e in spans))})
    folder = catalog / "data" / "funding_rate_update" / instrument
    paid = spans_of(FundingRateUpdate, instrument, folder, "funding")
    funding = (
        {"first": utc(min(s for s, _ in paid)), "last": utc(max(e for _, e in paid))}
        if paid
        else None
    )
    return {"id": instrument, "timeframes": timeframes, "funding": funding, "problems": problems}


def view(catalog: Path, now: pd.Timestamp) -> dict[str, Any]:
    """Construye lo que enseña la página Data sobre `catalog`, leído a la hora `now`.

    `instruments`, cada uno con `timeframes` (los marcos que tiene, de menor a mayor, con `first`,
    la apertura de su primera vela, y `last`, el cierre de la última), `funding` (`first` y `last`
    de sus pagos, o null) y `problems` (instrument_view); `hyperliquid_1m_last`, el cierre de la
    última vela de 1m de Hyperliquid (o null); `read_at`, `now`; y `error`, null o lo que impidió
    leerlo entero, sin un 500.
    """
    out: dict[str, Any] = {
        "read_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "instruments": [],
        "hyperliquid_1m_last": None,
        "error": None,
    }
    if not catalog.is_dir():
        out["error"] = "There is no catalog at data/catalog"
        return out
    # Lo que falle fuera de una serie (abrir el catálogo, la última vela de Hyperliquid): dicho,
    # nunca un 500, y con lo de cada instrumento si ya se leyó.
    try:
        reader = ParquetDataCatalog(str(catalog))
        out["instruments"] = [instrument_view(reader, catalog, i) for i in instruments(catalog)]
        last = freshness.last_close(catalog)
        out["hyperliquid_1m_last"] = None if last is None else last.strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception as error:
        out["error"] = f"Could not read the catalog now: {type(error).__name__}: {error}"
    return out
