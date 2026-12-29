"""El TPO (Time Price Opportunity) de un run: sus perfiles, POC, Value Area y POC desnudos.

La única cuenta del TPO: el panel recibe las filas ya calculadas y solo las pinta (docs/panel.md,
"TPO"). Cada tramo es una vela de 30m del catálogo, sea cual sea el marco del gráfico:
una vela de 30m marca todas las filas de su mínimo a su máximo, y eso es lo
mismo que darían las de 1m. La fila k cubre los precios [k·row, (k+1)·row), así que una vela marca
de floor(low/row) a floor(high/row). Una vela de volumen 0 no marca (Pl-a): en Binance son paradas
o fallos del archivo (docs/datos.md, "Huecos conocidos").

- **Periodo** (Per-a): el día de 00:00 a 00:00 UTC, la semana desde el lunes a las 00:00 UTC y el
  mes natural, también en UTC.
- **Fila** (Fila-a, As-1): fina y estable, que no sigue al zoom. Sale del precio de apertura de
  cada perfil, × 15/70.000, redondeado a la escalera 1-2-5 (la más cercana en escala logarítmica);
  o la que se fije a mano.
- **POC y Value Area** (Reg-a): la regla del código publicado de ATAS (DynamicLevels.cs, modo TPO),
  en una implementación propia. POC: la fila con más marcas; si empatan, la más cercana
  al centro del rango; si siguen empatadas, la de arriba. VA: desde el POC se comparan las dos
  filas de arriba con las dos de abajo, se añade el lado mayor (arriba si empatan) y se para al
  llegar al 70 % de las marcas.
- **POC desnudo** (Mag-a, Toque-a, Cuántos-a): el POC se prolonga hasta que la mecha de una vela
  posterior pisa su fila. Se mira con toda la historia de 30m del catálogo, no solo con el run,
  pero solo hasta el último instante del run: lo de después, el gráfico no lo enseña.
- **Perfiles juntados**: el panel manda las uniones, los cierres de
  periodo tras los que un perfil sigue con el siguiente que tenga velas (`join_periods`), y aquí se
  rehace el perfil juntado entero, con su fila, su POC y su VA.
- **IB, single prints y colas** (ronda 3c): el IB, la primera hora de un perfil de día (sus tramos
  0 y 1, `initial_balance`); single print, una fila con una sola marca; cola, los single prints
  seguidos desde el máximo (vendedora) o desde el mínimo (compradora), de `tail_rows` filas o más
  (`single_prints`, `tails`).
"""

import math
import threading
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import NamedTuple, Protocol

import numpy as np
import pandas as pd
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.data.bars import INTERVALS, OHLCV, bar_type
from cayiforge.panel import chart

# Un tramo del TPO es una vela de 30m, sea cual sea el marco del gráfico (Tpo30).
SLOT = INTERVALS["30m"]
PERIODS = ("day", "week", "month")
# Lo que dura un día y una semana; el mes, natural (`period_end`).
PERIOD_DAYS = {"day": 1, "week": 7}
# Lo que mide la fila fina respecto al precio: 15 con BTC a 70.000 (Fila-a, fina; en la moneda de
# cotización del instrumento, como todos los precios aquí).
ROW_SHARE = 15 / 70_000
LADDER = (1, 2, 5)
VALUE_AREA_PERCENT = 70
# Cuántas filas se comparan a la vez al crecer la Value Area ("Levels at a time 2" de ATAS).
VALUE_AREA_STEP = 2
# Las medias horas del Initial Balance, desde la primera del perfil ("start 1, length 2" de ATAS).
IB_SLOTS = 2
# Cuántos single prints seguidos hacen cola, de fábrica: con la fila fina, una
# "cola" de 2 filas (20-40 USDT) sale en casi todos los días; con 5, en 6-8 de cada 10.
TAIL_ROWS = 5
# Cuántas uniones admite una petición: de sobra para juntar a mano.
MAX_JOINS = 5_000
# Los precios se pasan a enteros de esta fracción para partirlos en filas sin ruido de coma flotante
# (78800 / 20 da 3940 exacto, pero 0.3 / 0.1 no da 3).
TICKS = 10**6
_WEEK_ORIGIN = pd.Timedelta(4, "D")  # de la época (jueves) al primer lunes


def row_size(price: float) -> float:
    """La fila fina de un perfil que abre a `price`: price × 15/70.000, en la 1-2-5.

    En la moneda de cotización del instrumento, como `price`. La más cercana en escala logarítmica
    entre 1, 2 y 5 × 10ⁿ. Salta de 10 a 20 a los 65.997 (√200 × 70.000/15) y de 20 a 50 a los
    147.573 (√1000 × 70.000/15). El perfil
    de volumen lleva la suya, más gruesa (`volprofile.row_size`).
    """
    target = price * ROW_SHARE
    exponent = math.floor(math.log10(target))
    steps = [m * 10.0**k for k in (exponent - 1, exponent, exponent + 1) for m in LADDER]
    return min(steps, key=lambda step: abs(math.log(step / target)))


def poc(counts: Sequence[float]) -> int:
    """La fila del POC (desde abajo, empezando en 0) de un perfil con `counts` por fila.

    La de más cuenta; si empatan, la más cercana al centro del rango; si siguen, la de arriba.
    `counts` son las marcas del TPO, pero puede ser cualquier peso por fila, también float (el
    volumen del perfil de volumen).
    """
    best = max(counts)
    middle = len(counts) - 1  # el doble del centro, para comparar sin fracciones
    return max(
        (i for i, n in enumerate(counts) if n == best), key=lambda i: (-abs(2 * i - middle), i)
    )


def value_area(counts: Sequence[float], percent: int = VALUE_AREA_PERCENT) -> tuple[int, int, int]:
    """El POC y la Value Area de un perfil con `counts` por fila: (POC, VAL, VAH).

    Filas desde abajo, empezando en 0, con VAL y VAH dentro de la VA. Desde el POC, se suman las
    `VALUE_AREA_STEP` filas de arriba y las de abajo (las que queden, en un borde) y se añade el
    lado mayor, el de arriba si empatan, hasta llegar a `percent` (en %) del total. Como `poc`,
    vale con cualquier peso por fila.
    """
    counts = list(counts)
    p = poc(counts)
    total = sum(counts)
    inside = counts[p]
    low = high = p
    while inside * 100 < total * percent and (low > 0 or high < len(counts) - 1):
        up = counts[high + 1 : high + 1 + VALUE_AREA_STEP]
        down = counts[max(low - VALUE_AREA_STEP, 0) : low]
        if up and sum(up) >= sum(down):
            inside += sum(up)
            high += len(up)
        else:
            inside += sum(down)
            low -= len(down)
    return p, low, high


def period_start(opens: pd.DatetimeIndex, period: str) -> pd.DatetimeIndex:
    """La apertura del periodo (`day`, `week` o `month`) que contiene cada instante de `opens`.

    En UTC: el día desde las 00:00, la semana desde el lunes a las 00:00 y el mes natural.
    """
    if period == "day":
        return opens.floor("1D")
    if period == "week":
        return (opens - _WEEK_ORIGIN).floor("7D") + _WEEK_ORIGIN
    if period == "month":
        naive = opens.tz_convert(None)
        return pd.DatetimeIndex(naive.to_period("M").to_timestamp()).tz_localize("UTC")
    raise ValueError(f"unknown period {period}; valid: {', '.join(PERIODS)}")


def period_end(start: pd.Timestamp, period: str) -> pd.Timestamp:
    """El cierre del periodo `period` que abre en `start` (la apertura del siguiente)."""
    if period == "month":
        return start + pd.offsets.MonthBegin(1)
    return start + pd.Timedelta(PERIOD_DAYS[period], "D")


def is_boundary(t: pd.Timestamp, period: str) -> bool:
    """Si `t` es la apertura de un periodo `period` (y el cierre del anterior)."""
    return period_start(pd.DatetimeIndex([t]), period)[0] == t


class WithSpan(Protocol):
    """Lo que piden `chains` y `joined_in` a un perfil o a un periodo: su apertura y su cierre."""

    @property
    def start(self) -> pd.Timestamp:
        """La apertura de su (primer) periodo."""
        ...

    @property
    def end(self) -> pd.Timestamp:
        """El cierre de su (último) periodo."""
        ...


class Span(NamedTuple):
    """Un periodo y nada más: su apertura y su cierre (lo que `join_periods` pasa a `chains`)."""

    start: pd.Timestamp
    end: pd.Timestamp


def chains[S: WithSpan](spans: Sequence[S], joins: Collection[pd.Timestamp]) -> list[list[S]]:
    """Agrupa `spans` (en orden) en perfiles: cada uno sigue al anterior si este cierra en `joins`.

    La regla de las uniones, la misma para el TPO (`join_periods`) y para el perfil de volumen
    (volprofile.py), que la aplica a sus perfiles ya hechos.
    """
    out: list[list[S]] = []
    for span in spans:
        if out and out[-1][-1].end in joins:
            out[-1].append(span)
        else:
            out.append([span])
    return out


def join_periods(
    starts: pd.DatetimeIndex, period: str, joins: Collection[pd.Timestamp]
) -> tuple[pd.DatetimeIndex, dict[pd.Timestamp, pd.Timestamp]]:
    """La apertura del perfil (juntado o no) de cada instante, y el cierre de cada perfil.

    `starts` es la apertura del periodo de cada instante, en orden. Un perfil sigue con el
    siguiente periodo que aparece en `starts` (los vacíos de en medio quedan dentro) si el cierre
    de su último periodo está en `joins` (`chains`). Sin uniones, cada periodo es su perfil.
    """
    unique = starts.unique()
    shift = (
        pd.offsets.MonthBegin(1) if period == "month" else pd.Timedelta(PERIOD_DAYS[period], "D")
    )
    period_ends = unique + shift
    if not joins:
        return starts, dict(zip(unique, period_ends, strict=True))
    groups = chains([Span(s, e) for s, e in zip(unique, period_ends, strict=True)], joins)
    # La apertura de su perfil, para cada periodo de `unique` (en el mismo orden).
    heads = pd.DatetimeIndex([group[0].start for group in groups for _ in group])
    ends = {group[0].start: group[-1].end for group in groups}
    return heads[unique.get_indexer(starts)], ends


@dataclass(frozen=True)
class Profile:
    """Un perfil TPO: sus filas, sus marcas, su POC y su Value Area.

    `start` y `end` son la apertura y el cierre de su periodo, y `row`, la fila (en la moneda de
    cotización). Las filas
    van desde abajo: la 0 es la `base`, la fila absoluta (su precio, base × row), y `counts` tiene
    las marcas de cada una. Cada vela de 30m que marca da un tramo en `slot`, `low` y `high`: su
    número dentro del periodo (0, el que abre a la apertura del periodo) y sus filas más baja y
    más alta. `open_row` y `close_row` son las filas de la apertura de la primera vela y del cierre
    de la última, y `poc`, `val` y `vah`, los de `value_area`. `ib`, las filas más baja y más alta
    de su Initial Balance (solo en los de día), o None.
    """

    start: pd.Timestamp
    end: pd.Timestamp
    row: float
    base: int
    counts: np.ndarray
    slot: np.ndarray
    low: np.ndarray
    high: np.ndarray
    open_row: int
    close_row: int
    poc: int
    val: int
    vah: int
    ib: tuple[int, int] | None = None

    @property
    def slots(self) -> int:
        """Los tramos de 30 min que tiene el periodo entero."""
        return int((self.end - self.start) / SLOT.delta)

    @property
    def poc_price(self) -> float:
        """El precio del borde de abajo de la fila del POC."""
        return (self.base + self.poc) * self.row


def ticks(prices: np.ndarray | float) -> np.ndarray:
    """Los precios en enteros de 1/TICKS, redondeados (los del catálogo tienen pocos decimales)."""
    return np.rint(np.asarray(prices, dtype=np.float64) * TICKS).astype(np.int64)


def profiles(
    candles: pd.DataFrame,
    period: str,
    row: float | None = None,
    with_value_area: bool = True,
    joins: Collection[pd.Timestamp] = (),
) -> list[Profile]:
    """Los perfiles de `period` de unas velas de 30m (OHLCV indexadas por su apertura, en orden).

    Uno por periodo que tenga alguna vela con volumen; las de volumen 0 no marcan (Pl-a). Con
    `joins`, los periodos unidos van en un solo perfil (`join_periods`), con sus tramos contados
    desde su apertura. Cada uno con su fila: `row` o, sin ella, la de `row_size` con la apertura de
    su primera vela. Sin `with_value_area`, solo el POC (val y vah valen el POC): basta para los
    perfiles de antes del run, que solo dan su POC desnudo.
    """
    traded = candles[candles.volume > 0]
    if traded.empty:
        return []
    opens = pd.DatetimeIndex(traded.index)
    starts, ends = join_periods(period_start(opens, period), period, joins)
    # Dónde empieza cada periodo en `traded`, y su final: cada perfil va de un borde al siguiente.
    first = np.flatnonzero(np.r_[True, starts[1:] != starts[:-1]])
    bounds = [*first.tolist(), len(traded)]
    prices = {c: traded[c].to_numpy(dtype=np.float64) for c in ("open", "high", "low", "close")}
    low_ticks, high_ticks = ticks(prices["low"]), ticks(prices["high"])
    slot_of = ((opens - starts) // SLOT.delta).to_numpy(dtype=np.int64)
    out = []
    for a, b in pairwise(bounds):
        start = starts[a]
        size = row if row is not None else row_size(prices["open"][a])
        size_ticks = int(ticks(size))
        low = low_ticks[a:b] // size_ticks
        high = high_ticks[a:b] // size_ticks
        base = int(low.min())
        counts = marks_per_row(low - base, high - base)
        if with_value_area:
            p, val, vah = value_area(counts.tolist())
        else:
            p = poc(counts.tolist())
            val = vah = p
        ib = initial_balance(slot_of[a:b], low - base, high - base) if period == "day" else None
        out.append(
            Profile(
                start=start,
                end=ends[start],
                row=size,
                base=base,
                counts=counts,
                slot=slot_of[a:b],
                low=low - base,
                high=high - base,
                open_row=int(ticks(prices["open"][a]) // size_ticks) - base,
                close_row=int(ticks(prices["close"][b - 1]) // size_ticks) - base,
                poc=p,
                val=val,
                vah=vah,
                ib=ib,
            )
        )
    return out


def initial_balance(slot: np.ndarray, low: np.ndarray, high: np.ndarray) -> tuple[int, int] | None:
    """Las filas más baja y más alta de las marcas de los tramos 0 a `IB_SLOTS` - 1, o None.

    Los tramos van en orden. Sin todas esas medias horas no hay IB: uno a medias (un run que acaba
    a las 00:45, o un día que empieza tarde en el catálogo) no lo es.
    """
    if len(slot) < IB_SLOTS or slot[IB_SLOTS - 1] != IB_SLOTS - 1:
        return None
    return int(low[:IB_SLOTS].min()), int(high[:IB_SLOTS].max())


def single_prints(counts: np.ndarray) -> list[tuple[int, int]]:
    """Los tramos seguidos de filas con una sola marca: (primera, última), de abajo arriba."""
    edges = np.flatnonzero(np.diff(np.r_[False, counts == 1, False])).tolist()
    return [(edges[i], edges[i + 1] - 1) for i in range(0, len(edges), 2)]


def tails(
    counts: np.ndarray, min_rows: int = TAIL_ROWS
) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """La cola vendedora (desde la fila más alta) y la compradora (desde la más baja), o None.

    Una cola son los single prints seguidos pegados a ese extremo, si son `min_rows` o más. Si todo
    el perfil son single prints (una sola media hora), no hay colas: no hay de qué colgar.
    """
    return tails_of(single_prints(counts), len(counts), min_rows)


def tails_of(
    runs: list[tuple[int, int]], rows: int, min_rows: int
) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """Las colas de `tails`, de los tramos de single prints `runs` de un perfil de `rows` filas."""
    top = rows - 1
    if not runs or runs[0] == (0, top):
        return None, None
    low, high = runs[0], runs[-1]
    sell = high if high[1] == top and high[1] - high[0] + 1 >= min_rows else None
    buy = low if low[0] == 0 and low[1] - low[0] + 1 >= min_rows else None
    return sell, buy


def marks_per_row(low: np.ndarray, high: np.ndarray) -> np.ndarray:
    """Cuántos tramos marcan cada fila, si el tramo i marca de la fila `low[i]` a `high[i]`.

    Filas desde la 0 hasta la más alta de `high`. Cada tramo suma 1 al empezar y resta 1 tras su
    última fila, y la suma acumulada da la cuenta de cada fila sin recorrerlas una a una.
    """
    diff = np.zeros(int(high.max()) + 2, dtype=np.int64)
    np.add.at(diff, low, 1)
    np.add.at(diff, high + 1, -1)
    return np.cumsum(diff)[:-1]


class WithPoc(Protocol):
    """Lo que pide `first_touches` a un perfil: del TPO (`Profile`) o de volumen (volprofile.py)."""

    @property
    def end(self) -> pd.Timestamp:
        """El cierre de su periodo."""
        ...

    @property
    def row(self) -> float:
        """Su fila, en la moneda de cotización."""
        ...

    @property
    def poc_price(self) -> float:
        """El borde de abajo de la fila de su POC, en precio."""
        ...


def first_touches(
    candles: pd.DataFrame, pocs: Sequence[WithPoc], until: pd.Timestamp
) -> list[pd.Timestamp | None]:
    """La apertura de la primera vela que pisa la fila del POC de cada perfil de `pocs`, o None.

    Pisa la fila la vela que la marcaría (Toque-a: su mecha la toca), de las de `candles` (30m,
    indexadas por apertura, en orden) que abren desde el cierre del perfil hasta `until`, la
    apertura de la última que cuenta. Las de volumen 0 no tocan, como no marcan (Pl-a).
    """
    traded = candles[candles.volume > 0]
    opens = pd.DatetimeIndex(traded.index)
    low = ticks(traded.low.to_numpy())
    high = ticks(traded.high.to_numpy())
    stop = int(opens.searchsorted(until, side="right"))
    out: list[pd.Timestamp | None] = []
    for p in pocs:
        lo = int(ticks(p.poc_price))
        hi = lo + int(ticks(p.row))
        i = int(opens.searchsorted(p.end, side="left"))
        # Casi todos se tocan en un día o dos: se mira poco a poco, sin recorrer toda la historia.
        step = 64
        touched = None
        while i < stop and touched is None:
            j = min(i + step, stop)
            hits = np.flatnonzero((low[i:j] < hi) & (high[i:j] >= lo))
            if hits.size:
                touched = opens[i + int(hits[0])]
            i, step = j, step * 8
        out.append(touched)
    return out


def for_run(
    catalog: ParquetDataCatalog,
    instrument: str,
    period: str,
    row: float | None,
    first: pd.Timestamp,
    last: pd.Timestamp,
    joins: Collection[pd.Timestamp] = (),
    tail_rows: int = TAIL_ROWS,
) -> dict[str, object]:
    """El TPO de un run que va de `first` a `last` (instantes de su curva), listo para el panel.

    Se dibujan enteros los perfiles de los periodos que tocan el run. El primer periodo es el del
    primer instante del run, y su perfil va entero, también lo de antes del run:
    es historia, y así su POC y su VA no dependen de la hora a la que empieza; `first`
    es la apertura de ese periodo. El último puede quedar cortado por el run (`cut`), y a
    cualquiera le pueden faltar tramos de los que cuentan (`missing`: huecos del catálogo o velas
    de volumen 0). Los POC prolongados (`pocs`) son los suyos y los de los perfiles enteros de
    antes del primer periodo que ninguna vela del catálogo había pisado al abrirse ese periodo;
    para cada uno, la apertura de la vela que lo pisa (`touched`), o null si sigue desnudo al
    acabar el run. Si el último instante del run no cae en un borde de 30m, su vela lleva minutos
    de después del run: no cuenta, ni marca ni pisa, y su perfil queda cortado por el run (`cut`),
    no con un tramo que falta: como el de volumen (volprofile.py). Con `joins`, los perfiles del run
    unidos van juntos (`join_periods`), y sus POC prolongados son el del perfil juntado; las colas,
    de `tail_rows` filas o más. Instantes en segundos UTC; filas de cada perfil desde su `base`, la
    fila absoluta de abajo (su precio, base × row).
    """
    first_period = period_start(pd.DatetimeIndex([first]), period)[0]
    # Repetidas, cuentan una vez, como en el de volumen: `joined` no las lista dos veces.
    joins = frozenset(joins)
    # La vela de 30m que abre en el primer instante o lo contiene: un run que empieza a las 00:00
    # no se lleva la de las 23:30, que cierra justo entonces.
    run_first = first.floor(SLOT.freq)
    run_last = chart.bar_open(last, SLOT)
    # La última vela que acaba dentro del run: la que lo contiene, si acaba después, no cuenta.
    counted_last = last.floor(SLOT.freq) - SLOT.delta
    candles = history(catalog, instrument, counted_last)
    in_run = candles[candles.index >= run_first]
    whole = profiles(candles[candles.index >= first_period], period, row, joins=joins)
    before = profiles(candles[candles.index < first_period], period, row, with_value_area=False)
    old_touches = first_touches(candles, before, counted_last)
    # De los de antes, solo los que siguen desnudos al abrir el primer periodo, que se dibuja
    # entero (Pr-a): uno pisado antes del run, pero dentro de ese periodo, se ve llegar a su vela.
    alive = [
        (p, t) for p, t in zip(before, old_touches, strict=True) if t is None or t >= first_period
    ]
    pocs = alive + list(zip(whole, first_touches(candles, whole, counted_last), strict=True))
    run_end = run_last + SLOT.delta
    warnings = []
    if in_run.empty:
        warnings.append(f"the catalog has no 30m candles of {instrument} in this run")
    elif in_run.index[0] > run_first:
        warnings.append(
            f"the catalog has 30m candles of {instrument} from {in_run.index[0]:%Y-%m-%d %H:%M} "
            "UTC: no TPO before"
        )
    return {
        "instrument": instrument,
        "period": period,
        "source": SLOT.name,
        "first": seconds(first_period),
        "end": seconds(run_end),
        "profiles": [profile_json(p, counted_last + SLOT.delta, joins, tail_rows) for p in whole],
        "pocs": {
            "start": [seconds(p.start) for p, _ in pocs],
            "end": [seconds(p.end) for p, _ in pocs],
            "price": [p.poc_price for p, _ in pocs],
            "row": [p.row for p, _ in pocs],
            "touched": [None if t is None else seconds(t) for _, t in pocs],
        },
        "warnings": warnings,
    }


def history(catalog: ParquetDataCatalog, instrument: str, last: pd.Timestamp) -> pd.DataFrame:
    """Todas las velas de 30m de `instrument` en el catálogo, hasta la que abre en `last`.

    Salen de una caché en memoria con todas las del catálogo (`_all_candles`), recortadas aquí.
    """
    candles = _all_candles(catalog, instrument)
    return candles.iloc[: int(candles.index.searchsorted(last, side="right"))]


# Las velas de 30m enteras de cada (catálogo, instrumento), con la firma de sus archivos al leerlas.
# Leer toda la historia de Binance cuesta ~0,3 s por petición; tenerla, unos MB (docs/panel.md).
_cache: dict[tuple[str, str], tuple[tuple[tuple[str, int, int], ...], pd.DataFrame]] = {}
_cache_lock = threading.Lock()


def _all_candles(catalog: ParquetDataCatalog, instrument: str) -> pd.DataFrame:
    """Todas las velas de 30m de `instrument` en `catalog`: de la caché, si no cambiaron.

    La firma es el nombre, el tamaño y el instante de modificación (ns) de cada archivo de
    `data/bar/<las de 30m>/`: recoge un archivo nuevo (cada `--pull` del grabador de
    Hyperliquid) y uno reescrito (una reingesta de Binance), que no cambia el último instante. Se
    lee con el cerrojo puesto, para que dos gráficos que piden a la vez no la lean dos veces.
    """
    bars = str(bar_type(instrument, SLOT))
    key = (str(Path(catalog.path).resolve()), instrument)
    with _cache_lock:
        files = signature(Path(catalog.path) / "data" / "bar" / bars)
        cached = _cache.get(key)
        if cached is not None and cached[0] == files:
            return cached[1]
        candles = _read_candles(catalog, bars)
        _cache[key] = (files, candles)
        return candles


def signature(folder: Path) -> tuple[tuple[str, int, int], ...]:
    """(nombre, tamaño, modificación en ns) de cada archivo de `folder`, en orden; o vacía.

    La firma de las cachés de velas (esta y la de volprofile.py).
    """
    if not folder.is_dir():
        return ()
    stats = [(f.name, f.stat()) for f in folder.iterdir()]
    return tuple(sorted((name, st.st_size, st.st_mtime_ns) for name, st in stats))


def _read_candles(catalog: ParquetDataCatalog, bars: str) -> pd.DataFrame:
    """Las velas de `bars` del catálogo, indexadas por su apertura.

    Como `chart.catalog_candles`, pero sin redondear cada precio a su precisión: aquí solo se
    parten en filas, en enteros de 1/TICKS (`ticks`), y redondear 600.000 números en Python
    duplicaba lo que tarda en leer toda la historia de Binance (0,6 s frente a 0,3).
    """
    found = catalog.bars(bar_types=[bars])
    closes = pd.to_datetime([b.ts_init for b in found], utc=True).as_unit("ns")
    return pd.DataFrame(
        {c: np.array([getattr(b, c).as_double() for b in found], dtype=np.float64) for c in OHLCV},
        index=pd.DatetimeIndex(closes - SLOT.delta, name="open_time"),
    )


def profile_json(
    p: Profile,
    run_end: pd.Timestamp,
    joins: Collection[pd.Timestamp] = (),
    tail_rows: int = TAIL_ROWS,
) -> dict[str, object]:
    """Un perfil del run para el panel: lo de `Profile`, por qué puede no estar completo y más.

    `run_end`: el cierre de la última vela de 30m que cuenta. `cut`: el run acaba antes que su
    periodo, así que sus números también. `missing`: los tramos que le faltan de los que cuentan,
    de su apertura a `run_end` (huecos o volumen 0). `joined`: las uniones de `joins` que caen
    dentro (vacía, un periodo solo). `ib`, `singles` y `tails` (sell, buy), en filas del perfil.
    """
    counted_slots = (min(p.end, run_end) - p.start) // SLOT.delta
    singles = single_prints(p.counts)
    sell, buy = tails_of(singles, len(p.counts), tail_rows)
    return {
        "start": seconds(p.start),
        "end": seconds(p.end),
        "row": p.row,
        "base": p.base,
        "rows": len(p.counts),
        "poc": p.poc,
        "val": p.val,
        "vah": p.vah,
        "open_row": p.open_row,
        "close_row": p.close_row,
        "slots": p.slots,
        "cut": bool(p.end > run_end),
        "missing": int(counted_slots) - len(p.slot),
        "marks": {"slot": p.slot.tolist(), "low": p.low.tolist(), "high": p.high.tolist()},
        "joined": joined_in(p, joins),
        "ib": None if p.ib is None else list(p.ib),
        "singles": [list(r) for r in singles],
        "tails": {
            "sell": None if sell is None else list(sell),
            "buy": None if buy is None else list(buy),
        },
    }


def joined_in(p: WithSpan, joins: Collection[pd.Timestamp]) -> list[int]:
    """Las uniones de `joins` dentro de `p` (tras su apertura, antes de su cierre), en segundos."""
    return sorted(seconds(j) for j in joins if p.start < j < p.end)


def seconds(t: pd.Timestamp) -> int:
    """Un instante en segundos UTC, como los pide el gráfico."""
    return t.value // 10**9
