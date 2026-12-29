"""Métricas de una ejecución a partir de la curva de equity y las operaciones.

Todas las rentabilidades son sobre la equity, nunca sobre el nocional. Sharpe, Sortino, CAGR,
drawdown máximo y tasa de acierto son estadísticas de Nautilus, con las fórmulas estándar. Su
propio analizador les pasa rentabilidades del *balance* de la cuenta, que ignora las posiciones
abiertas; aquí reciben en cambio la equity valorada a mercado. Profit factor y expectancy se
calculan aquí: el ProfitFactor de Nautilus solo acepta rentabilidades, y su Expectancy deja fuera
las operaciones a cero. Definiciones en docs/backtest.md.
"""

import math
from typing import Protocol

import numpy as np
import pandas as pd
from nautilus_trader.core import nautilus_pyo3 as nt

from cayiforge.backtest import selection

DAYS_PER_YEAR = 365  # cripto cotiza todos los días


class ReturnsStatistic(Protocol):
    """Estadística de Nautilus sobre rentabilidades (Sharpe, CAGR…).

    Un Protocol porque las estadísticas de Nautilus no comparten una clase base que anotar: vale
    cualquiera que tenga el método. Lo mismo `PnlStatistic`.
    """

    def calculate_from_returns(self, returns: dict[int, float]) -> float | None:
        """Calcula la estadística sobre {timestamp_ns: rentabilidad}."""


class PnlStatistic(Protocol):
    """Estadística de Nautilus sobre los PnL realizados (tasa de acierto…)."""

    def calculate_from_realized_pnls(self, realized_pnls: list[float]) -> float | None:
        """Calcula la estadística sobre los PnL de las operaciones cerradas."""


def compute(
    equity: pd.DataFrame,
    trades: pd.DataFrame,
    funding: pd.DataFrame,
    capital: float,
    leverage: float,
    liquidation: dict | None,
) -> dict:
    """Calcula todas las métricas de una ejecución como un dict plano, apto para JSON.

    Las tablas son las de `runner.Result`; `liquidation` es None si no hubo liquidación.
    """
    curve = pd.Series(equity.equity.to_numpy(), index=pd.to_datetime(equity.ts, utc=True))
    # Sin operaciones, la tabla llega sin filas y con columnas de tipo object: una Series así no
    # sirve de máscara (pandas la toma por una lista de columnas y devuelve una tabla sin ninguna).
    closed = trades[trades.closed.astype(bool)]
    pnls = closed.net_pnl.tolist()
    end_equity = float(curve.iloc[-1])
    commissions = float(trades.commissions.sum())
    slippage = float(trades.slippage.sum())
    funding_total = float(funding.payment.sum())
    exposure = equity.exposure.abs()
    in_market = equity.position != 0
    # Cada muestra vale hasta la siguiente: se pondera por tiempo para que los huecos de datos
    # cuenten lo que duran.
    held = (equity.ts.shift(-1) - equity.ts).dt.total_seconds().fillna(0.0)
    daily = daily_returns(curve, capital)

    return {
        "start": curve.index[0].isoformat(),
        "end": curve.index[-1].isoformat(),
        "days": round((curve.index[-1] - curve.index[0]) / pd.Timedelta("1D"), 2),
        "capital": capital,
        "leverage": leverage,
        "equity_end": end_equity,
        "net_pnl": end_equity - capital,
        "total_return": end_equity / capital - 1,
        "cagr": stat(nt.CAGR(DAYS_PER_YEAR), daily),
        "max_drawdown": max_drawdown(curve, capital),
        "sharpe": stat(nt.SharpeRatio(DAYS_PER_YEAR), daily),
        "sortino": stat(nt.SortinoRatio(DAYS_PER_YEAR), daily),
        **daily_stats(daily),
        **underwater(curve, capital, held),
        "trades": len(closed),
        "win_rate": pnl_stat(nt.WinRate(), pnls),
        "profit_factor": profit_factor(pnls),
        "expectancy": float(np.mean(pnls)) if pnls else None,
        "expectancy_return": float(closed.net_return.mean()) if len(closed) else None,
        "trading_pnl": end_equity - capital + commissions + slippage - funding_total,
        "commissions": commissions,
        "slippage_paid": slippage,
        "funding": funding_total,
        "funding_proxy": float(funding.payment[funding.proxy].sum()),
        # Parte del tiempo cubierto por funding que se pagó con el proxy (Binance paga cada 8 h y
        # Hyperliquid cada hora, así que contar pagos no serviría).
        "funding_proxy_share": mean(funding.proxy.to_numpy(), funding.hours.to_numpy()),
        "time_in_market": mean(in_market, held),
        "exposure_max": float(exposure.max()),
        "exposure_mean": mean(exposure, held),
        "exposure_mean_in_market": mean(exposure[in_market], held[in_market]),
        # Lo más cerca que estuvo la liquidación, en fracción del precio, al peor precio de cada
        # barra de ejecución. Sustituye a `liquidation_distance_min` (al cierre de cada muestra),
        # que solo traen los runs antiguos.
        "liquidation_distance_worst": clean(float(equity.liq_distance_worst.min()))
        if equity.liq_distance_worst.notna().any()
        else None,
        "liquidated": liquidation is not None,
        "liquidation_ts": iso(liquidation["ts"]) if liquidation else None,
        "liquidation_price": liquidation["price"] if liquidation else None,
        "liquidation_backstop": liquidation["backstop"] if liquidation else None,
    }


def daily_stats(daily: pd.Series) -> dict:
    """Calcula el PSR contra 0, la asimetría y la curtosis de las rentabilidades diarias.

    También cuántos días entran. Sin Sharpe definido (menos de dos días o sin volatilidad), los
    tres primeros son None.
    """
    m = selection.daily_moments(daily)
    return {
        "psr": selection.psr(m.sr, m.t, m.skew, m.kurtosis) if m else None,
        "daily_obs": int(np.isfinite(daily).sum()),
        "daily_skew": m.skew if m else None,
        "daily_kurtosis": m.kurtosis if m else None,
    }


def mean(values: pd.Series | np.ndarray, weights: pd.Series | np.ndarray) -> float:
    """Media de `values` ponderada por `weights`; 0 si los pesos suman 0."""
    return float(np.average(values, weights=weights)) if weights.sum() > 0 else 0.0


def daily_returns(curve: pd.Series, capital: float) -> pd.Series:
    """Calcula la variación diaria de la equity, de medianoche a medianoche (UTC).

    El primer día se mide contra el capital inicial. pandas abre un día vacío antes del primero
    (o después del último, si acaba a medianoche): se quitan, para no perder el primer día ni
    añadir uno a cero.
    """
    daily = curve.resample("1D", closed="right", label="right").last()
    daily = daily.loc[daily.first_valid_index() : daily.last_valid_index()]
    return returns(daily.ffill(), capital)


def max_drawdown(curve: pd.Series, capital: float) -> float | None:
    """Calcula la mayor caída de la equity desde un máximo anterior, barra a barra (Nautilus)."""
    return stat(nt.MaxDrawdown(), returns(curve, capital))


def trial_returns(curve: pd.Series, capital: float, last_bar: pd.Timestamp) -> pd.Series:
    """Calcula las rentabilidades diarias de todo el rango pedido, con 0 tras una liquidación.

    Son las que juzgan la prueba en el registro (trials.py). Un run liquidado se detiene; sin
    rellenar, uno liquidado a los 3 días daría un Sharpe disparatado que inflaría la varianza de
    todo un barrido. Es lo mismo que pasa cuando el grid se para con su stop: la equity queda
    quieta. Sin liquidación, son las mismas que `daily_returns`.

    :param last_bar: el instante de la última barra del rango.
    """
    daily = daily_returns(curve, capital)
    # El día de la última barra, con la misma etiqueta que le daría daily_returns (al cierre).
    days = pd.date_range(daily.index[0], last_bar.ceil("1D"), freq="1D")
    return daily.reindex(days, fill_value=0.0)


def returns(curve: pd.Series, capital: float) -> pd.Series:
    """Calcula la variación de una muestra a la siguiente; la primera, contra el capital inicial."""
    r = curve.pct_change()
    r.iloc[0] = curve.iloc[0] / capital - 1
    return r


def stat(statistic: ReturnsStatistic, r: pd.Series) -> float | None:
    """Evalúa una estadística de Nautilus sobre rentabilidades ({timestamp_ns: rentabilidad}).

    :returns: None si no hay rentabilidades válidas o el resultado no es finito.
    """
    r = r.replace([np.inf, -np.inf], np.nan).dropna()
    if r.empty:
        return None
    return clean(
        statistic.calculate_from_returns(dict(zip(r.index.as_unit("ns").asi8, r, strict=True)))
    )


def profit_factor(pnls: list[float]) -> float | None:
    """Calcula beneficio bruto / pérdida bruta de las operaciones; None si no hubo pérdidas."""
    losses = -sum(p for p in pnls if p < 0)
    return clean(sum(p for p in pnls if p > 0) / losses) if losses else None


def pnl_stat(statistic: PnlStatistic, pnls: list[float]) -> float | None:
    """Evalúa una estadística de Nautilus sobre los PnL realizados; None si no hay operaciones."""
    return clean(statistic.calculate_from_realized_pnls(pnls)) if pnls else None


def clean(x: float | None) -> float | None:
    """Pasa NaN e infinito a None, porque JSON no los admite."""
    return None if x is None or not math.isfinite(x) else float(x)


def underwater(curve: pd.Series, capital: float, held: pd.Series) -> dict:
    """Mide el tiempo bajo el máximo previo de la equity (el capital inicial cuenta como máximo).

    Devuelve el tramo más largo, en días, y la fracción de toda la ejecución. Un tramo que sigue
    abierto al final también cuenta.
    """
    peak = curve.cummax().clip(lower=capital)
    below = curve < peak
    longest, spell_start, last_peak = pd.Timedelta(0), None, curve.index[0]
    for ts, under in below.items():
        if under and spell_start is None:
            spell_start = last_peak
        elif not under:
            if spell_start is not None:
                longest = max(longest, ts - spell_start)
            spell_start, last_peak = None, ts
    if spell_start is not None:
        longest = max(longest, curve.index[-1] - spell_start)
    return {
        "underwater_max_days": round(longest / pd.Timedelta("1D"), 2),
        "underwater_share": mean(below.to_numpy(), held.to_numpy()),
    }


def iso(ts_ns: int) -> str:
    """Pasa nanosegundos Unix a fecha ISO en UTC."""
    return pd.Timestamp(ts_ns, tz="UTC").isoformat()
