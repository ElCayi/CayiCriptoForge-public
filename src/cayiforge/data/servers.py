"""Los servidores que graban Hyperliquid para el PC, y en qué se diferencian.

Cada uno tiene su archivo entero en `data/raw/hyperliquid` (sus grabaciones, su registro, su
evidencia y su bloqueo): un incidente en uno no bloquea al otro, y lo que mandan no se mezcla. El
de SOUTH es la propia carpeta, como cuando era el único; el de north, `north/`. Todo lo de
`ledger` y `quarantine` recibe ese archivo, así que vale para los dos.

El alias de ssh y la carpeta del servidor están en la tabla de `scripts/record-hyperliquid.sh`; un
test comprueba que las dos nombran los mismos servidores. Al jubilar SOUTH se borra su fila.
"""

from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from cayiforge.data import recorded
from cayiforge.data.bars import INTERVALS


@dataclass(frozen=True)
class Server:
    """Un servidor que graba, visto desde el PC."""

    name: str
    folder: str  # su archivo, dentro de data/raw/hyperliquid
    intervals: tuple[str, ...]  # los de velas que graba; otro es un incidente
    since: pd.Timestamp  # el día en que se instaló su grabador, en UTC: nada honrado es anterior
    stale_after: pd.Timedelta  # sin grabar un intervalo más de esto, el pull avisa
    # Si lo grabado rellena huecos del catálogo. La cuenta de huecos de la incubación
    # (backtest/gaps.py, y lo que incubate.py apunta en la cadena) solo lee los registros de SOUTH:
    # lo rellenado desde otro contaría como oficial, y lo revocado de otro, como limpio. No se
    # enciende antes de que lean también los de ese servidor (lo ata un test de test_gaps.py).
    fills_catalog: bool

    def archive(self, root: Path) -> Path:
        """Su archivo en el PC, dentro de `root` (`data/raw/hyperliquid`)."""
        return root / self.folder


# Graba cada 4 h, y manda en cada pull todas sus velas.
SOUTH = Server(
    name="south",
    folder="",
    intervals=recorded.RECORDED_INTERVALS,
    since=recorded.RECORDING_SINCE,
    stale_after=recorded.STALE_AFTER,
    fills_catalog=True,
)
# Graba cada 15 min, y manda solo lo que le falta al PC. Aún sin instalar: el día que se instale,
# `since` pasa a ese día (docs/servidor.md, "Chuleta", como `RECORDING_SINCE`).
NORTH = Server(
    name="north",
    folder="north",
    intervals=tuple(INTERVALS),
    since=pd.Timestamp("2026-12-26", tz="UTC"),
    stale_after=pd.Timedelta("1h"),
    fills_catalog=False,
)
SERVERS = {server.name: server for server in (SOUTH, NORTH)}  # en el orden en que rellenan
