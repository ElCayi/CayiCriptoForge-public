"""La ingesta que lanza el `uv` falso de `pull_fakes.Pc`: la de verdad, con la API simulada.

    python -P tests/pull_child.py API.json [argumentos de cayiforge.data.ingest]

`API.json` da, por intervalo, las velas oficiales de `candleSnapshot`. Lo demás que la ingesta pide
a Hyperliquid (la hora, el instrumento y el funding) también es local: nada sale a la red.
"""

import json
import sys
from pathlib import Path

import pandas as pd
from nautilus_trader.model.instruments import CryptoPerpetual

from cayiforge.data import binance, hyperliquid, ingest, servers
from cayiforge.data.bars import Interval

official: dict[str, list[dict]] = json.loads(Path(sys.argv[1]).read_text())


def raw_candles(interval: Interval, now: pd.Timestamp) -> list[dict]:
    """Las velas oficiales de `interval`, de la API simulada."""
    return official[interval.name]


async def instrument() -> CryptoPerpetual:
    """Un perpetuo cualquiera: aquí solo importa qué barras se escriben."""
    return binance.instrument("BTCUSDC")


hyperliquid.raw_candles = raw_candles
hyperliquid.api_time = lambda: pd.Timestamp.now(tz="UTC")
hyperliquid.instrument = instrument
ingest.ingest_hyperliquid_funding = lambda catalog, inst: []
ingest.report_funding = lambda series: None
# Lo que graban los tests es de hace unas horas; el grabador de north puede ser de hoy mismo.
now = pd.Timestamp.now(tz="UTC")
object.__setattr__(servers.NORTH, "since", now - pd.Timedelta("3D"))

sys.argv = ["ingest", *sys.argv[2:]]
ingest.main()
