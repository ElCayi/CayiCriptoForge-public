"""Mide el mapa contra liquidaciones reales y contra tres comparaciones "de mentira".

Las medidas y los umbrales se fijaron por escrito antes de mirar ningún resultado
(docs/liquidaciones.md, "Validación"). En corto: en ventanas de 4 h, entre las franjas de
precio que el mark tocó, ¿hay más liquidaciones reales donde el mapa del inicio de la ventana
tenía más masa? Se mide con la correlación de rangos de Spearman y se compara, ventana a ventana,
con la de tres mapas que también conocen el camino del precio:

- `volume`: el volumen negociado en cada franja durante la ventana;
- `shifted`: el mismo mapa desplazado al azar entre 4 y 40 franjas (1 % a 10 %), arriba o abajo;
- `mirrored`: el mismo mapa reflejado alrededor del precio de inicio (el lado contrario).

    uv run --frozen python -m cayiforge.liqmap.validate --out DIR [--raw data/raw/liqmap]
"""

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from cayiforge.liqmap import model, sources
from cayiforge.liqmap.model import Params

WINDOW = pd.Timedelta("4h")
MIN_TOUCHED = 5  # franjas tocadas mínimas para que una ventana cuente
MIN_COVERAGE = 0.9  # parte de los minutos del mark de la ventana, y de las filas de metrics
COVERAGE_LOOKBACK = pd.Timedelta("7D")  # de los 7 días anteriores, que tiene que haber
SHIFT_MIN, SHIFT_MAX, SHIFT_DRAWS = 4, 40, 20
ALPHA = 0.05 / 3  # tres comparaciones
MIN_WINDOWS = 30
BOOTSTRAP = 10_000
SEED = 20261123
PLACEBOS = ("volume", "shifted", "mirrored")
FIRST_UM_DAY = pd.Timestamp("2020-10-01", tz="UTC")  # un mes de arranque del modelo
FULL_FEED_END = pd.Period("2021-04", "M")  # hasta aquí Tardis trae todas las liquidaciones


def spearman(x: np.ndarray, y: np.ndarray) -> float:
    """Correlación de rangos de Spearman (rangos medios en los empates).

    :returns: NaN si `y` es constante (no hay nada que ordenar); 0 si solo lo es `x` (un mapa
        sin forma no informa).
    """
    if np.ptp(y) == 0:
        return math.nan
    if np.ptp(x) == 0:
        return 0.0
    rx = pd.Series(x).rank().to_numpy()
    ry = pd.Series(y).rank().to_numpy()
    return float(np.corrcoef(rx, ry)[0, 1])


def wilcoxon_greater(d: np.ndarray) -> float:
    """p-valor unilateral de Wilcoxon de signo y rango de que la mediana de `d` sea > 0.

    Aproximación normal con corrección de empates y de continuidad; se quitan los ceros.
    """
    d = d[d != 0]
    n = len(d)
    if n == 0:
        return 1.0
    ranks = pd.Series(np.abs(d)).rank().to_numpy()
    w_plus = ranks[d > 0].sum()
    mean = n * (n + 1) / 4
    _, counts = np.unique(np.abs(d), return_counts=True)
    var = n * (n + 1) * (2 * n + 1) / 24 - (counts**3 - counts).sum() / 48
    if var <= 0:
        return 1.0
    z = (w_plus - mean - 0.5) / math.sqrt(var)
    return 0.5 * math.erfc(z / math.sqrt(2))


def bootstrap_mean_ci(
    d: np.ndarray, groups: np.ndarray, rng: np.random.Generator
) -> tuple[float, float]:
    """Intervalo del 95 % de la media de `d`, remuestreando grupos enteros (días) con reemplazo."""
    labels = np.unique(groups)
    sums = np.array([d[groups == g].sum() for g in labels])
    counts = np.array([(groups == g).sum() for g in labels])
    pick = rng.integers(0, len(labels), size=(BOOTSTRAP, len(labels)))
    means = sums[pick].sum(axis=1) / counts[pick].sum(axis=1)
    return float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))


@dataclass(frozen=True)
class Market:
    """Lo que hace falta para validar en un mercado: datos y supuestos."""

    name: str
    metrics: pd.DataFrame  # oi por time
    mark: pd.DataFrame  # velas de 1m del mark
    price: pd.DataFrame  # velas de 1m de precio con volumen (para el placebo `volume`)
    truth: pd.DataFrame  # liquidaciones: time, price
    days: list[pd.Timestamp]  # días UTC a juzgar
    params: Params


def touched_buckets(mark_window: pd.DataFrame, c: np.ndarray) -> np.ndarray:
    """Las franjas cuyo centro cayó entre el mínimo y el máximo de alguna vela de la ventana."""
    lo = np.searchsorted(c, mark_window.low.to_numpy(), side="left")
    hi = np.searchsorted(c, mark_window.high.to_numpy(), side="right")
    touched = np.zeros(len(c), dtype=bool)
    diff = np.zeros(len(c) + 1, dtype=np.int64)
    np.add.at(diff, lo, 1)
    np.add.at(diff, hi, -1)
    touched |= np.cumsum(diff[:-1]) > 0
    return np.flatnonzero(touched)


def truth_counts(events: pd.DataFrame, mark: pd.DataFrame, p: Params) -> np.ndarray:
    """Segundos distintos con alguna liquidación, por franja.

    Cada liquidación se sitúa en su precio, recortado al mínimo y máximo del mark de su minuto:
    Binance liquida con el mark, y el precio de la orden de liquidación va más allá. Se cuentan
    segundos y no importes porque las fuentes dan como mucho una por segundo desde 2021-05.
    """
    out = np.zeros(model.N_BUCKETS)
    if events.empty:
        return out
    minute = pd.DatetimeIndex(events.time).floor("1min")
    bars = mark.reindex(minute)
    price = np.clip(events.price.to_numpy(), bars.low.to_numpy(), bars.high.to_numpy())
    price = np.where(np.isnan(price), events.price.to_numpy(), price)
    second = pd.DatetimeIndex(events.time).floor("1s").asi8
    b = model.bucket_of(price, p)
    pairs = np.unique(np.stack([b, second]), axis=1)
    np.add.at(out, pairs[0], 1.0)
    return out


def volume_profile(price_window: pd.DataFrame, c: np.ndarray, p: Params) -> np.ndarray:
    """El volumen de cada vela de 1m, repartido a partes iguales entre las franjas que tocó.

    Una vela que no llega al centro de ninguna franja va entera a la de su cierre.
    """
    out = np.zeros(len(c))
    lo = np.searchsorted(c, price_window.low.to_numpy(), side="left")
    hi = np.searchsorted(c, price_window.high.to_numpy(), side="right")
    for a, b, v, close in zip(
        lo.tolist(),
        hi.tolist(),
        price_window.volume.tolist(),
        price_window.close.tolist(),
        strict=True,
    ):
        if b > a:
            out[a:b] += v / (b - a)
        else:  # la vela no llega a ningún centro: a la franja de su cierre, como la verdad
            out[int(model.bucket_of(close, p))] += v
    return out


def score_window(
    longs: np.ndarray,
    shorts: np.ndarray,
    start_price: float,
    touched: np.ndarray,
    truth: np.ndarray,
    volume: np.ndarray,
    rng: np.random.Generator,
    p: Params,
) -> dict[str, float]:
    """Spearman del mapa y de los tres placebos sobre las franjas tocadas de una ventana."""
    full = longs + shorts
    y = truth[touched]
    scores = {"model": spearman(full[touched], y), "volume": spearman(volume[touched], y)}
    shifted = []
    for _ in range(SHIFT_DRAWS):
        k = int(rng.integers(SHIFT_MIN, SHIFT_MAX + 1)) * int(rng.choice([-1, 1]))
        shifted.append(spearman(np.roll(full, k)[touched], y))
    scores["shifted"] = float(np.mean(shifted))
    j0 = int(model.bucket_of(start_price, p))
    mirror_index = 2 * j0 - touched
    inside = (mirror_index >= 0) & (mirror_index < model.N_BUCKETS)
    mirrored = np.zeros(len(touched))
    mirrored[inside] = full[mirror_index[inside]]
    scores["mirrored"] = spearman(mirrored, y)
    return scores


def score_market(m: Market, seed: int = SEED) -> pd.DataFrame:
    """Puntúa todas las ventanas de 4 h de los días de `m`.

    :returns: una fila por ventana: inicio, día, franjas tocadas, segundos con liquidación y el
        Spearman del modelo y de cada placebo (NaN si la ventana no cuenta).
    """
    starts = pd.DatetimeIndex([d + i * WINDOW for d in m.days for i in range(6)])
    longs, shorts = model.simulate(m.metrics, m.mark, starts, m.params)
    c = model.centers(m.params)
    rng = np.random.default_rng(seed)
    truth_time = pd.DatetimeIndex(m.truth.time)
    metrics_ns = pd.DatetimeIndex(m.metrics.index).as_unit("ns").asi8
    lookback_rows = COVERAGE_LOOKBACK / model.STEP
    rows = []
    for i, t in enumerate(starts):
        end = t + WINDOW
        mark_w = m.mark[(m.mark.index >= t) & (m.mark.index < end)]
        row: dict[str, object] = {"start": t, "day": t.floor("1D"), "touched": 0, "seconds": 0}
        known = np.searchsorted(metrics_ns, [(t - COVERAGE_LOOKBACK).value, t.value])
        row["metrics_coverage"] = float((known[1] - known[0]) / lookback_rows)
        if (
            len(mark_w) < MIN_COVERAGE * WINDOW / pd.Timedelta("1min")
            or row["metrics_coverage"] < MIN_COVERAGE
        ):
            rows.append(row)
            continue
        touched = touched_buckets(mark_w, c)
        events = m.truth[(truth_time >= t) & (truth_time < end)]
        truth = truth_counts(events, m.mark, m.params)
        price_w = m.price[(m.price.index >= t) & (m.price.index < end)]
        volume = volume_profile(price_w, c, m.params)
        row["touched"], row["seconds"] = len(touched), int(truth[touched].sum())
        row["outside"] = int(truth.sum() - truth[touched].sum())
        if len(touched) >= MIN_TOUCHED:
            row.update(
                score_window(
                    longs[i],
                    shorts[i],
                    float(mark_w.open.iloc[0]),
                    touched,
                    truth,
                    volume,
                    rng,
                    m.params,
                )
            )
        rows.append(row)
    out = pd.DataFrame(rows)
    for name in ("outside", "model", *PLACEBOS):
        if name not in out:
            out[name] = math.nan
    return out


def verdict(scores: pd.DataFrame, seed: int = SEED) -> dict[str, object]:
    """Gana, empata o pierde contra cada placebo, con su incertidumbre (las reglas, en el doc).

    Una ventana cuenta si el modelo tiene Spearman (la verdad no es constante en sus franjas).
    """
    valid = scores[scores["model"].notna()] if "model" in scores else scores.iloc[0:0]
    out: dict[str, object] = {
        "windows": len(valid),
        "days": int(valid.day.nunique()) if len(valid) else 0,
    }
    if len(valid) < MIN_WINDOWS:
        out["overall"] = "insufficient"
        return out
    out["model_mean_rho"] = float(valid["model"].mean())
    rng = np.random.default_rng(seed)
    results = []
    for name in PLACEBOS:
        both = valid[valid[name].notna()]
        d = (both["model"] - both[name]).to_numpy()
        groups = both.day.astype("int64").to_numpy() if len(both) else np.array([])
        p_win, p_lose = wilcoxon_greater(d), wilcoxon_greater(-d)
        lo, hi = bootstrap_mean_ci(d, groups, rng)
        result = "wins" if p_win < ALPHA else "loses" if p_lose < ALPHA else "ties"
        results.append(result)
        out[name] = {
            "windows": len(d),
            "placebo_mean_rho": float(both[name].mean()),
            "mean_diff": float(d.mean()),
            "median_diff": float(np.median(d)),
            "ci95_mean_diff": [lo, hi],
            "share_model_better": float((d > 0).mean()),
            "p_model_better": p_win,
            "p_model_worse": p_lose,
            "result": result,
        }
    out["overall"] = (
        "wins" if all(r == "wins" for r in results) else "loses" if "loses" in results else "ties"
    )
    return out


def um_market(raw: Path, binance_raw: Path) -> Market:
    """BTCUSDT: metrics y mark de USDⓈ-M, verdad de Tardis (días 1 desde 2020-10)."""
    metrics, _ = sources.load_metrics(raw, "BTCUSDT")
    mark = sources.load_mark(raw, "BTCUSDT")
    tardis = sources.load_tardis(raw)
    days = [m.to_timestamp().tz_localize("UTC") for m in sorted(tardis)]
    days = [d for d in days if d >= FIRST_UM_DAY]
    truth = pd.concat([tardis[m] for m in sorted(tardis)], ignore_index=True)
    price = sources.load_price_1m(binance_raw)
    return Market("BTCUSDT", metrics, mark, price, truth, days, Params())


def cm_market(raw: Path, um_price: pd.DataFrame) -> Market:
    """BTCUSD_PERP: metrics y mark de COIN-M, verdad de su liquidationSnapshot, fórmula inversa.

    El placebo `volume` usa el volumen de BTCUSDT (no se archivan las velas de precio de COIN-M):
    otro mercado, con los precios desplazados por la base entre USDT y USD.
    """
    metrics, _ = sources.load_metrics(raw, "BTCUSD_PERP")
    mark = sources.load_mark(raw, "BTCUSD_PERP")
    truth = sources.load_cm_liquidations(raw)
    first, last = truth.time.min().floor("1D"), truth.time.max().floor("1D")
    days = list(pd.date_range(first, last, freq="1D"))
    return Market("BTCUSD_PERP", metrics, mark, um_price, truth, days, Params(inverse=True))


def main() -> None:
    """Corre la validación preregistrada e imprime y guarda las cifras."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--raw", type=Path, default=Path("data/raw/liqmap"))
    parser.add_argument("--binance-raw", type=Path, default=Path("data/raw"))
    parser.add_argument("--out", type=Path, required=True, help="dónde dejar las cifras")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    um = um_market(args.raw, args.binance_raw)
    um_scores = score_market(um)
    full_feed = um_scores.day.dt.tz_localize(None).dt.to_period("M") <= FULL_FEED_END
    report = {
        "BTCUSDT, all Tardis days (primary)": verdict(um_scores),
        "BTCUSDT, full-feed days 2020-10..2021-04": verdict(um_scores[full_feed]),
        "BTCUSDT, sampled days 2021-05..": verdict(um_scores[~full_feed]),
    }
    um_scores.to_csv(args.out / "scores_btcusdt.csv", index=False)
    cm = cm_market(args.raw, um.price)
    cm_scores = score_market(cm)
    cm_scores.to_csv(args.out / "scores_btcusd_perp.csv", index=False)
    report["BTCUSD_PERP 2023-06-25..2024-10-14 (secondary)"] = verdict(cm_scores)
    text = json.dumps(report, indent=2, default=str)
    (args.out / "verdict.json").write_text(text)
    print(text)


if __name__ == "__main__":
    main()
