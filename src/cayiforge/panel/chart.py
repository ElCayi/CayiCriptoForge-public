"""Pone velas, curva de equity y fills de un run en el mismo eje de tiempo del gráfico.

Convención, la única que ve la interfaz: cada vela se marca con su hora de apertura, como en
Binance o TradingView, aunque el catálogo la guarde con la de cierre (cayiforge.data.bars). Un
instante T (un fill, un punto de la curva) pertenece a la vela que lo contiene en (apertura,
cierre]: lo que ocurre justo al cierre es de la vela que acaba, igual que en el simulador. Cada
columna de la curva de equity se da en cada vela con su último valor conocido al cierre de esa
vela, así que precio y curva comparten exactamente los mismos instantes. Salvo las de `WORST`,
que ya son lo peor desde la fila anterior: esas dan lo peor de la vela o, si es más fina que las
filas, lo peor del tramo que la contiene.

Además de los intervalos del catálogo, la semana (`WEEK`), que solo existe aquí: se agrega al vuelo
con las velas de 1d, sin tocar el catálogo ni el simulador.

Y qué minutos del 1m no se grabaron sino que se reconstruyeron con trades de otra fuente
(`reconstructed_minutes`, de cayiforge.data.reconstruct).
"""

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path

import pandas as pd
from nautilus_trader.model.data import Bar
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.data import ledger, reconstruct
from cayiforge.data.bars import INTERVALS, OHLCV, Interval, bar_type
from cayiforge.data.chd import MINUTE

# Columnas de la curva que guardan lo peor desde la fila anterior (la distancia a la liquidación
# al peor precio): en una vela con varias filas vale su mínimo, no el de la última, o se perdería
# el roce que la columna existe para enseñar.
WORST = {"liq_distance_worst"}

# La moneda de los precios si el catálogo no tiene la definición del instrumento: un nombre
# genérico, nunca "$", que con BTCUSDT sería falso.
NO_QUOTE = "quote"

DAY = INTERVALS["1d"]
# La semana abre el lunes a las 00:00 UTC, como en Binance y TradingView (decisión de Cayi,
# nov-2026). En UTC dura siempre 7 días, así que es un intervalo fijo más, pero contado desde un
# lunes: floor cuenta desde la época (1970-01-01), que cayó en jueves, y el primer lunes es el 5.
WEEK = Interval("1w", 1, "WEEK", "7D")
WEEK_ORIGIN = pd.Timedelta(4, "D")  # de la época a ese primer lunes
# Los marcos que sirve el panel: los del catálogo y la semana.
TIMEFRAMES = {**INTERVALS, WEEK.name: WEEK}
# Velas previas al run con que la interfaz calienta sus indicadores (docs/panel.md): con 1000,
# una EMA 300, la más larga que admite, llega al run con su semilla al 1 %.
WARMUP = 1000


def quote_currency(catalog: ParquetDataCatalog, instrument: str) -> str:
    """Busca la moneda de cotización de `instrument` en su definición del catálogo.

    "USDT", "USDC" o "USD": en ella van sus precios, y la fila del TPO y del perfil de volumen.
    Sin su definición, NO_QUOTE.
    """
    found = catalog.instruments(instrument_ids=[instrument])
    return found[0].quote_currency.code if found else NO_QUOTE


def bar_open[T: (pd.Timestamp, pd.DatetimeIndex)](ts: T, interval: Interval) -> T:
    """Apertura de la vela de `interval` que contiene cada instante en (apertura, cierre].

    Las de `WEEK` abren en lunes; las demás, en múltiplos de su duración desde la época.
    """
    origin = WEEK_ORIGIN if interval == WEEK else pd.Timedelta(0)
    return (ts - pd.Timedelta(1, "ns") - origin).floor(interval.freq) + origin


def candle_opens(first: pd.Timestamp, last: pd.Timestamp, interval: Interval) -> pd.DatetimeIndex:
    """Aperturas de las velas de `interval` que contienen los instantes de `first` a `last`."""
    return pd.date_range(bar_open(first, interval), bar_open(last, interval), freq=interval.freq)


def candles(
    catalog: ParquetDataCatalog,
    instrument: str,
    interval: Interval,
    opens: pd.DatetimeIndex,
) -> pd.DataFrame:
    """Lee del catálogo las velas de `interval` que abren de `opens[0]` a `opens[-1]`.

    Las de `WEEK`, agregando las de 1d (`weekly`), llevan además la columna `days`.

    :returns: columnas OHLCV indexadas por apertura (UTC), solo las que tenga el catálogo.
    """
    if interval != WEEK:
        return catalog_candles(catalog, instrument, interval, opens[0], opens[-1])
    last_day = opens[-1] + WEEK.delta - DAY.delta
    days = catalog_candles(catalog, instrument, DAY, opens[0], last_day)
    # Lo que abarca la serie de 1d entera (de los nombres de sus archivos, sin leerla): a una
    # semana sin su lunes o sin su domingo solo se la toma por cortada si el catálogo empieza o
    # acaba ahí, no si le faltan esos días por un hueco.
    identifier = str(bar_type(instrument, DAY))
    first_close = catalog.query_first_timestamp(Bar, identifier)
    last_close = catalog.query_last_timestamp(Bar, identifier)
    if first_close is None or last_close is None:
        return days
    return weekly(days, start=first_close - DAY.delta, end=last_close)


def warmup(
    catalog: ParquetDataCatalog, instrument: str, interval: Interval, first: pd.Timestamp
) -> pd.DataFrame:
    """Lee las velas de `interval` de las `WARMUP` que abren justo antes de `first`.

    Las que tenga el catálogo en ese tramo: menos si empieza más tarde o le falta alguna.

    :returns: lo mismo que `candles`.
    """
    before = pd.DatetimeIndex([first - WARMUP * interval.delta, first - interval.delta])
    return candles(catalog, instrument, interval, before)


def reconstructed_minutes(
    catalog: Path, instrument: str, first: pd.Timestamp, last: pd.Timestamp, started: pd.Timestamp
) -> list[list[int]]:
    """Los minutos de 1m de `instrument` reconstruidos y no revocados del tramo de `first` a `last`.

    Los lee del registro de reconstruct.py, que está junto al catálogo, en
    `<catalog>/../raw/hyperliquid` (como `data/catalog` y `data/raw`). Sin registro, o si no hay
    ninguno de ese instrumento, nada. `first` y `last` son instantes del run (los de su curva de
    equity), y se toman sus velas de 1m, no las del marco del gráfico: una vela mayor puede
    empezar antes del run o acabar después, y lo reconstruido de ahí el run no lo ejecutó. Qué
    hacer con estos minutos en otros marcos lo decide la interfaz. Del registro, solo lo anotado
    hasta `started`, cuando se lanzó el run: lo rellenado o revocado después no lo vio.

    :returns: tramos seguidos `[primera, última]` de aperturas de 1m, en ms UTC (como `filled` en
        el registro).
    """
    archive = catalog.parent / "raw" / "hyperliquid"
    found = reconstruct.reconstructed(
        archive, str(bar_type(instrument, INTERVALS["1m"])), until=started
    )
    start, end = (bar_open(t, INTERVALS["1m"]).value // 1_000_000 for t in (first, last))
    return ledger.ranges((m for m in found if start <= m <= end), MINUTE)


def catalog_candles(
    catalog: ParquetDataCatalog,
    instrument: str,
    interval: Interval,
    first: pd.Timestamp,
    last: pd.Timestamp,
) -> pd.DataFrame:
    """Lee del catálogo las velas de `interval` que abren de `first` a `last`.

    Solo intervalos del catálogo (no `WEEK`); devuelve lo mismo que `candles` con ellos, sin `days`.
    """
    start = first + interval.delta  # el catálogo marca cada vela con su cierre
    end = last + interval.delta
    bars = catalog.bars(bar_types=[str(bar_type(instrument, interval))], start=start, end=end)
    bars = [b for b in bars if start.value <= b.ts_init <= end.value]
    closes = pd.to_datetime([b.ts_init for b in bars], utc=True).as_unit("ns")
    # as_double() divide el punto fijo de Nautilus y deja ruido de coma flotante
    # (58998.899999999994), y la interfaz copia estos números tal cual: se redondean a su
    # precisión, que da el mismo float que pasar por Decimal y es más rápido.
    columns = {c: [getattr(b, c) for b in bars] for c in OHLCV}
    return pd.DataFrame(
        {c: [round(x.as_double(), x.precision) for x in xs] for c, xs in columns.items()},
        index=pd.DatetimeIndex(closes - interval.delta, name="open_time"),
        columns=OHLCV,
    )


def weekly(
    days: pd.DataFrame, start: pd.Timestamp | None = None, end: pd.Timestamp | None = None
) -> pd.DataFrame:
    """Agrega velas de 1d (indexadas por apertura) en semanas de lunes a lunes.

    Como `resample` en la ingesta: la semana a la que le falta algún día se construye con los que
    hay, y se descartan las que se salen de los datos, de `start` (la apertura del primer día) a
    `end` (el cierre del último), que por defecto son los de `days`: los datos empiezan o acaban
    a mitad de ellas. Igual que en 1d, la vela es la de la semana entera aunque el run solo cubra
    una parte.

    :returns: OHLCV y `days`, cuántas velas de 1d tiene cada semana (7 si no le falta ninguna).
    """
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": exact_sum}
    days = days.sort_index()
    week_of_day = bar_open(pd.DatetimeIndex(days.index) + DAY.delta, WEEK)
    by_week = days.groupby(week_of_day.rename("open_time"))
    weeks = by_week.agg(agg).assign(days=by_week.size())
    if days.empty:
        return weeks
    opens = pd.DatetimeIndex(weeks.index)
    data = pd.DatetimeIndex(days.index)
    data_start = data[0] if start is None else start
    data_end = data[-1] + DAY.delta if end is None else end
    return weeks[(opens >= data_start) & (opens + WEEK.delta <= data_end)]


def exact_sum(values: Iterable[float]) -> float:
    """Suma sin ruido de coma flotante (12309.319 + 0.1 da 12309.419, no 12309.419000000002).

    Cada valor ya viene redondeado a su precisión: su str es ese decimal, que se suma exacto (repr
    no vale: el de un np.float64 es "np.float64(0.1)").
    """
    return float(sum((Decimal(str(v)) for v in values), Decimal(0)))


def without_flat_avg_px(equity: pd.DataFrame) -> pd.DataFrame:
    """Deja nulo `avg_px` en las filas de la curva sin posición (`position` 0).

    El simulador guarda ahí un 0 (también en la fila de la liquidación), y pintado sería una línea
    que se desploma a 0 $ cada vez que la cuenta queda plana: sin posición no hay precio de
    entrada. `liq_price` no se toca: un nulo con posición abierta dice que ningún precio positivo
    la liquida, y es un dato. Sin alguna de las dos columnas, la curva tal cual.
    """
    if "avg_px" not in equity.columns or "position" not in equity.columns:
        return equity
    return equity.assign(avg_px=equity.avg_px.where(equity.position != 0))


def series_at_candles(
    equity: pd.DataFrame, opens: pd.DatetimeIndex, interval: Interval
) -> pd.DataFrame:
    """Da a cada vela el último valor de cada columna de `equity` (con columna `ts`) a su cierre.

    Las de `WORST`, el mínimo de las filas de la vela (nulo si todas lo son: sin posición, la línea
    se corta). Una vela sin filas, más fina que ellas, toma la siguiente: la de su tramo, que la
    contiene; la anterior sería lo peor del tramo que ya acabó. Antes del primer punto de la
    curva, nulos. Una fila por vela, en el orden de `opens`.
    """
    closes = pd.DataFrame({"close": (opens + interval.delta).as_unit("ns")})
    curve = equity.assign(ts=equity.ts.dt.as_unit("ns")).sort_values("ts")
    merged = pd.merge_asof(closes, curve, left_on="close", right_on="ts", direction="backward")
    worst_columns = sorted(WORST & set(curve.columns))
    ahead = pd.merge_asof(
        closes, curve[["ts", *worst_columns]], left_on="close", right_on="ts", direction="forward"
    )
    candle = bar_open(pd.DatetimeIndex(curve.ts), interval)
    for column in worst_columns:
        worst = curve[column].groupby(candle).min()  # salta los NaN; todos NaN da NaN
        inside = opens.isin(worst.index)
        merged[column] = ahead[column]
        merged.loc[inside, column] = worst.reindex(opens[inside]).to_numpy()
    return merged.drop(columns=["close", "ts"])


def reconstructed_candles(
    tf: str, times: Sequence[int], minutes: Mapping[str, Sequence[int]], execution_bar: str | None
) -> list[int]:
    """Elige las velas que el panel marca como reconstruidas, por su apertura en segundos UTC.

    La regla de `reconstructedCandles` (`web/src/shown.ts`), que la prueba compara con ella: de las
    velas de `tf` que abren en `times` (en orden), en 1m, las de un minuto de `minutes` (los
    tramos `start`/`end` de `reconstructed` en /chart, en segundos); en 5m y mayores, las que
    contienen alguno, pero solo si el run ejecuta en 1m (`execution_bar`), porque entonces su equity
    y sus fills en ese tramo salen de esos minutos. Si no, ninguna: la vela de 5m o mayor es la
    oficial de su propia serie del catálogo.
    """
    if tf != "1m" and execution_bar != "1m":
        return []
    # Desde la apertura de una vela, la de su último minuto.
    last = int(TIMEFRAMES[tf].delta.total_seconds()) - 60
    starts, ends = minutes["start"], minutes["end"]
    out: list[int] = []
    k = 0
    for time in times:
        while k < len(ends) and ends[k] < time:
            k += 1
        if k == len(ends):
            break
        if starts[k] <= time + last:
            out.append(time)
    return out
