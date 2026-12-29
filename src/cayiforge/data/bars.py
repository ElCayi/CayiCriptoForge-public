"""Convierte velas en barras de Nautilus: el único sitio donde se decide la hora de una barra.

Todas las fuentes (Binance, Hyperliquid) entregan las velas marcadas con su hora de *apertura*.
Nautilus espera cada barra a su *cierre*: una estrategia no debe ver una barra antes de que
termine. Por eso `candles_to_bars` marca ts_event = ts_init = apertura + intervalo, y ningún otro
código desplaza horas.
"""

from dataclasses import dataclass

import pandas as pd
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument

OHLCV = ["open", "high", "low", "close", "volume"]


class MissingBars(ValueError):
    """Faltan en el catálogo las barras previas que una estrategia lee antes de empezar.

    La lanza una estrategia al resolver sus parámetros con las barras de antes de su inicio (el
    rango de un grid, con sus `range_days`): siempre de antes de `start`, nunca de su rango.
    Una estrategia no puede importar el runner, y el runner la lanza como su `MissingData`, con
    `before_start` (`runner.resolve_strategy`): es falta de datos, y esperar no la arregla.
    """


@dataclass(frozen=True)
class Interval:
    """Un intervalo de vela con sus nombres en cada sistema."""

    name: str  # como lo llaman Hyperliquid y Binance: "1m", "1h"...
    step: int
    aggregation: str  # nombre del BarAggregation de Nautilus
    freq: str  # alias de pandas, para agregar

    @property
    def delta(self) -> pd.Timedelta:
        """Duración del intervalo."""
        return pd.Timedelta(self.freq)


INTERVALS = {
    i.name: i
    for i in [
        Interval("1m", 1, "MINUTE", "1min"),
        Interval("5m", 5, "MINUTE", "5min"),
        Interval("15m", 15, "MINUTE", "15min"),
        Interval("30m", 30, "MINUTE", "30min"),
        Interval("1h", 1, "HOUR", "1h"),
        Interval("4h", 4, "HOUR", "4h"),
        Interval("1d", 1, "DAY", "1D"),
    ]
}


def bar_type(instrument: Instrument | InstrumentId | str, interval: Interval) -> BarType:
    """Tipo de barra de Nautilus para `instrument` e `interval`, agregada fuera (EXTERNAL).

    `instrument` puede ser el instrumento o solo su id (p. ej. el de la config, antes de cargarlo).
    """
    instrument_id = instrument.id if isinstance(instrument, Instrument) else instrument
    return BarType.from_str(f"{instrument_id}-{interval.step}-{interval.aggregation}-LAST-EXTERNAL")


def candles_to_bars(candles: pd.DataFrame, instrument: Instrument, interval: Interval) -> list[Bar]:
    """Convierte velas en barras marcadas a su cierre.

    :param candles: columnas OHLCV indexadas por hora de apertura (UTC).
    """
    candles = candles.sort_index()
    close_ns = (candles.index.as_unit("ns") + interval.delta).asi8.astype("uint64")
    # copy=True: la parte en Cython necesita arrays escribibles y pandas da vistas de solo lectura.
    cols = [candles[c].to_numpy(dtype="float64", copy=True) for c in OHLCV]
    return Bar.from_raw_arrays_to_list(
        bar_type(instrument, interval),
        instrument.price_precision,
        instrument.size_precision,
        *cols,
        close_ns,
        close_ns.copy(),  # ts_init = ts_event: la barra se conoce al cerrar, no antes
    )


def resample(candles_1m: pd.DataFrame, interval: Interval) -> pd.DataFrame:
    """Agrega velas de 1m (indexadas por apertura) en velas de `interval`, con la misma convención.

    Se descartan los tramos sin ninguna vela de 1m. Los que tienen algún minuto suelto se quedan,
    construidos con lo que hay. El primer y el último tramo se descartan si se salen de los datos
    de 1m (el mercado abrió, o los datos acaban, a mitad de ellos).
    """
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    out = candles_1m[OHLCV].resample(interval.freq, label="left", closed="left").agg(agg)
    out = out.dropna(subset=["open"])
    data_start, data_end = candles_1m.index[0], candles_1m.index[-1] + pd.Timedelta("1min")
    opens = pd.DatetimeIndex(out.index)
    return out[(opens >= data_start) & (opens + interval.delta <= data_end)]


def gaps(timestamps: pd.DatetimeIndex, interval: Interval) -> pd.Series:
    """Separación entre barras consecutivas allí donde supera el intervalo (barras que faltan)."""
    diffs = pd.Series(timestamps, index=timestamps).diff()
    return diffs[diffs > interval.delta]
