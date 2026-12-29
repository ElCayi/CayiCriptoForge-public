"""Ayudantes de los tests de la ingesta de Binance: un `binance-state/` de prueba y Binance falso.

El Binance falso (`World`) publica, para BTCUSDT, un mes (2025-01) con solo dos días de velas
(el 13 y el 14): el zip mensual de 1m, los de 1h y 1d, el de funding y los trades diarios. Las
velas salen de los trades, una operación por minuto, así que todo cuadra hasta que un test lo
estropee o lo republique.
"""

import hashlib
import io
import zipfile
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from cayiforge.data import binance, binance_state, republished, witness


def empty_state(root: Path) -> binance_state.State:
    """Crea en `root` un `binance-state/` vacío: sin huellas, días rehechos, excepciones ni más."""
    state_dir = root / binance_state.STATE_DIR
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / binance_state.PINS).touch()
    (state_dir / binance_state.REPAIRS).write_text("{}\n")
    (state_dir / binance_state.EXCEPTIONS).write_text("[]\n")
    (state_dir / binance_state.REJECTED).touch()
    (state_dir / binance_state.REPUBLICATIONS).touch()
    return binance_state.State.load(state_dir)


SYMBOL = "BTCUSDT"
DAYS = [pd.Timestamp("2025-01-13", tz="UTC"), pd.Timestamp("2025-01-14", tz="UTC")]
MONTHLY_1M = f"data/futures/um/monthly/klines/{SYMBOL}/1m/{SYMBOL}-1m-2025-01.zip"
MONTHLY_1H = f"data/futures/um/monthly/klines/{SYMBOL}/1h/{SYMBOL}-1h-2025-01.zip"
MONTHLY_1D = f"data/futures/um/monthly/klines/{SYMBOL}/1d/{SYMBOL}-1d-2025-01.zip"
FUNDING = f"data/futures/um/monthly/fundingRate/{SYMBOL}/{SYMBOL}-fundingRate-2025-01.zip"
Trade = tuple[int, str, str, int]  # id, precio, cantidad, ms


def set_aside(raw: Path, folder: str, key: str) -> list[bytes]:
    """Las copias de `key` apartadas en `<raw>/<folder>/` ("superseded" o "rejected"), por hora."""
    return [p.read_bytes() for p in sorted((raw / folder).glob(f"*/{key}"))]


def trades_key(day: pd.Timestamp) -> str:
    """La clave del zip de trades de `day`."""
    return binance.DAILY_KEYS["trades"].format(symbol=SYMBOL, day=f"{day:%Y-%m-%d}")


def zipped(name: str, text: str) -> bytes:
    """Un zip con un solo archivo, como los de Binance."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, text)
    return buf.getvalue()


def trades_rows(day: pd.Timestamp) -> list[Trade]:
    """Una operación por minuto de `day`, con `id` que no se repiten entre días."""
    start = int(day.value // 1_000_000)
    first = 1_000_000 * day.day
    return [
        (first + i, f"{1000 + (i % 97) / 10:.1f}", f"{1 + i % 5}.000", start + i * 60_000 + 7)
        for i in range(1440)
    ]


def trades_zip(rows: list[Trade]) -> bytes:
    """Un zip de trades de Binance, con cabecera."""
    lines = [f"{i},{p},{q},0,{t},true" for i, p, q, t in rows]
    head = "id,price,qty,quote_qty,time,is_buyer_maker\n"
    return zipped("trades.csv", head + "\n".join(lines) + "\n")


def candles_of(rows: list[Trade], day: pd.Timestamp) -> pd.DataFrame:
    """Las velas de 1m de `day` que salen de sus trades."""
    return binance.trades_to_1m(trades_zip(rows), day, prev_close=float("nan"))


def klines_zip(candles: pd.DataFrame, step: pd.Timedelta, order: list[int] | None = None) -> bytes:
    """Un zip de velas de Binance de `step`; `order` reordena sus filas."""
    ms = int(step / pd.Timedelta("1ms"))
    opens = pd.DatetimeIndex(candles.index).as_unit("ms").asi8
    rows = [
        f"{t},{r.open:.2f},{r.high:.2f},{r.low:.2f},{r.close:.2f},{r.volume:.3f},{t + ms - 1},0,0"
        for t, r in zip(opens, candles.itertuples(), strict=True)
    ]
    if order is not None:
        rows = [rows[i] for i in order]
    head = "open_time,open,high,low,close,volume,close_time,quote_volume,count\n"
    return zipped("klines.csv", head + "\n".join(rows) + "\n")


def like_binance(candles_1m: pd.DataFrame, freq: str) -> pd.DataFrame:
    """Las velas de `freq` que publicaría Binance: los precios, de los minutos con operaciones."""
    agg = witness.AGGREGATE
    traded = candles_1m[candles_1m.volume > 0]
    out = traded.resample(freq).agg({c: agg[c] for c in witness.PRICES})
    return out.assign(volume=candles_1m.volume.resample(freq).sum())


FUNDING_TIMES = [int(DAYS[0].value // 1_000_000) + h * 3_600_000 for h in (0, 8, 16, 24, 32, 40)]
RATES = ["0.00010000", "0.00012000", "-0.00003000", "0.00005000", "0.00010000", "0.00007000"]


def funding_zip(rates: list[str], times: list[int] = FUNDING_TIMES, interval: str = "8") -> bytes:
    """Un zip de funding de Binance, un pago en cada una de `times`."""
    lines = [f"{t},{interval},{r}" for t, r in zip(times, rates, strict=True)]
    head = "calc_time,funding_interval_hours,last_funding_rate\n"
    return zipped("funding.csv", head + "\n".join(lines) + "\n")


class World:
    """Lo que publica Binance hoy (clave -> bytes, con su CHECKSUM), y qué se le ha pedido."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
        self.files: dict[str, bytes] = {}
        self.asked: list[str] = []
        self.api = [(t, Decimal(r)) for t, r in zip(FUNDING_TIMES, RATES, strict=True)]
        self.raw = root / "raw"
        self.state = empty_state(root)
        self.trades = {day: trades_rows(day) for day in DAYS}
        self.candles = pd.concat([candles_of(self.trades[day], day) for day in DAYS])
        self.put(MONTHLY_1M, klines_zip(self.candles, binance.ONE_MINUTE))
        self.publish_witness(self.candles)
        self.put(FUNDING, funding_zip(RATES))
        for day in DAYS:
            self.put(trades_key(day), trades_zip(self.trades[day]))
        monkeypatch.setattr(binance, "download", self.download)
        monkeypatch.setattr(binance, "list_keys", self.list_keys)
        monkeypatch.setattr(binance, "size_of", lambda key: len(self.files[key]))
        monkeypatch.setattr(republished, "funding_from_api", self.funding_from_api)

    def put(self, key: str, data: bytes) -> None:
        """Publica (o republica) `key` con su CHECKSUM."""
        self.files[key] = data
        sha = hashlib.sha256(data).hexdigest()
        self.files[key + ".CHECKSUM"] = f"{sha}  {key.rsplit('/', 1)[1]}\n".encode()

    def publish_witness(self, candles_1m: pd.DataFrame) -> None:
        """Publica el 1h y el 1d que salen de `candles_1m`."""
        for key, freq in ((MONTHLY_1H, "1h"), (MONTHLY_1D, "1D")):
            self.put(key, klines_zip(like_binance(candles_1m, freq), pd.Timedelta(freq)))

    def download(self, key: str) -> bytes:
        self.asked.append(key)
        return self.files[key]

    def list_keys(self, prefix: str) -> list[str]:
        return sorted(k for k in self.files if k.startswith(prefix) and k.endswith(".zip"))

    def funding_from_api(
        self, symbol: str, start: pd.Timestamp, end: pd.Timestamp
    ) -> list[tuple[int, Decimal]]:
        lo, hi = start.value // 1_000_000, end.value // 1_000_000
        return [(t, r) for t, r in self.api if lo <= t < hi]

    def sha(self, key: str) -> str:
        """El sha256 de lo que se publica hoy en `key`."""
        return hashlib.sha256(self.files[key]).hexdigest()
