"""El perfil de volumen ≈ de un run: desde velas de 1m, con su POC, su VA y sus POC prolongados.

Una sola cuenta, como la del TPO (tpo.py): el panel recibe las filas ya calculadas y solo las
pinta (docs/panel.md, "Perfil de volumen"). Es una estimación: sin las
operaciones, el volumen de cada vela de 1m se reparte a partes iguales por las filas de su rango
(de floor(low/row) a floor(high/row)); Mejora Continua midió que otros repartos no mejoran. Una
vela de volumen 0 no aporta nada, sin regla aparte.

- **Periodo** (Per-a): los del TPO (`tpo.period_start`), con su propio ajuste en el panel.
- **Fila** (Fv-a y Fm-a): la escalera 1-2-5, con el primer paso que no baja de 5 por diez mil de la
  apertura de la primera vela con volumen del perfil (`row_size`): con filas más finas, el POC
  estimado acierta la fila de las operaciones muy pocos días. La fila a mano también respeta ese
  mínimo: si es menor, sube a él y el perfil lo dice (`raised`).
- **POC y Value Area:** las de tpo.py (`poc` y `value_area`, con pesos).
- **POC prolongados** (Mag-a, Toque-a, Cuántos-a): como los del TPO, hasta que la mecha de una
  vela posterior pisa su fila, con toda la historia del catálogo y nada después del run. Los toques
  se miran con las velas de 30m (la caché de tpo.py): la mecha de una de 30m es la de sus minutos.
- **Caché** (Cv-a): los perfiles de toda la historia de cada (catálogo, instrumento, periodo,
  fila), hechos una vez e invalidados con la firma de los archivos de 1m (`_all_profiles`).
- **Perfiles juntados** (Cort-a): con las uniones del TPO (`tpo.join_periods`). Un perfil juntado
  se rehace con los minutos de su tramo, como el último cortado: no se suman los de la caché, que
  pueden tener filas distintas.
"""

import ctypes
import math
import threading
from collections import OrderedDict
from collections.abc import Collection
from dataclasses import dataclass, fields, replace
from itertools import pairwise
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.parquet as pq
from nautilus_trader.model.objects import FIXED_SCALAR
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.data.bars import INTERVALS, bar_type
from cayiforge.panel import tpo

SOURCE = INTERVALS["1m"]
# Lo menos que mide una fila, en tantos por diez mil de la apertura de la primera vela con volumen
# del perfil. Medido contra las operaciones de 14 días de Binance: con
# filas de 5 bp o más, el POC estimado cae a una fila o menos del real el 79 % de los días; con
# las de 1-2 bp, el 40 %.
MIN_ROW_BP = 5
# Las cuentas por fila, redondeadas a esta fracción de BTC: la suma acumulada deja ruido de coma
# flotante, y con él dos filas que empatan dejarían de empatar (y el POC, de seguir la regla).
VOLUME_DECIMALS = 6
PRICE_BYTES = 16  # el entero de precisión fija del catálogo (precisión alta de Nautilus)
# Las columnas de las velas de 1m que se leen, en el orden de `Minutes`.
COLUMNS = ("open", "low", "high", "volume")
# Cuántas (catálogo, instrumento, periodo, fila) guarda la caché: cada una, unos MB como mucho.
CACHE_SIZE = 16
# glibc no devuelve al sistema las páginas libres de su montón: sin esto, el panel se quedaba
# ~315 MiB más grande tras hacer una caché. En otra libc (macOS, musl) no existe y no hace nada.
_malloc_trim = getattr(ctypes.CDLL(None), "malloc_trim", None)


def row_size(price: float, manual: float | None = None) -> tuple[float, bool]:
    """La fila de un perfil que abre a `price`, y si la subió el mínimo.

    `price` es la apertura de su primera vela con volumen. La fila, el primer paso de la escalera
    1-2-5 que no baja de `MIN_ROW_BP` por diez mil de `price`, con cada borde en el paso de abajo:
    5 hasta 10.000, 10 hasta 20.000, 20 hasta 40.000, 50 hasta 100.000, 100 hasta 200.000 y 200
    hasta 400.000 (en la moneda de cotización del instrumento, como `price`). Con `manual`, esa
    fila, salvo que sea menor que el mínimo: entonces el mínimo, y True.
    """
    floor = price * MIN_ROW_BP / 10_000
    exponent = math.floor(math.log10(floor))
    steps = [m * 10.0**k for k in (exponent, exponent + 1) for m in tpo.LADDER]
    # Con un margen relativo, para que 50 cuente como 50 aunque el cociente salga 49,9999….
    least = min(step for step in steps if step >= floor * (1 - 1e-9))
    if manual is None:
        return least, False
    return (least, True) if manual < least else (manual, False)


@dataclass(frozen=True)
class VolumeProfile:
    """Un perfil de volumen: sus filas, el volumen de cada una, su POC y su Value Area.

    `start` y `end` son la apertura y el cierre de su periodo, y `row`, la fila (en la moneda de
    cotización; `raised`: la
    subió el mínimo). Las filas van desde abajo: la 0 es la `base`, la fila absoluta (su precio,
    base × row), y `volumes` tiene el de cada una, en BTC. `minutes` dice cuántas velas de 1m
    tiene el catálogo en el periodo (también las de volumen 0), para ver si le faltan.
    """

    start: pd.Timestamp
    end: pd.Timestamp
    row: float
    raised: bool
    base: int
    volumes: np.ndarray
    poc: int
    val: int
    vah: int
    minutes: int

    @property
    def poc_price(self) -> float:
        """El precio del borde de abajo de la fila del POC."""
        return (self.base + self.poc) * self.row


@dataclass(frozen=True)
class Minutes:
    """Velas de 1m, en orden.

    Su apertura (ns UTC), su precio de apertura, su mínimo, su máximo y su volumen (BTC).
    """

    opens: np.ndarray
    open: np.ndarray
    low: np.ndarray
    high: np.ndarray
    volume: np.ndarray

    def between(self, first: pd.Timestamp, last: pd.Timestamp) -> "Minutes":
        """Las que abren de `first` a `last`, como las daría `minutes` con esos dos instantes."""
        a, b = np.searchsorted(self.opens, [first.value, last.value + 1])
        return Minutes(*(getattr(self, f.name)[a:b] for f in fields(self)))


def spread(low: np.ndarray, high: np.ndarray, volume: np.ndarray) -> np.ndarray:
    """El volumen de cada fila si cada vela reparte el suyo a partes iguales de `low` a `high`.

    Filas desde la 0 hasta la más alta de `high`. Como `tpo.marks_per_row`, con la suma acumulada
    de lo que empieza y acaba en cada fila, y redondeado a `VOLUME_DECIMALS`.
    """
    share = volume / (high - low + 1)
    diff = np.zeros(int(high.max()) + 2, dtype=np.float64)
    np.add.at(diff, low, share)
    np.add.at(diff, high + 1, -share)
    return np.round(np.cumsum(diff)[:-1], VOLUME_DECIMALS)


def profiles(
    minutes: Minutes,
    period: str,
    manual: float | None = None,
    joins: Collection[pd.Timestamp] = (),
) -> list[VolumeProfile]:
    """Los perfiles de volumen de `period` de unas velas de 1m, uno por periodo con volumen.

    Con `joins`, los periodos unidos van en un solo perfil (`tpo.join_periods`). Cada uno con su
    fila (`row_size`), de la apertura de su primera vela con volumen y la fila a mano `manual`, si
    la hay.
    """
    traded = minutes.volume > 0
    if not traded.any():
        return []
    opens_ns = minutes.opens.astype(np.int64)
    traded_opens = pd.DatetimeIndex(opens_ns[traded], tz="UTC")
    starts, ends = tpo.join_periods(tpo.period_start(traded_opens, period), period, joins)
    first = np.flatnonzero(np.r_[True, starts[1:] != starts[:-1]])
    bounds = [*first.tolist(), int(traded.sum())]
    low_ticks = tpo.ticks(minutes.low[traded])
    high_ticks = tpo.ticks(minutes.high[traded])
    volume = minutes.volume[traded]
    opens = minutes.open[traded]
    out = []
    for a, b in pairwise(bounds):
        start = starts[a]
        row, raised = row_size(float(opens[a]), manual)
        size_ticks = int(tpo.ticks(row))
        low = low_ticks[a:b] // size_ticks
        high = high_ticks[a:b] // size_ticks
        base = int(low.min())
        volumes = spread(low - base, high - base, volume[a:b])
        p, val, vah = tpo.value_area(volumes.tolist())
        end = ends[start]
        # Cuántas velas (con volumen o sin él) tiene el perfil, de su apertura a su cierre.
        present = np.searchsorted(opens_ns, end.value) - np.searchsorted(opens_ns, start.value)
        out.append(
            VolumeProfile(
                start=start,
                end=end,
                row=row,
                raised=raised,
                base=base,
                volumes=volumes,
                poc=p,
                val=val,
                vah=vah,
                minutes=int(present),
            )
        )
    return out


def for_run(
    catalog: ParquetDataCatalog,
    instrument: str,
    period: str,
    row: float | None,
    first: pd.Timestamp,
    last: pd.Timestamp,
    pocs: bool,
    joins: Collection[pd.Timestamp] = (),
) -> dict[str, object]:
    """El perfil de volumen de un run que va de `first` a `last`, listo para el panel.

    Los periodos, como los del TPO (`tpo.for_run`): el primero, entero (Pr-a); el último, cortado
    por el run si acaba antes (`cut`), y cualquiera puede tener minutos sin vela (`missing`). Una
    vela de 1m cuenta si acaba dentro del run. Con `pocs`, los POC prolongados: los de sus perfiles
    y los de los de antes que nadie había pisado al abrirse el primer periodo, hasta la vela de 30m
    que los pisa (`touched`), o null. Con `joins`, los perfiles del run unidos van juntos, rehechos
    con los minutos de su tramo. Instantes en segundos UTC; filas desde la `base` de cada perfil.
    """
    first_period = tpo.period_start(pd.DatetimeIndex([first]), period)[0]
    counted_last = last.floor(SOURCE.freq) - SOURCE.delta
    run_end = counted_last + SOURCE.delta
    every = _all_profiles(catalog, instrument, period, row)
    joins = frozenset(joins)
    groups = tpo.chains([p for p in every if first_period <= p.start <= counted_last], joins)
    parts = [[group[0]] for group in groups]
    # Los juntados y el cortado por el run se rehacen con los minutos de su tramo, hasta el final
    # del run como mucho, leídos de una vez para todos: cada lectura cuesta ~0,2 s, sea del largo
    # que sea.
    spans = {
        i: (group[0].start, min(group[-1].end - SOURCE.delta, counted_last))
        for i, group in enumerate(groups)
        if len(group) > 1 or group[0].end > run_end
    }
    if spans:
        ordered = list(spans.values())  # en orden: el primero abre antes y el último acaba después
        read = minutes(catalog, instrument, ordered[0][0], ordered[-1][1])
        for i, (start, upto) in spans.items():
            parts[i] = profiles(read.between(start, upto), period, row, joins)
    whole = [p for part in parts for p in part]
    lines: list[tuple[VolumeProfile, pd.Timestamp | None]] = []
    if pocs:
        until = last.floor(tpo.SLOT.freq) - tpo.SLOT.delta
        candles = tpo.history(catalog, instrument, until)
        before = [p for p in every if p.start < first_period]
        old = tpo.first_touches(candles, before, until)
        lines = [(p, t) for p, t in zip(before, old, strict=True) if t is None or t >= first_period]
        lines += list(zip(whole, tpo.first_touches(candles, whole, until), strict=True))
    warnings = []
    found = _first_minute(catalog, instrument)
    if found is None or found > last:
        warnings.append(f"the catalog has no 1m candles of {instrument} in this run")
    elif found > first_period:
        warnings.append(
            f"the catalog has 1m candles of {instrument} from {found:%Y-%m-%d %H:%M} UTC: no "
            "volume profile before"
        )
    return {
        "instrument": instrument,
        "period": period,
        "source": SOURCE.name,
        "first": tpo.seconds(first_period),
        "end": tpo.seconds(run_end),
        "profiles": [profile_json(p, run_end, joins) for p in whole],
        "pocs": {
            "start": [tpo.seconds(p.start) for p, _ in lines],
            "end": [tpo.seconds(p.end) for p, _ in lines],
            "price": [p.poc_price for p, _ in lines],
            "row": [p.row for p, _ in lines],
            "touched": [None if t is None else tpo.seconds(t) for _, t in lines],
        },
        "warnings": warnings,
    }


def profile_json(
    p: VolumeProfile, run_end: pd.Timestamp, joins: Collection[pd.Timestamp] = ()
) -> dict[str, object]:
    """Un perfil del run para el panel: lo de `VolumeProfile` y por qué puede no estar completo.

    `cut`: el run acaba antes que su periodo. `missing`: los minutos sin vela de los que cuentan,
    de su apertura al final del run (huecos del catálogo). Los volúmenes, en BTC con 4 decimales.
    `joined`: las uniones de `joins` que caen dentro (vacía, un periodo solo).
    """
    counted = (min(p.end, run_end) - p.start) // SOURCE.delta
    return {
        "start": tpo.seconds(p.start),
        "end": tpo.seconds(p.end),
        "row": p.row,
        "raised": p.raised,
        "base": p.base,
        "volumes": np.round(p.volumes, 4).tolist(),
        "poc": p.poc,
        "val": p.val,
        "vah": p.vah,
        "cut": bool(p.end > run_end),
        "missing": max(int(counted) - p.minutes, 0),
        "joined": tpo.joined_in(p, joins),
    }


def minutes(
    catalog: ParquetDataCatalog,
    instrument: str,
    first: pd.Timestamp | None = None,
    last: pd.Timestamp | None = None,
) -> Minutes:
    """Las velas de 1m de `instrument` que abren de `first` a `last` (sin ellos, todas).

    Con pyarrow, sin construir una `Bar` de Nautilus por vela: la historia de Binance son 3,6
    millones. Los precios y el volumen van en el entero de precisión fija de Nautilus (16 bytes,
    little endian, por `FIXED_SCALAR`), como lee `backtest/hold_ref.closes`.

    :raises ValueError: si el precio no ocupa 16 bytes (uno de 8 se leería mal en silencio).
    """
    files = _files(catalog, instrument)
    if not files:
        return Minutes(np.array([], dtype=np.int64), *(np.array([], dtype=float) for _ in COLUMNS))
    where = None
    # El catálogo marca cada vela con su cierre.
    if first is not None:
        where = pc.field("ts_init") >= (first + SOURCE.delta).value
    if last is not None:
        upto = pc.field("ts_init") <= (last + SOURCE.delta).value
        where = upto if where is None else where & upto
    dataset = ds.dataset(files, format="parquet")
    closes = dataset.to_table(columns=["ts_init"], filter=where)["ts_init"].to_numpy()
    # Columna a columna, soltando cada una al pasarla a float: leídas todas a la vez, la historia
    # de Binance pasaba de 1 GB en memoria mientras se hacía.
    values = [_fixed(dataset.to_table(columns=[c], filter=where)[c]) for c in COLUMNS]
    pa.default_memory_pool().release_unused()
    opens = closes.astype(np.int64) - SOURCE.delta.value
    if np.any(opens[1:] < opens[:-1]):
        order = np.argsort(opens, kind="stable")
        opens, values = opens[order], [v[order] for v in values]
    return Minutes(opens, *values)


def _fixed(column: pa.ChunkedArray) -> np.ndarray:
    """Los números de una columna del catálogo en precisión fija de 16 bytes, como float.

    :raises ValueError: si no ocupan 16 bytes.
    """
    kind = column.type
    if not (isinstance(kind, pa.FixedSizeBinaryType) and kind.byte_width == PRICE_BYTES):
        raise ValueError(f"the catalog stores 1m candles as {kind}, not as 16-byte fixed point")
    raw = column.combine_chunks()
    # Un búfer de Arrow vale como bytes para numpy, pero sus stubs no lo dicen.
    words = np.frombuffer(raw.buffers()[1], dtype="<u8")  # pyright: ignore[reportArgumentType]
    words = words[raw.offset * 2 : (raw.offset + len(raw)) * 2].reshape(-1, 2)
    value = words[:, 1].view(np.int64).astype(float) * 2.0**64 + words[:, 0].astype(float)
    return value / FIXED_SCALAR


def _folder(catalog: ParquetDataCatalog, instrument: str) -> Path:
    """La carpeta de las velas de 1m de `instrument` en el catálogo."""
    return Path(catalog.path) / "data" / "bar" / str(bar_type(instrument, SOURCE))


def _files(catalog: ParquetDataCatalog, instrument: str) -> list[Path]:
    """Los archivos de velas de 1m de `instrument`, en orden."""
    return sorted(_folder(catalog, instrument).glob("*.parquet"))


def _first_minute(catalog: ParquetDataCatalog, instrument: str) -> pd.Timestamp | None:
    """La apertura de la primera vela de 1m del catálogo, de sus estadísticas; o None.

    El mínimo de todos los row groups de cada archivo: no hace falta que vayan en orden.
    """
    closes = []
    for f in _files(catalog, instrument):
        meta = pq.read_metadata(f)
        column = meta.schema.names.index("ts_init")
        for group in range(meta.num_row_groups):
            stats = meta.row_group(group).column(column).statistics
            if stats is not None and stats.has_min_max:
                closes.append(int(stats.min))
    return pd.Timestamp(min(closes), tz="UTC") - SOURCE.delta if closes else None


# Los perfiles de toda la historia de cada (catálogo, instrumento, periodo, fila a mano), con la
# firma de los archivos de 1m al hacerlos: leer y repartir la historia de Binance cuesta ~1 s.
_cache: OrderedDict[
    tuple[str, str, str, float | None],
    tuple[tuple[tuple[str, int, int], ...], list[VolumeProfile]],
] = OrderedDict()
_cache_lock = threading.Lock()


def _all_profiles(
    catalog: ParquetDataCatalog, instrument: str, period: str, row: float | None
) -> list[VolumeProfile]:
    """Los perfiles de `period` de toda la historia de 1m de `instrument`, de la caché si se puede.

    Valen mientras no cambien sus archivos. La firma es la de la caché de 30m (`tpo.signature`):
    el nombre, el tamaño y la modificación de cada archivo, que recogen uno nuevo (un `--pull`) y
    uno reescrito (una reingesta). Guarda las `CACHE_SIZE` últimas que se pidieron.

    Una fila a mano menor que la mínima de todos los perfiles sube en cada uno a la suya: salen los
    de fábrica, subidos (`raised`), sin otra entrada ni volver a leer (con BTC sobre 40.000 USDT,
    7, 8 y 9 dan lo mismo).
    """
    if row is not None:
        auto = _all_profiles(catalog, instrument, period, None)
        if row < min((p.row for p in auto), default=math.inf):
            return [replace(p, raised=True) for p in auto]
    key = (str(Path(catalog.path).resolve()), instrument, period, row)
    with _cache_lock:
        files = tpo.signature(_folder(catalog, instrument))
        cached = _cache.get(key)
        if cached is not None and cached[0] == files:
            _cache.move_to_end(key)
            return cached[1]
        built = profiles(minutes(catalog, instrument), period, row)
        if _malloc_trim is not None:
            _malloc_trim(0)
        _cache[key] = (files, built)
        _cache.move_to_end(key)
        while len(_cache) > CACHE_SIZE:
            _cache.popitem(last=False)
        return built
