"""Lee y limpia lo archivado en `data/raw/liqmap/` (y las velas de 1m que ya guarda la ingesta).

Todo se lee comprobado contra su suma guardada (`archive.read_verified`, `archive.read_tardis`) y
como dato, sin ejecutar nada de él.

Los `metrics` traen trampas medidas (Mejora Continua, run 28): filas repetidas (todo 2020, el
2021-05-19), filas desordenadas (2026) y huecos (el 2021-05-19 faltan las 11:30, 11:35 y 12:45).
Además, 481 filas de BTCUSDT traen el interés abierto y su valor a 0 mientras las demás columnas
siguen vivas: un tramo entero el 2022-03-07 desde las 15:30 (hasta el 08 a la 01:05) y filas
sueltas en otros días (del 2024-07-09 al 15, de 6 a 85 al día). Son filas vacías, no un mercado
sin posiciones. `clean_metrics` quita esas filas vacías y las repetidas idénticas, ordena, para si
dos filas de la misma hora dicen cosas distintas y deja los huecos como huecos, anotados: no
inventa datos.

Y el sello `create_time` no siempre significa lo mismo (revisor de liqmap, 2026-11-23): en BTCUSDT
es el final del periodo de 5 min (el instante de la foto) hasta el 2024-05-11, el inicio (la foto
es de 5 min después) del 2024-05-12 al 2026-11-15, y otra vez el final desde el 2026-11-16.
`align_stamps` lo detecta día a día comparando el precio implícito de cada fila (valor del OI
entre OI) con el mark de 1m, con el que casa exacto, y deja todos los sellos en el instante de la
foto.
"""

import gzip
import io
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from cayiforge.data import binance
from cayiforge.liqmap import archive

STEP = pd.Timedelta("5min")
# Cuánto puede separarse el precio implícito de una fila del cierre del mark para casar con él: el
# medido casa a menos de 0,05 pb; entre dos minutos distintos, casi nunca.
MATCH_TOLERANCE = 0.05e-4
METRICS_COLUMNS = ["create_time", "symbol", "sum_open_interest", "sum_open_interest_value"]


@dataclass
class MetricsReport:
    """Lo que hizo `clean_metrics`: filas quitadas, archivos desordenados y huecos."""

    rows_in: int = 0
    stamp_spans: list[tuple[pd.Timestamp, pd.Timestamp, str]] = field(default_factory=list)
    empty_rows: int = 0
    exact_duplicates: int = 0
    unordered_files: list[str] = field(default_factory=list)
    off_grid: int = 0
    gaps: list[tuple[pd.Timestamp, pd.Timestamp, int]] = field(default_factory=list)

    def lines(self) -> list[str]:
        """Resume el informe en líneas para leerlas."""
        missing = sum(n for _, _, n in self.gaps)
        out = [
            f"rows read {self.rows_in}, empty rows (open interest 0 or missing) dropped "
            f"{self.empty_rows}, exact duplicates dropped {self.exact_duplicates}, "
            f"files out of order {len(self.unordered_files)}, rows off the 5 min grid "
            f"{self.off_grid}, gaps {len(self.gaps)} ({missing} missing rows)"
        ]
        out += [f"  stamp {a:%Y-%m-%d} .. {b:%Y-%m-%d}: {how}" for a, b, how in self.stamp_spans]
        out += [
            f"  gap {a:%Y-%m-%d %H:%M} .. {b:%Y-%m-%d %H:%M}: {n} rows" for a, b, n in self.gaps
        ]
        return out


def parse_metrics(zip_bytes: bytes) -> pd.DataFrame:
    """Lee un zip diario de `metrics`, en el orden del archivo: `time`, `oi` y `oi_value`.

    `time` es `create_time` en UTC, tal cual: unas épocas es el final del periodo de 5 min y otras
    el inicio (`align_stamps` lo deja siempre en el instante de la foto).
    `oi` es `sum_open_interest`: BTC en BTCUSDT y contratos de 100 USD en BTCUSD_PERP.

    :raises ValueError: si las columnas no son las esperadas.
    """
    name, text = binance.zipped_csv(zip_bytes)
    df = pd.read_csv(io.StringIO(text))
    if list(df.columns[: len(METRICS_COLUMNS)]) != METRICS_COLUMNS:
        raise ValueError(f"{name}: unexpected columns {list(df.columns)}")
    return pd.DataFrame(
        {
            "time": pd.to_datetime(df.create_time, utc=True),
            "oi": df.sum_open_interest.astype(float),
            "oi_value": df.sum_open_interest_value.astype(float),
            "file": name,
        }
    )


def implied_price(rows: pd.DataFrame, symbol: str) -> pd.Series:
    """El precio con el que Binance valoró el OI de cada fila: USD por BTC.

    BTCUSDT: valor en USD entre OI en BTC. BTCUSD_PERP: OI en contratos de 100 USD entre valor en
    BTC.
    """
    if symbol.endswith("USDT"):
        return rows.oi_value / rows.oi
    return rows.oi * 100 / rows.oi_value


def align_stamps(
    raw_rows: pd.DataFrame, mark: pd.DataFrame, symbol: str
) -> tuple[pd.DataFrame, list[tuple[pd.Timestamp, pd.Timestamp, str]]]:
    """Pone el sello de cada fila en el instante de su foto, decidiendo día a día.

    Una fila con sello T es la foto de T si su precio implícito casa con el cierre del mark del
    minuto que acaba en T, y la de T + 5 min si casa con el del minuto que acaba en T + 5 min.
    Cada día (un archivo) va entero con la que más filas casan. Un día sin ninguna que case (sin
    mark, o con el OI vacío) toma lo del día anterior conocido, o del siguiente si es de los
    primeros.

    :returns: las filas con `time` corregido, y los tramos de días seguidos con la misma regla
        ("end": el sello ya era el final; "start": era el inicio y se suman 5 min).
    """
    rows = raw_rows[raw_rows.oi > 0]
    t = pd.DatetimeIndex(rows.time)
    price = implied_price(rows, symbol).to_numpy()
    close = mark.close
    at_end = close.reindex(t - pd.Timedelta("1min")).to_numpy()
    at_next = close.reindex(t + STEP - pd.Timedelta("1min")).to_numpy()
    votes = (
        pd.DataFrame(
            {
                "end": np.abs(price / at_end - 1) < MATCH_TOLERANCE,
                "start": np.abs(price / at_next - 1) < MATCH_TOLERANCE,
            },
            index=t.floor("1D"),
        )
        .groupby(level=0)
        .sum()
    )
    # 1: el sello es el inicio; 0: el final; NaN: no se sabe (se hereda del vecino).
    decided = pd.Series(
        np.where(votes.start > votes.end, 1.0, np.where(votes.end > votes.start, 0.0, np.nan)),
        index=votes.index,
    )
    days = pd.DatetimeIndex(raw_rows.time).floor("1D")
    late_days = decided.reindex(days.unique().sort_values()).ffill().bfill().fillna(0.0)
    regime = late_days.map({1.0: "start", 0.0: "end"})
    late = regime.reindex(days).to_numpy() == "start"
    out = raw_rows.assign(time=pd.DatetimeIndex(raw_rows.time) + pd.to_timedelta(late * 5, "min"))
    spans: list[tuple[pd.Timestamp, pd.Timestamp, str]] = []
    for day, how in regime.items():
        day = pd.Timestamp(str(day))
        if spans and spans[-1][2] == how:
            spans[-1] = (spans[-1][0], day, str(how))
        else:
            spans.append((day, day, str(how)))
    return out, spans


def clean_metrics(raw_rows: pd.DataFrame) -> tuple[pd.DataFrame, MetricsReport]:
    """Limpia las filas de `metrics` de varios archivos (`parse_metrics` concatenado).

    Quita las filas vacías (interés abierto 0 o ausente) y las idénticas repetidas, ordena por
    hora y anota los huecos de la rejilla de 5 min sin rellenarlos.

    :returns: `oi` y `oi_value` indexados por `time`, únicos y en orden, y el informe.
    :raises ValueError: si dos filas de la misma hora traen valores distintos, si alguna hora no
        cae en la rejilla de 5 min.
    """
    report = MetricsReport(rows_in=len(raw_rows))
    for name, rows in raw_rows.groupby("file", sort=False):
        if not rows.time.is_monotonic_increasing:
            report.unordered_files.append(str(name))
    values = raw_rows[["time", "oi", "oi_value"]]
    empty = ~(values.oi > 0)
    report.empty_rows = int(empty.sum())
    values = values[~empty]
    unique = values.drop_duplicates()
    report.exact_duplicates = len(values) - len(unique)
    clash = unique.time.duplicated(keep=False)
    if clash.any():
        first = unique.time[clash].iloc[0]
        raise ValueError(
            f"{int(clash.sum())} rows share a time with different values, the first at {first}"
        )
    df = unique.set_index("time").sort_index()
    idx = pd.DatetimeIndex(df.index)
    report.off_grid = int((idx != idx.floor(STEP)).sum())
    if report.off_grid:
        raise ValueError(f"{report.off_grid} rows are off the 5 min grid")
    jumps = idx[1:] - idx[:-1]
    for i in np.flatnonzero(jumps > STEP).tolist():
        before, after = idx[i], idx[i + 1]
        report.gaps.append((before + STEP, after - STEP, int((after - before) / STEP) - 1))
    return df, report


def metrics_keys(raw: Path, symbol: str) -> list[Path]:
    """Los zips de `metrics` archivados de `symbol`, en orden."""
    market = "um" if symbol.endswith("USDT") else "cm"
    return sorted((raw / f"data/futures/{market}/daily/metrics/{symbol}").glob("*.zip"))


def load_metrics(raw: Path, symbol: str) -> tuple[pd.DataFrame, MetricsReport]:
    """Lee toda la historia archivada de `metrics` de `symbol`, con el sello alineado y limpia."""
    rows = [parse_metrics(archive.read_verified(p)) for p in metrics_keys(raw, symbol)]
    aligned, spans = align_stamps(
        pd.concat(rows, ignore_index=True), load_mark(raw, symbol), symbol
    )
    df, report = clean_metrics(aligned)
    report.stamp_spans = spans
    return df, report


def load_candles(directory: Path, pattern: str = "*.zip") -> pd.DataFrame:
    """Lee las velas de 1m de los zips de `directory`, comprobados, sin minutos repetidos.

    Sirve para el mark (`markPriceKlines`, mismo formato) y para las velas de precio. Si un mes
    está en su zip mensual y en diarios, cuenta el último leído (los diarios van después).

    :returns: open, high, low, close y volume, indexados por la apertura de cada minuto (UTC).
    """
    paths = sorted(directory.glob(pattern), key=lambda p: (len(p.stem), p.stem))
    frames = [binance.parse_klines(archive.read_verified(p)) for p in paths]
    df = pd.concat(frames)
    return df[~df.index.duplicated(keep="last")].sort_index()


def load_mark(raw: Path, symbol: str) -> pd.DataFrame:
    """Lee el mark de 1m archivado de `symbol` (mensuales y diarios)."""
    market = "um" if symbol.endswith("USDT") else "cm"
    monthly = load_candles(raw / f"data/futures/{market}/monthly/markPriceKlines/{symbol}/1m")
    daily_dir = raw / f"data/futures/{market}/daily/markPriceKlines/{symbol}/1m"
    if not daily_dir.exists():
        return monthly[["open", "high", "low", "close"]]
    daily = load_candles(daily_dir)
    df = pd.concat([monthly, daily])
    return df[~df.index.duplicated(keep="last")].sort_index()[["open", "high", "low", "close"]]


def load_price_1m(binance_raw: Path, symbol: str = "BTCUSDT") -> pd.DataFrame:
    """Lee las velas de 1m de precio (con volumen) que ya archivó la ingesta en `data/raw`.

    Solo los zips mensuales y los diarios de velas que haya; sin los días rehechos de
    `binance-state/repairs.json` (solo servirían aquí para repartir volumen, docs/liquidaciones.md).
    """
    monthly = load_candles(binance_raw / f"data/futures/um/monthly/klines/{symbol}/1m")
    daily_dir = binance_raw / f"data/futures/um/daily/klines/{symbol}/1m"
    if not daily_dir.exists():
        return monthly
    daily = load_candles(daily_dir)
    daily = daily[daily.index > monthly.index[-1]]
    return pd.concat([monthly, daily]).sort_index()


def parse_tardis(data: bytes) -> pd.DataFrame:
    """Lee un día de liquidaciones de Tardis: `time`, `side`, `price`, `amount`.

    `side` es el de la orden de liquidación: "sell" liquida un largo; "buy", un corto. `price` es el
    de la orden (el `p` de `forceOrder`, el precio de quiebra, ~0,35 % más allá del mark que la
    disparó), y `amount`, lo llenado (`z`); Tardis solo guarda las órdenes FILLED (su mapeador,
    tardis-node). Las filas con precio 0 (4 en todo el archivo, todas "buy") se quitan: no dicen
    dónde fue. Un archivo vacío (el 2019-12-01, antes de que Tardis grabara liquidaciones) da una
    tabla vacía.

    :raises ValueError: si las columnas no son las esperadas.
    """
    text = gzip.decompress(data)
    if not text.strip():
        return pd.DataFrame(
            {
                "time": pd.DatetimeIndex([], tz="UTC"),
                "side": pd.Series([], dtype=str),
                "price": pd.Series([], dtype=float),
                "amount": pd.Series([], dtype=float),
            }
        )
    df = pd.read_csv(io.BytesIO(text))
    expected = ["exchange", "symbol", "timestamp", "local_timestamp", "id", "side", "price"]
    if list(df.columns[: len(expected)]) != expected or "amount" not in df.columns:
        raise ValueError(f"unexpected Tardis columns {list(df.columns)}")
    out = pd.DataFrame(
        {
            "time": pd.to_datetime(df.timestamp, unit="us", utc=True),
            "side": df.side.str.lower(),
            "price": df.price.astype(float),
            "amount": df.amount.astype(float),
        }
    )
    return out[out.price > 0].reset_index(drop=True)


def load_tardis(raw: Path) -> dict[pd.Period, pd.DataFrame]:
    """Lee todos los días 1 de Tardis archivados, comprobados con el manifiesto."""
    out = {}
    for name in sorted(archive.read_manifest(raw)):
        month = pd.Period(name.split("-liquidations-")[1][:7], "M")
        out[month] = parse_tardis(archive.read_tardis(raw, month))
    return out


def parse_cm_liquidations(zip_bytes: bytes) -> pd.DataFrame:
    """Lee un día de `liquidationSnapshot` de BTCUSD_PERP, sin las filas idénticas repetidas.

    Cada fila viene dos veces en los archivos de Binance (Mejora Continua, run 28). `amount` va
    en contratos de 100 USD; `price` es el de la orden y `avg_price`, el medio de ejecución.

    :raises ValueError: si las columnas no son las esperadas.
    """
    name, text = binance.zipped_csv(zip_bytes)
    df = pd.read_csv(io.StringIO(text)).drop_duplicates()
    expected = {"time", "side", "original_quantity", "price", "average_price"}
    if not expected <= set(df.columns):
        raise ValueError(f"{name}: unexpected columns {list(df.columns)}")
    return pd.DataFrame(
        {
            "time": pd.to_datetime(df.time, unit="ms", utc=True),
            "side": df.side.str.lower(),
            "price": df.price.astype(float),
            "avg_price": df.average_price.astype(float),
            "amount": df.original_quantity.astype(float),
        }
    ).sort_values("time", kind="stable", ignore_index=True)


def load_cm_liquidations(raw: Path) -> pd.DataFrame:
    """Lee todas las `liquidationSnapshot` archivadas de BTCUSD_PERP."""
    directory = raw / "data/futures/cm/daily/liquidationSnapshot/BTCUSD_PERP"
    frames = [
        parse_cm_liquidations(archive.read_verified(p)) for p in sorted(directory.glob("*.zip"))
    ]
    return pd.concat(frames, ignore_index=True)
