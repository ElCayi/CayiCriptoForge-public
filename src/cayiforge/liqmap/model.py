"""El modelo del mapa de liquidaciones (≈ model): interés abierto nuevo → niveles → borrado.

Es una estimación, como la de Coinglass, no las órdenes de nadie. Cada 5 min:

1. **Interés abierto nuevo.** Si el interés abierto (OI) sube ΔOI, se abren a la vez un largo y
   un corto de tamaño ΔOI (cada contrato tiene los dos lados: el OI cuenta uno). Entran al precio
   medio del mark en esos 5 min.
2. **Reparto en apalancamientos supuestos** (`Params.leverages` y `weights`): cada parte liquida
   a su precio de liquidación en margen isolated, con el margen de mantenimiento `mmr`.
3. **Niveles** en franjas de precio de ancho relativo `bucket` (rejilla logarítmica fija, que no
   depende de los datos).
4. **Borrado.** Un nivel de largos desaparece cuando el mínimo del mark de 1m llega al centro de
   su franja; uno de cortos, cuando llega el máximo. Binance liquida con el mark.
5. **Cierres.** Si el OI baja, todos los niveles vivos bajan en la misma proporción que el OI.

Sin mirar el futuro: el estado del mapa en el instante T usa solo datos con sello ≤ T − `delay`
(5 min por defecto, pesimista; el sello de los `metrics` es el instante de su foto, que
`sources.align_stamps` fija porque Binance no siempre lo pone igual, y el de una vela de 1m, su
cierre). `tests/test_liqmap_model.py` comprueba que borrar o cambiar el futuro no
cambia el mapa del presente.

Lo que no sabe: el reparto real entre largos y cortos (aquí, simétrico), los apalancamientos
reales (aquí, supuestos), las posiciones abiertas antes de su primer dato y lo que pasa dentro de
un hueco de los `metrics` (un ΔOI positivo a través de un hueco no crea niveles: no se sabe a
qué precio se abrió; uno negativo sí reduce).
"""

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

STEP = pd.Timedelta("5min")
P0 = 1000.0  # precio del borde inferior de la franja 0; BTC nunca ha cotizado tan bajo en perpetuos
N_BUCKETS = 2800  # con franjas del 0,25 %, hasta ~1 100 000


@dataclass(frozen=True)
class Params:
    """Los supuestos del modelo, con sus valores de fábrica.

    - `leverages` y `weights`: 10x, 25x, 50x y 100x, a partes iguales. Son los tramos que usan
      Coinglass, Hyblock y los scripts abiertos de TradingView; nadie publica los pesos, y a
      partes iguales es el supuesto más simple. La foto de Hyperliquid (docs/liquidaciones.md)
      sugiere apalancamientos reales mucho menores.
    - `mmr`: margen de mantenimiento del primer tramo de BTCUSDT y BTCUSD_PERP en Binance, 0,4 %.
    - `bucket`: ancho relativo de cada franja de precio, 0,25 %.
    - `delay`: cada dato cuenta este tiempo después de su sello (5 min, pesimista).
    - `inverse`: contrato inverso (BTCUSD_PERP, margen en BTC), con su fórmula de liquidación.
    """

    leverages: tuple[float, ...] = (10.0, 25.0, 50.0, 100.0)
    weights: tuple[float, ...] = (0.25, 0.25, 0.25, 0.25)
    mmr: float = 0.004
    bucket: float = 0.0025
    delay: pd.Timedelta = pd.Timedelta("5min")
    inverse: bool = False

    def __post_init__(self) -> None:
        """Comprueba que los supuestos tienen sentido."""
        if len(self.leverages) != len(self.weights) or not math.isclose(sum(self.weights), 1):
            raise ValueError("leverages and weights must pair up, and the weights add up to 1")
        if min(self.leverages) <= 1 or not 0 <= self.mmr < 1 / max(self.leverages):
            raise ValueError("each leverage must be > 1 and mmr below its initial margin")
        if self.delay < pd.Timedelta(0) or self.delay % STEP != pd.Timedelta(0):
            raise ValueError("delay must be a non-negative multiple of 5 min")


def liquidation_prices(entry: np.ndarray, p: Params) -> tuple[np.ndarray, np.ndarray]:
    """Precios de liquidación de largos y cortos abiertos a `entry`, uno por apalancamiento.

    Margen isolated, sin comisiones: lineal (USDⓈ-M), largo `e·(1 − 1/L)/(1 − mmr)` y corto
    `e·(1 + 1/L)/(1 + mmr)`; inverso (COIN-M), largo `e·(1 + mmr)/(1 + 1/L)` y corto
    `e·(1 − mmr)/(1 − 1/L)`. Salen de igualar margen más PnL al mantenimiento.

    :returns: dos matrices (len(entry), len(leverages)).
    """
    lev = np.asarray(p.leverages)[None, :]
    e = np.asarray(entry, dtype=float)[:, None]
    if p.inverse:
        return e * (1 + p.mmr) / (1 + 1 / lev), e * (1 - p.mmr) / (1 - 1 / lev)
    return e * (1 - 1 / lev) / (1 - p.mmr), e * (1 + 1 / lev) / (1 + p.mmr)


def bucket_of(price: np.ndarray | float, p: Params) -> np.ndarray:
    """La franja de cada precio en la rejilla logarítmica fija."""
    return np.floor(np.log(np.asarray(price, dtype=float) / P0) / math.log1p(p.bucket)).astype(
        np.int64
    )


def centers(p: Params) -> np.ndarray:
    """El precio del centro de cada franja."""
    return P0 * (1 + p.bucket) ** (np.arange(N_BUCKETS) + 0.5)


def steps(metrics: pd.DataFrame, mark: pd.DataFrame) -> pd.DataFrame:
    """Prepara los pasos de 5 min del modelo, con el sello de datos de cada uno (su final).

    Cada paso `s` reúne las velas del mark abiertas en [s − 5 min, s) (cerradas a más tardar en
    `s`): su mínimo, su máximo y el precio de entrada, la media de sus (h + l + c)/3; y el OI de
    la fila de `metrics` con sello `s`, si la hay.

    :param metrics: `oi` indexado por `time`, el instante de cada foto (`sources.load_metrics`).
    :param mark: velas de 1m del mark, `high`, `low` y `close`, indexadas por su apertura.
    """
    start = metrics.index[0]
    opens = pd.DatetimeIndex(mark.index)
    end = max(metrics.index[-1], opens[-1] + pd.Timedelta("1min"))
    grid = pd.date_range(start, end.ceil(STEP), freq=STEP, name="time")
    slot = (opens + pd.Timedelta("1min")).ceil(STEP)  # el paso en que cierra cada vela
    typical = (mark.high + mark.low + mark.close) / 3
    agg = pd.DataFrame(
        {"low": mark.low, "high": mark.high, "entry": typical}, index=mark.index
    ).groupby(slot)
    out = pd.DataFrame(
        {
            "low": agg.low.min(),
            "high": agg.high.max(),
            "entry": agg.entry.mean(),
        }
    ).reindex(grid)
    out["oi"] = metrics.oi.reindex(grid)
    return out


def simulate(
    metrics: pd.DataFrame, mark: pd.DataFrame, at: pd.DatetimeIndex, p: Params | None = None
) -> tuple[np.ndarray, np.ndarray]:
    """Calcula el mapa (largos y cortos vivos por franja) en cada instante de `at`.

    Función pura: no lee ni escribe nada. El mapa en T es el estado tras el último paso con
    sello ≤ T − `p.delay`; antes del primer paso, vacío.

    :param at: instantes pedidos, en orden.
    :returns: dos matrices (len(at), N_BUCKETS) con la masa viva de largos y de cortos, en las
        unidades del OI (BTC en BTCUSDT, contratos de 100 USD en BTCUSD_PERP).
    """
    if not at.is_monotonic_increasing:
        raise ValueError("`at` must be in order")
    p = p or Params()
    st = steps(metrics, mark)
    c = centers(p)
    # Primera franja cuyo centro alcanza el mínimo (se borran de ahí hacia arriba los largos) y
    # última cuyo centro alcanza el máximo (de ahí hacia abajo, los cortos).
    erase_long = np.searchsorted(c, st.low.to_numpy(), side="left")
    erase_short = np.searchsorted(c, st.high.to_numpy(), side="right")
    has_low = st.low.notna().to_numpy()
    entry = st.entry.to_numpy()
    liq_long, liq_short = liquidation_prices(np.where(np.isnan(entry), P0 * 2, entry), p)
    b_long, b_short = bucket_of(liq_long, p), bucket_of(liq_short, p)
    if (b_long[~np.isnan(entry)] < 0).any() or (b_short[~np.isnan(entry)] >= N_BUCKETS).any():
        raise ValueError("a liquidation price falls off the bucket grid")
    weights = np.asarray(p.weights)
    oi = st.oi.to_numpy()
    step_times = pd.DatetimeIndex(st.index) + p.delay  # cuándo se conoce cada paso
    take = np.searchsorted(step_times.as_unit("ns").asi8, at.as_unit("ns").asi8, side="right") - 1

    longs, shorts = np.zeros(N_BUCKETS), np.zeros(N_BUCKETS)
    # La masa real es la guardada por `scale`: así un cierre es una multiplicación, no N.
    scale = 1.0
    out_long, out_short = np.zeros((len(at), N_BUCKETS)), np.zeros((len(at), N_BUCKETS))
    q = 0
    while q < len(at) and take[q] < 0:
        q += 1
    last_oi = math.nan
    for k in range(len(st)):
        if has_low[k]:
            longs[erase_long[k] :] = 0.0
            shorts[: erase_short[k]] = 0.0
        if not math.isnan(oi[k]):
            delta = oi[k] - last_oi
            if delta < 0:
                scale *= oi[k] / last_oi
                if scale < 1e-100:
                    longs *= scale
                    shorts *= scale
                    scale = 1.0
            elif delta > 0 and not math.isnan(entry[k]) and k > 0 and not math.isnan(oi[k - 1]):
                add = delta * weights / scale
                np.add.at(longs, b_long[k], add)
                np.add.at(shorts, b_short[k], add)
            last_oi = oi[k]
        while q < len(at) and take[q] == k:
            out_long[q], out_short[q] = longs * scale, shorts * scale
            q += 1
    return out_long, out_short
