"""Una diferencia nueva del testigo: se intenta arreglar rehaciendo su día con sus trades.

Si así cuadra, el día pasa a `binance-state/repairs.json`; si no, para. El
detalle, en `settle_discrepancies`.
"""

import pandas as pd

from cayiforge.data import binance, binance_state, witness
from cayiforge.data.corrections import (
    ONE_DAY,
    CapReached,
    Outcome,
    Reading,
    Run,
    Stop,
    day_from_trades,
    on_day,
    pin_only_stop,
)


def settle_discrepancies(
    symbol: str,
    reading: Reading,
    cache: binance.Cache,
    state: binance_state.State,
    run: Run,
) -> Outcome:
    """Intenta arreglar con sus trades las diferencias nuevas del testigo, día a día.

    Una diferencia nueva (una vela que no cuadra y no es una excepción) puede ser un minuto al
    que le faltan operaciones, como los 11 días de la tanda 1: se rehace su día con sus trades
    (`binance.trades_to_1m`, y `binance.check_repair`: solo pueden añadir) y, si con él el testigo
    de ese día cuadra (solo quedan sus excepciones), se apunta en `binance-state/repairs.json`.
    Ahí sí hay dos fuentes que coinciden: los trades y el 1h y el 1d de Binance. Si los trades no
    lo arreglan, para: el 1m rehecho son los trades, así que apuntar la
    diferencia como excepción aceptaría cualquiera. También para ante lo que no es una
    diferencia nueva (una excepción que cambia o no se compara, velas sin comparar) y si el día
    ya se rehace con sus trades.

    :returns: lo resuelto; `Outcome.changed_data` si se añadió algún día (hay que releer).
    """
    outcome = Outcome()
    known = witness.known_exceptions(symbol, state.witness_exceptions())
    problems, _ = reading.judge(symbol, state)
    new = {k: v for k, v in reading.found.items() if k not in known}
    # `judge` da una línea por cada diferencia nueva: si da más, hay algo que no lo es, y eso no
    # lo arreglan unos trades.
    if len(problems) > len(new) or not new:
        # Las excepciones que ya no se dan: Binance las ha corregido, y una persona las quita.
        gone = sorted(k for k in known if k not in reading.found and k in reading.compared)
        data = {"gone_exceptions": [[i, f"{w:%Y-%m-%d %H:%M}"] for i, w in gone]}
        summary = "the witness does not agree, and not just by new differences"
        outcome.stops.append(Stop("witness", summary, problems, [], data))
        return outcome
    days = sorted({when.normalize() for _, when in new})
    candles, failed, capped_days, gone = rebuild_from_trades(
        symbol, reading.candles, days, cache, state, run
    )
    outcome.stops += [pin_only_stop(change) for change in gone]
    found, _, _ = witness.compare(candles, reading.published)
    for day in days:
        before, after = on_day(new, day), on_day(found, day)
        if day in failed or after != on_day(known, day):
            rebuilt = state.repairs_of(symbol).get(f"{day:%Y-%m-%d}") == "trades"
            outcome.stops.append(day_stop(day, before, after, known, failed, capped_days, rebuilt))
            continue
        changed = int(
            (on_day_rows(reading.candles, day) != on_day_rows(candles, day)).any(axis=1).sum()
        )
        # El porqué, en español como los de repairs.json; las cifras, como las da el testigo.
        why = (
            f"el testigo encontró {describe_found(before)}, y sus trades lo arreglan "
            f"({changed} minutos cambian); lo añadió la ingesta el {run.today}"
        )
        state.add_repair(symbol, f"{day:%Y-%m-%d}", binance_state.Repair("trades", why))
        state.save()  # en el acto, no al acabar el par (B1 del revisor, tanda 2)
        run.log("rebuilt", symbol, day=f"{day:%Y-%m-%d}", source="trades", why=why)
        outcome.changed_data = True
        outcome.notes.append(
            f"{day:%Y-%m-%d} added to the days rebuilt from trades: the witness found "
            f"{describe_found(before)}, and its trades fix it ({changed} minutes change)"
        )
    return outcome


def rebuild_from_trades(
    symbol: str,
    candles: pd.DataFrame,
    days: list[pd.Timestamp],
    cache: binance.Cache,
    state: binance_state.State,
    run: Run,
) -> tuple[
    pd.DataFrame, dict[pd.Timestamp, str], dict[pd.Timestamp, str], list[binance.Republication]
]:
    """Rehace cada uno de `days` con sus trades, en una copia de `candles`.

    Los trades que hay que bajar cuentan para los topes de la ingesta (`day_from_trades`).

    :returns: el 1m con los días rehechos; por qué no se pudo rehacer cada uno de los demás (ya se
        rehace con sus trades, un tope, o los trades no lo rehacen); qué tope paró a cuáles, y los
        trades republicados de los que solo queda la huella.
    """
    candles = candles.copy()
    failed: dict[pd.Timestamp, str] = {}
    capped_days: dict[pd.Timestamp, str] = {}
    gone: list[binance.Republication] = []
    for day in days:
        source = state.repairs_of(symbol).get(f"{day:%Y-%m-%d}")
        if source is not None:  # con sus trades, o con el diario de velas (m10 del revisor)
            failed[day] = f"the day is already rebuilt from its daily {source} file"
            continue
        old = candles[(candles.index >= day) & (candles.index < day + ONE_DAY)]
        try:
            rebuilt = day_from_trades(symbol, candles, day, cache, run)
            binance.check_repair(old, rebuilt, f"{symbol} {day:%Y-%m-%d}")
        except CapReached as e:
            failed[day] = f"left for the next ingest: {e}"
            capped_days[day] = e.cap
            continue
        except binance.Republished as e:  # fijados, borrados de data/raw y republicados
            failed[day] = f"its trades could not be read: {e}"
            gone += e.changes
            continue
        except binance.READ_ERRORS as e:
            failed[day] = f"its trades do not rebuild it: {type(e).__name__}: {e}"
            continue
        candles.loc[rebuilt.index, binance.OHLCV] = rebuilt[binance.OHLCV].to_numpy()
    return candles, failed, capped_days, gone


def day_stop(
    day: pd.Timestamp,
    before: dict,
    after: dict,
    known: dict,
    failed: dict[pd.Timestamp, str],
    capped_days: dict[pd.Timestamp, str],
    rebuilt: bool = False,
) -> Stop:
    """La parada de un día cuyas diferencias nuevas no arreglan sus trades, con sus cifras.

    Si un tope impidió mirar sus trades, es una parada de tope; si no, del testigo, con lo que
    quedaría como excepción (`after_trades`) si los trades rehicieron el día.

    :param before: lo que encontró el testigo ese día; `after`, con el día rehecho.
    :param rebuilt: si el día ya se rehace con sus trades: solo entonces vale apuntar una
        excepción (`resolve.options_for`).
    """
    still = {k: v for k, v in after.items() if known.get(k) != v}
    evidence = [
        f"the 1m minus Binance's: {describe_found(before)}",
        failed.get(day, f"rebuilt from its trades, it still gives {describe_found(still)}"),
    ]
    if day in capped_days:
        summary = f"the witness does not agree on {day:%Y-%m-%d}; checking its trades is left "
        return Stop("cap", summary + "for the next ingest", evidence, [], {"cap": capped_days[day]})
    data = {
        "day": f"{day:%Y-%m-%d}",
        "before": candle_list(before),
        "after_trades": None if day in failed else candle_list(still),
        "rebuilt": rebuilt,
    }
    summary = f"the witness does not agree on {day:%Y-%m-%d} and its trades do not fix it"
    return Stop("witness", summary, evidence, [], data)


def on_day_rows(candles: pd.DataFrame, day: pd.Timestamp) -> pd.DataFrame:
    """Las velas de 1m de `day`."""
    return candles[(candles.index >= day) & (candles.index < day + ONE_DAY)][binance.OHLCV]


def describe_found(found: dict) -> str:
    """Escribe lo que encontró el testigo: "1h 2025-01-14 05:00 volume -1.000; …"."""
    return (
        "; ".join(
            f"{i} {w:%Y-%m-%d %H:%M} {witness.describe_difference(d)}"
            for (i, w), d in sorted(found.items(), key=lambda kv: (kv[0][1], kv[0][0]))
        )
        or "nothing"
    )


def candle_list(found: dict) -> list[list]:
    """Lo que encontró el testigo, como lo guardan el expediente y `exceptions.json`.

    :returns: [intervalo, apertura "AAAA-MM-DD HH:MM", {campo: diferencia con signo}] por vela.
    """
    return [
        [i, f"{w:%Y-%m-%d %H:%M}", {c: f"{v:+.{witness.DECIMALS[c]}f}" for c, v in d.items()}]
        for (i, w), d in sorted(found.items(), key=lambda kv: (kv[0][1], kv[0][0]))
    ]
