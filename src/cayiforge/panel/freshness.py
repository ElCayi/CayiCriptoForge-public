"""Avisos del panel sobre el catálogo, no ligados a un run: hoy, si Hyperliquid se ha quedado viejo.

El servidor graba Hyperliquid cada 4 horas y lo guarda todo, pero el catálogo del PC solo lo
recibe con `scripts/record-hyperliquid.sh --pull`, que basta con lanzar cada semana. Si el servidor
deja de grabar, avisa Healthchecks.io por correo cada día, y hay que grabar desde el PC antes de
los ~3,5 días de velas de 1m que da la API (docs/datos.md, "Grabación de Hyperliquid").
"""

import math
from pathlib import Path

import pandas as pd
from nautilus_trader.model.data import Bar
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.data.bars import INTERVALS, bar_type

# Decisión de Cayi (nov-2026, Ban-1): el --pull es semanal (Ef-3c). Lo que vigila los ~3,5 días de
# 1m que da la API es el correo diario de Healthchecks.io si el servidor deja de grabar.
STALE_AFTER = pd.Timedelta(days=7)
HYPERLIQUID_1M = str(bar_type("BTC-USD-PERP.HYPERLIQUID", INTERVALS["1m"]))
PULL = "scripts/record-hyperliquid.sh --pull"
# La barra va corta para que quepa junto a un error de carga: "HL" y el script sin su carpeta. La
# ruta entera, en la ayuda.
PULL_BAR = PULL.removeprefix("scripts/")
# La ayuda viaja con cada aviso, escrita aquí para que el umbral salga de STALE_AFTER.
PULL_HELP = (
    "El servidor graba Hyperliquid cada 4 horas y lo guarda todo, pero el catálogo de este PC "
    f"solo lo recibe con `{PULL}` (en el principal): basta con lanzarlo cada semana. Si el "
    "servidor deja de grabar, Healthchecks.io avisa por correo cada día: entonces hay que grabar "
    "desde el PC, porque la API solo da unos 3,5 días de velas de 1m y lo que salga de ahí sin "
    "grabar se pierde."
)


def last_close(catalog: Path) -> pd.Timestamp | None:
    """Devuelve el cierre de la última vela de 1m de Hyperliquid del catálogo, o None si no hay.

    Solo lee los nombres de los archivos (cada uno dice qué tramo cubre), no las velas: unas
    décimas de milisegundo, así que se puede mirar en cada petición. Las barras van marcadas con
    su cierre (data/bars.py).
    """
    intervals = ParquetDataCatalog(str(catalog)).get_intervals(Bar, HYPERLIQUID_1M)
    if not intervals:
        return None
    return pd.Timestamp(max(end for _, end in intervals), tz="UTC")


def spoken(span: pd.Timedelta) -> str:
    """Escribe `span` para la ayuda en español: '7 días', '1 día' o, por debajo de un día, '1 h'."""
    days = span / pd.Timedelta(days=1)
    if days < 1:
        return f"{span / pd.Timedelta(hours=1):g} h".replace(".", ",")
    return f"{days:g} {'día' if days == 1 else 'días'}".replace(".", ",")


def warnings(catalog: Path, now: pd.Timestamp) -> list[dict[str, str]]:
    """Construye los avisos sobre `catalog` a la hora `now`, con su código, su texto y su ayuda.

    Sin velas de 1m de Hyperliquid también avisa, con otro código: puede ser un catálogo recién
    creado, o un `--root` que no lo tiene. Y si no puede leer el catálogo, lo dice en vez de fallar.
    """
    # Cualquier fallo: un 500 en /api/warnings deja la barra callada, como si estuviera al día.
    try:
        last = last_close(catalog)
    except Exception as error:
        folder = f"data/catalog/data/bar/{HYPERLIQUID_1M}"
        name = type(error).__name__
        text = f"Could not check HL data: {name}"
        about = (
            "No se pudo leer qué tramos tiene la carpeta de velas de 1m de Hyperliquid "
            f"(`{folder}`), así que no se sabe si están al día. Lo más probable es un `.parquet` "
            "con un nombre que no es el de Nautilus (inicio_fin, en UTC), como una copia hecha a "
            f"mano: sácalo de ahí. El error: `{name}: {error}`."
        )
        return [{"code": "catalog_unreadable", "text": text, "help": about}]
    if last is None:
        text = f"No HL 1m candles: run {PULL_BAR}"
        about = f"El catálogo (data/catalog) no tiene velas de 1m de Hyperliquid. {PULL_HELP}"
        return [{"code": "hyperliquid_missing", "text": text, "help": about}]
    age = now - last
    if age <= STALE_AFTER:
        return []
    # Hacia arriba, a la décima: nunca "7.0 days old" por encima de 7 días.
    days = math.ceil(age / pd.Timedelta(days=1) * 10) / 10
    text = f"HL data {days:.1f} days old: run {PULL_BAR}"
    about = (
        "La vela de 1m de Hyperliquid más reciente del catálogo cerró hace más de "
        f"{spoken(STALE_AFTER)}. {PULL_HELP}"
    )
    return [{"code": "hyperliquid_stale", "text": text, "help": about}]
