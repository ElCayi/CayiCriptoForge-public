"""Perpetuo de BTC en Hyperliquid: velas e historia de funding de la API pública `info`.

`candleSnapshot` solo sirve las 5000 últimas velas de cada intervalo, así que cada intervalo se
pide tal cual (4h llega mucho más atrás que 1h). `fundingHistory` cubre todo desde el 2023-05-12,
500 registros por petición.
"""

import json
import time
import urllib.error
import urllib.request
from decimal import Decimal
from email.utils import parsedate_to_datetime

import pandas as pd
from nautilus_trader.core import nautilus_pyo3
from nautilus_trader.model.data import FundingRateUpdate
from nautilus_trader.model.instruments import CryptoPerpetual, Instrument

from cayiforge.data.bars import Interval

COIN = "BTC"
INFO_URL = "https://api.hyperliquid.xyz/info"
PAGE_SIZE = 500
# Sin límite, una conexión colgada dejaría la ingesta esperando para siempre.
TIMEOUT_S = 30
# Las velas diarias anteriores a esta fecha tienen volumen cero: son precios rellenados de antes de
# que Hyperliquid negociara BTC, no su propio mercado.
SYNTHETIC_BEFORE = pd.Timestamp("2023-02-26", tz="UTC")
FUNDING_INTERVALS_H = (1, 8)  # cada 8h hasta junio de 2023, cada hora desde entonces


def info(payload: dict, attempts: int = 6) -> list:
    """Hace una petición POST a la API `info`, reintentando con espera creciente si da 429.

    :param attempts: con 0 o menos, se intenta una vez.
    """
    return json.loads(info_bytes(payload, attempts))


def info_bytes(payload: dict, attempts: int = 6) -> bytes:
    """Como `info`, pero devuelve la respuesta tal cual llega, sin interpretar."""
    req = urllib.request.Request(
        INFO_URL, json.dumps(payload).encode(), {"Content-Type": "application/json"}
    )
    for attempt in range(attempts - 1):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            # 429: el presupuesto de peso por IP de la API se recarga en un minuto.
            if e.code != 429:
                raise
            time.sleep(2**attempt * 2)
    # El último intento: su error, sea cual sea, sube.
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        return resp.read()


def api_time() -> pd.Timestamp | None:
    """Devuelve la hora de la API, la de la cabecera `Date` de una petición ligera (`allMids`).

    None si no la trae o no se entiende.
    """
    req = urllib.request.Request(
        INFO_URL, json.dumps({"type": "allMids"}).encode(), {"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        date = resp.headers.get("Date")
    try:
        return pd.Timestamp(parsedate_to_datetime(date)) if date else None
    except (TypeError, ValueError):
        return None


async def instrument() -> CryptoPerpetual:
    """Obtiene el instrumento tal como lo define el adaptador de Hyperliquid de Nautilus en live."""
    http = nautilus_pyo3.HyperliquidHttpClient()  # sin credenciales: solo endpoints públicos
    defs = await http.load_instrument_definitions(include_spot=False, include_perps=True)
    found = [i for i in defs if i.raw_symbol.value == COIN]
    if len(found) != 1:
        # Sin red, el cliente de Nautilus no falla: devuelve una lista vacía.
        raise RuntimeError(
            f"Hyperliquid returned {len(found)} {COIN} perps among {len(defs)} instruments "
            "(none at all usually means no network)"
        )
    return CryptoPerpetual.from_pyo3(found[0])


def candles(interval: Interval, now: pd.Timestamp | None = None) -> pd.DataFrame:
    """Descarga las velas cerradas de `interval`, indexadas por apertura y sin las sintéticas."""
    now = now or pd.Timestamp.now(tz="UTC")
    return clean_candles(raw_candles(interval, now), interval, now)


def raw_candles(interval: Interval, now: pd.Timestamp) -> list[dict]:
    """Descarga las 5000 últimas velas de `interval` hasta `now`, tal cual las da la API."""
    return json.loads(candle_snapshot(interval, now))


def candle_snapshot(interval: Interval, now: pd.Timestamp) -> bytes:
    """Como `raw_candles`, pero devuelve la respuesta sin interpretar (para guardarla)."""
    return info_bytes(
        {
            "type": "candleSnapshot",
            "req": {
                "coin": COIN,
                "interval": interval.name,
                "startTime": 0,
                "endTime": int(now.timestamp() * 1000),
            },
        }
    )


def clean_candles(raw: list[dict], interval: Interval, now: pd.Timestamp) -> pd.DataFrame:
    """Pasa la respuesta de `candleSnapshot` a OHLCV y quita las velas abiertas y las sintéticas."""
    df = pd.DataFrame(raw, columns=["t", "o", "h", "l", "c", "v"])
    df.columns = ["open_time", "open", "high", "low", "close", "volume"]
    df = df.astype({c: "float64" for c in df.columns[1:]})
    df.index = opens = pd.DatetimeIndex(pd.to_datetime(df.pop("open_time"), unit="ms", utc=True))
    finished = opens + interval.delta <= now
    synthetic = (opens < SYNTHETIC_BEFORE) & (df.volume == 0)
    return df[finished & ~synthetic]


def funding_history(start_ms: int = 0) -> list[dict]:
    """Descarga la historia de funding desde `start_ms` (ms Unix), página a página."""
    records: list[dict] = []
    while True:
        page = info({"type": "fundingHistory", "coin": COIN, "startTime": start_ms})
        records += page
        if len(page) < PAGE_SIZE:
            return records
        start_ms = page[-1]["time"] + 1
        time.sleep(0.2)  # para no saturar la API pública


def funding_updates(records: list[dict], instrument: Instrument) -> list[FundingRateUpdate]:
    """Convierte registros de funding en FundingRateUpdate, con el intervalo deducido de los datos.

    El intervalo es el tiempo desde el pago anterior cuando vale 1h u 8h. Cualquier otra separación
    es un hueco en la historia, así que el registro conserva el intervalo del anterior.
    """
    times = [r["time"] for r in records]
    hours = [round((b - a) / 3_600_000) for a, b in zip(times, times[1:], strict=False)]
    first = next((h for h in hours if h in FUNDING_INTERVALS_H), FUNDING_INTERVALS_H[0])
    updates, interval_h = [], first
    for i, r in enumerate(records):
        if i > 0 and hours[i - 1] in FUNDING_INTERVALS_H:
            interval_h = hours[i - 1]
        ts = r["time"] * 1_000_000
        updates.append(
            FundingRateUpdate(
                instrument_id=instrument.id,
                rate=Decimal(r["fundingRate"]),
                interval=interval_h * 60,
                ts_event=ts,
                ts_init=ts,
            )
        )
    return updates
