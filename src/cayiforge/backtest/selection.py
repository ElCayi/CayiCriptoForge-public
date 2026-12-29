"""Cuánto fiarse del Sharpe de la configuración elegida tras probar muchas (Bailey, López de Prado).

- PSR (Probabilistic Sharpe Ratio): probabilidad de que el Sharpe verdadero supere un umbral,
  teniendo en cuenta la longitud de la muestra, la asimetría y la curtosis ("The Sharpe Ratio
  Efficient Frontier", 2012, ec. 8 y 11).
- DSR (Deflated Sharpe Ratio): el PSR con el umbral subido a lo que daría la mejor de N pruebas
  sin ninguna habilidad ("The Deflated Sharpe Ratio", 2014, ec. 1 y 2).

Todo va en la frecuencia de las observaciones, sin anualizar: aquí, rentabilidades diarias (un
Sharpe anual de 2 es un SR de 2/√365). La curtosis es la cruda (3 en una normal), no el exceso, y
los momentos son poblacionales (ddof=0): con ellos el radicando del PSR nunca es negativo.
Las definiciones y por qué, en docs/backtest.md.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from statistics import NormalDist

import numpy as np
import pandas as pd

EULER_GAMMA = 0.5772156649015329
NORMAL = NormalDist()
# Listón para pasar a incubación: el del paper.
DSR_THRESHOLD = 0.95
# Hasta dónde busca `break_n`: más allá, la prueba resiste cualquier N razonable.
BREAK_N_LIMIT = 10**12


@dataclass(frozen=True)
class Moments:
    """Sharpe por observación, número de observaciones, asimetría y curtosis cruda."""

    sr: float
    t: int
    skew: float
    kurtosis: float


def daily_moments(returns: pd.Series | np.ndarray | Sequence[float]) -> Moments | None:
    """Calcula los momentos de una serie de rentabilidades (poblacionales, ddof=0).

    :returns: None con menos de 2 observaciones o volatilidad nula (sin Sharpe definido).
    """
    r = np.asarray(returns, dtype=float)
    r = r[np.isfinite(r)]
    if len(r) < 2:
        return None
    dev = r - r.mean()
    sd = math.sqrt(float(np.mean(dev**2)))
    if sd == 0:
        return None
    return Moments(
        sr=float(r.mean()) / sd,
        t=len(r),
        skew=float(np.mean(dev**3)) / sd**3,
        kurtosis=float(np.mean(dev**4)) / sd**4,
    )


def psr(sr: float, t: int, skew: float, kurtosis: float, sr_star: float = 0.0) -> float | None:
    """Calcula la probabilidad de que el Sharpe verdadero supere `sr_star` (PSR).

    :param sr: Sharpe observado, por observación.
    :param t: número de observaciones.
    :param kurtosis: curtosis cruda (3 en una normal).
    :returns: None con menos de 2 observaciones o si el radicando no es positivo (momentos que
        no salen de una misma muestra).
    """
    radicand = sr_variance_factor(sr, skew, kurtosis)
    if t < 2 or radicand <= 0:
        return None
    return NORMAL.cdf((sr - sr_star) * math.sqrt(t - 1) / math.sqrt(radicand))


def sr_variance_factor(sr: float, skew: float, kurtosis: float) -> float:
    """Calcula 1 − γ3·SR + (γ4−1)/4·SR²: cuánto ensanchan asimetría y curtosis el error del SR.

    Es el radicando del PSR y el factor del MinTRL: con γ3 = 0 y γ4 = 3 (una normal), 1 + SR²/2.
    """
    return 1 - skew * sr + (kurtosis - 1) / 4 * sr**2


def expected_max_sr(n: float, var: float) -> float:
    """Calcula SR0, el Sharpe que se espera de la mejor de `n` pruebas sin habilidad.

    :param n: número de pruebas independientes (≥ 1); con una, SR0 = 0.
    :param var: varianza de los Sharpe de las pruebas, por observación.
    """
    if n < 1:
        raise ValueError(f"n must be at least 1, not {n}")
    if n == 1:
        return 0.0
    return math.sqrt(var) * (
        (1 - EULER_GAMMA) * NORMAL.inv_cdf(1 - 1 / n)
        + EULER_GAMMA * NORMAL.inv_cdf(1 - 1 / (n * math.e))
    )


def dsr(sr: float, t: int, skew: float, kurtosis: float, n: float, var: float) -> float | None:
    """Calcula el Deflated Sharpe Ratio: el PSR contra SR0 de `n` pruebas con varianza `var`."""
    return psr(sr, t, skew, kurtosis, expected_max_sr(n, var))


def break_n(
    sr: float, t: int, skew: float, kurtosis: float, var: float, threshold: float = DSR_THRESHOLD
) -> int | None:
    """Busca el mayor número de pruebas con el que el DSR seguiría llegando a `threshold`.

    :returns: 0 si no llega ni con una prueba; None si llega con cualquier N (con varianza nula,
        SR0 es siempre 0), o con más de BREAK_N_LIMIT.
    """

    def passes(n: int) -> bool:
        value = dsr(sr, t, skew, kurtosis, n, var)
        return value is not None and value >= threshold

    if not passes(1):
        return 0
    if passes(BREAK_N_LIMIT):
        return None
    # SR0 crece con N, así que el DSR baja: bisección entre uno que pasa y otro que no.
    good, bad = 1, BREAK_N_LIMIT
    while bad - good > 1:
        mid = (good + bad) // 2
        good, bad = (mid, bad) if passes(mid) else (good, mid)
    return good


def min_track_record(
    sr: float, skew: float, kurtosis: float, sr_star: float, prob: float = DSR_THRESHOLD
) -> float | None:
    """Calcula cuántas observaciones harían falta para que el PSR contra `sr_star` llegue a `prob`.

    Es el MinTRL (2012, ec. 13), con los mismos momentos.

    :returns: None si el Sharpe no supera `sr_star`: ninguna muestra bastaría.
    """
    if sr <= sr_star:
        return None
    factor = sr_variance_factor(sr, skew, kurtosis)
    return 1 + factor * (NORMAL.inv_cdf(prob) / (sr - sr_star)) ** 2


def effective_n(returns: pd.DataFrame) -> float | None:
    """Estima el número de pruebas independientes por su correlación media (2014, ec. 9).

    N^ = ρ + (1 − ρ)·M, con M columnas (una por prueba) y ρ la correlación media entre ellas, en
    las fechas que tienen todas.

    :returns: None si no se puede calcular o el paper lo da por mal condicionado: menos de dos
        pruebas, alguna sin volatilidad, o menos fechas comunes que M·(M − 1)/2.
    """
    common = returns.dropna()
    m, t = common.shape[1], common.shape[0]
    if m < 2 or t < m * (m - 1) / 2:
        return None
    corr = common.corr().to_numpy()
    off = corr[~np.eye(m, dtype=bool)]
    if not np.isfinite(off).all():
        return None
    rho = float(off.mean())
    return rho + (1 - rho) * m
