"""El testigo: el 1m de la ingesta, agregado, frente a las velas de 1h y 1d que publica Binance.

Las de 1h y 1d vienen en zips mensuales con su CHECKSUM (unos 6 MB los dos pares). Agregado, el 1m
tiene que dar lo mismo, al céntimo y a la milésima de BTC. Si no, a algún minuto le falta algo
(así se encontraron los 11 días de 2021 a 2023 de `binance-state/repairs.json`), o es el 1h o
el 1d de Binance el que se equivoca. Lo medido que Binance hace mal va en
`binance-state/exceptions.json` (`binance_state`), con la diferencia exacta, en un día rehecho
entero con sus trades; cualquier otra diferencia, o una excepción que cambie o desaparezca, para
la ingesta del par (Cayi, 2026-11-26, Bn-A 2). Señala, no da la verdad: no ve un minuto malo si
el 1h y el 1d de Binance están igual de mal.

Como hace Binance, los precios de cada vela salen solo de los minutos con operaciones, y una vela
sin ninguna queda plana. Medido: en 5 horas de enero de 2024 de BTCUSDC que empiezan con minutos
sin operaciones, la apertura de Binance (y una vez el mínimo) es la del primer minuto operado, no
la de los planos.

Se comparan las velas que el 1m cubre enteras (de su primer minuto al último). Las que además caen
en un mes con zip mensual de 1m tienen que compararse todas: si a Binance le falta alguna de 1h o
de 1d (un listado sin un mes, un zip a medias), es un problema más, no una vela menos en el
resumen. Las únicas que quedan sin mirar, a propósito, son las de los meses que el 1m saca de zips
diarios (el mes en curso hasta que Binance lo publica entero y, en BTCUSDT, el 2019-12-31) y, en el
borde, las que el 1m no cubre enteras (la primera hora y el primer día de BTCUSDC, que empieza a
las 12:31).
"""

from collections import Counter
from decimal import Decimal

import numpy as np
import pandas as pd

from cayiforge.data import binance

KLINES_PREFIX = "data/futures/um/monthly/klines/{symbol}/{interval}/"
FREQS = {"1h": "1h", "1d": "1D"}
PRICES = ["open", "high", "low", "close"]
# Para comparar exacto, en enteros: los precios en céntimos y el volumen en milésimas (el lote).
UNITS = {**dict.fromkeys(PRICES, 100), "volume": 1000}
DECIMALS = {**dict.fromkeys(PRICES, 2), "volume": 3}
AGGREGATE = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}

# Lo que no coincide en una vela: campo -> 1m agregado menos Binance, en precio o en BTC.
Difference = dict[str, Decimal]
# Una vela de Binance: (intervalo, apertura).
Candle = tuple[str, pd.Timestamp]


def to_units(candles: pd.DataFrame) -> pd.DataFrame:
    """Pasa velas de floats a enteros (`UNITS`), para compararlas sin error de redondeo.

    Medido el 2026-11-26: en los dos pares, el residuo del redondeo no pasa de 2e-9 unidades.

    :raises ValueError: si algún valor es más fino que su unidad (un precio de menos de un
        céntimo, un volumen de menos de una milésima): redondearlo taparía justo lo que se busca.
    """
    out = {}
    for c, unit in UNITS.items():
        scaled = candles[c].to_numpy() * unit
        out[c] = np.rint(scaled)
        if (finer := np.abs(scaled - out[c]) > 1e-6).any():
            at = int(np.argmax(finer))
            raise ValueError(
                f"{c}: {candles[c].iloc[at]} at {candles.index[at]:%Y-%m-%d %H:%M} is finer than "
                f"1/{unit}; the witness compares in whole units and would round it"
            )
    return pd.DataFrame({c: v.astype(np.int64) for c, v in out.items()}, index=candles.index)


def aggregate_like_binance(candles_1m: pd.DataFrame, freq: str) -> pd.DataFrame:
    """Agrega velas de 1m, en enteros, como agrega Binance sus velas de `freq`.

    Los precios, solo de los minutos con operaciones; si no hay ninguno, de todos (planos). Solo
    salen las velas con algún minuto.
    """
    minutes = candles_1m.volume.resample(freq).count()
    full = candles_1m.resample(freq).agg(AGGREGATE)[minutes > 0]
    traded = (
        candles_1m[candles_1m.volume > 0][PRICES]
        .resample(freq)
        .agg({c: AGGREGATE[c] for c in PRICES})
    )
    prices = traded.reindex(full.index).fillna(full[PRICES]).astype(np.int64)
    return prices.assign(volume=full.volume.astype(np.int64))


def differences(ours: pd.DataFrame, theirs: pd.DataFrame) -> dict[pd.Timestamp, Difference]:
    """Lo que no coincide, vela a vela de `theirs`: `ours` menos `theirs`, en unidades.

    Una vela de `theirs` que falte en `ours` sale entera, en negativo.
    """
    delta = ours.reindex(theirs.index).fillna(0).astype(np.int64) - theirs
    return {
        pd.Timestamp(str(when)): {c: Decimal(int(row[c])) / UNITS[c] for c in UNITS if row[c]}
        for when, row in delta[(delta != 0).any(axis=1)].iterrows()
    }


def describe_difference(difference: Difference) -> str:
    """Escribe una diferencia como "close -7.30, volume +28.044"."""
    return ", ".join(f"{c} {v:+.{DECIMALS[c]}f}" for c, v in difference.items())


def published_candles(symbol: str, interval: str, cache: binance.Cache) -> pd.DataFrame:
    """Lee todas las velas de `interval` que publica Binance en zips mensuales (`binance.fetch`).

    :raises ValueError: si Binance no lista ningún zip: no habría nada con qué comparar.
    """
    prefix = KLINES_PREFIX.format(symbol=symbol, interval=interval)
    keys = binance.list_keys(prefix)
    if not keys:
        raise ValueError(
            f"Binance lists no monthly {interval} zips of {symbol} (under {prefix}), so the "
            "witness has nothing to compare the 1m with"
        )
    step = pd.Timedelta(FREQS[interval])
    frames = [binance.parse_klines(cache.fetch(k), step) for k in keys]
    df = pd.concat(frames).sort_index()
    return df[~df.index.duplicated(keep="last")]


def check(
    symbol: str,
    candles_1m: pd.DataFrame,
    months: set[str],
    cache: binance.Cache,
    exceptions: dict[tuple[str, str, str], dict[str, str]],
) -> tuple[list[str], str]:
    """Compara el 1m de `symbol`, ya rehecho, con las velas de 1h y 1d de Binance.

    Es `published`, `compare` y `judge` seguidos.

    :param months: los meses ("2024-05") en que el 1m sale de un zip mensual
        (`binance.monthly_months`): en ellos, toda vela que el 1m cubre entera tiene que
        compararse.
    :param exceptions: (par, intervalo, apertura) -> la diferencia medida de cada campo
        (`binance_state.State.witness_exceptions`).
    :returns: una línea por cada vela que no cuadra como dice su excepción y por cada mes con
        velas sin comparar (ninguna si todo va bien), y el resumen de lo comparado.
    """
    found, compared, counts = compare(candles_1m, published(symbol, cache))
    return judge(symbol, candles_1m, months, found, compared, counts, exceptions)


def published(symbol: str, cache: binance.Cache) -> dict[str, pd.DataFrame]:
    """Las velas de cada intervalo de `FREQS` que publica Binance (`published_candles`)."""
    return {interval: published_candles(symbol, interval, cache) for interval in FREQS}


def judge(
    symbol: str,
    candles_1m: pd.DataFrame,
    months: set[str],
    found: dict[Candle, Difference],
    compared: set[Candle],
    counts: dict[str, int],
    exceptions: dict[tuple[str, str, str], dict[str, str]],
) -> tuple[list[str], str]:
    """Juzga lo que dio `compare` con las excepciones: los problemas y el resumen, como `check`."""
    known = known_exceptions(symbol, exceptions)
    problems = [
        describe_problem(symbol, candle, found.get(candle), known.get(candle), candle in compared)
        for candle in sorted(found.keys() | known.keys(), key=lambda k: (k[1], k[0]))
        if found.get(candle) != known.get(candle)
    ]
    problems += uncompared(symbol, candles_1m, months, compared)
    compared_text = " and ".join(f"{n:,} {interval}" for interval, n in counts.items())
    summary = f"witness: {compared_text} candles from Binance, {len(known)} known exceptions"
    return problems, summary


def compare(
    candles_1m: pd.DataFrame, published: dict[str, pd.DataFrame]
) -> tuple[dict[Candle, Difference], set[Candle], dict[str, int]]:
    """Agrega el 1m a cada intervalo de `FREQS` y lo compara con las velas de Binance.

    Solo entran las velas de Binance que el 1m cubre enteras.

    :param published: las velas de Binance de cada intervalo (`published`).
    :returns: lo que no coincide en cada vela, las velas comparadas y cuántas de cada intervalo.
    """
    units = to_units(candles_1m)
    found: dict[Candle, Difference] = {}
    compared: set[Candle] = set()
    counts: dict[str, int] = {}
    for interval, freq in FREQS.items():
        theirs = published[interval]
        theirs = theirs[covered(candles_1m, pd.DatetimeIndex(theirs.index), freq)]
        counts[interval] = len(theirs)
        compared |= {(interval, pd.Timestamp(str(when))) for when in theirs.index}
        ours = aggregate_like_binance(units, freq)
        for when, difference in differences(ours, to_units(theirs)).items():
            found[interval, when] = difference
    return found, compared, counts


def covered(candles_1m: pd.DataFrame, opens: pd.DatetimeIndex, freq: str) -> np.ndarray:
    """Dice qué velas de `freq`, por su apertura, caben enteras entre el primer y último minuto."""
    start = candles_1m.index[0]
    end = candles_1m.index[-1] + pd.Timedelta("1min")
    return np.asarray((opens >= start) & (opens + pd.Timedelta(freq) <= end))


def uncompared(
    symbol: str, candles_1m: pd.DataFrame, months: set[str], compared: set[Candle]
) -> list[str]:
    """Una línea por intervalo y mes con velas que tenían que compararse y no se compararon.

    Tenían que compararse las que el 1m cubre enteras, tienen algún minuto y caen en `months`.
    Que falten quiere decir que Binance no las trae: un zip mensual de 1h o 1d que no está en el
    listado o que viene a medias. Sin esto, el testigo diría que todo cuadra habiendo mirado solo
    una parte.
    """
    lines = []
    for interval, freq in FREQS.items():
        minutes = candles_1m.volume.resample(freq).count()
        opens = pd.DatetimeIndex(minutes[minutes > 0].index)
        done = pd.DatetimeIndex([when for i, when in compared if i == interval])
        month = opens.strftime("%Y-%m")
        due = covered(candles_1m, opens, freq) & month.isin(list(months)) & ~opens.isin(done)
        lines += [
            f"{symbol} {interval} of {m}: {n:,} candles the 1m covers were not compared, "
            f"because Binance's monthly {interval} zip is missing from its listing or incomplete"
            for m, n in sorted(Counter(month[due]).items())
        ]
    return lines


def known_exceptions(
    symbol: str, exceptions: dict[tuple[str, str, str], dict[str, str]]
) -> dict[Candle, Difference]:
    """Saca de `exceptions` las de `symbol`, con las mismas claves y unidades que `compare`."""
    return {
        (interval, pd.Timestamp(when, tz="UTC")): {c: Decimal(v) for c, v in diff.items()}
        for (pair, interval, when), diff in exceptions.items()
        if pair == symbol
    }


def describe_problem(
    symbol: str,
    candle: Candle,
    found: Difference | None,
    known: Difference | None,
    was_compared: bool,
) -> str:
    """Explica una vela en que lo medido (`found`) no es lo que dice su excepción (`known`)."""
    interval, when = candle
    where = f"{symbol} {interval} opening {when:%Y-%m-%d %H:%M}"
    if known is None:
        return f"{where}: the 1m minus Binance's gives {describe_difference(found or {})}"
    if not was_compared:
        return f"{where}: a known exception ({describe_difference(known)}), but it was not compared"
    now = describe_difference(found) if found else "nothing (they agree)"
    return (
        f"{where}: the 1m minus Binance's gives {now}, but the known exception says "
        f"{describe_difference(known)}"
    )
