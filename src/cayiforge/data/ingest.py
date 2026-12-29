"""Ingesta la historia del perpetuo de BTC en el catálogo local de Nautilus.

    uv run python -m cayiforge.data.ingest [--source binance|hyperliquid|all]
        [--recorded-tar TAR] [--allow-symlinked-data]
    uv run python -m cayiforge.data.ingest --unblock [--ignore ARCHIVO ...]
    uv run python -m cayiforge.data.ingest --revoke-since FECHA

Con `--server north`, `--recorded-tar`, `--unblock` y `--revoke-since` van con lo que graba ese
servidor (`servers`); sin él, con lo de SOUTH.

Binance (BTCUSDT-PERP.BINANCE, BTCUSDC-PERP.BINANCE): velas de 1m, el resto de intervalos
agregados a partir de ellas, y la historia de funding. Si Binance ha republicado algún zip ya
guardado, o si su 1m no cuadra con las velas de 1h y 1d de Binance (el testigo), resuelve sola lo
que puede comprobar con una segunda fuente; ante lo demás, ese par no se escribe, deja un
expediente y la ingesta acaba con 8 (`BINANCE_STOP`).
Hyperliquid (BTC-USD-PERP.HYPERLIQUID): las velas de cada intervalo tal como las sirve la API,
las que grabó el servidor solo para rellenar huecos (`--recorded-tar` las trae antes a
data/raw/hyperliquid), y la historia de funding (la primera vez entera; después, desde lo último
guardado). Se puede repetir sin miedo: las series se fusionan, nunca se duplican.
Detalles y salvedades: docs/datos.md.
"""

import argparse
import asyncio
import http.client
import os
import sys
import traceback
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import NamedTuple

import numpy as np
import pandas as pd
import pyarrow.dataset as ds
from nautilus_trader.model.data import Bar, FundingRateUpdate
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.data import (
    binance,
    binance_state,
    corrections,
    crosscheck,
    delta,
    discrepancies,
    hyperliquid,
    ledger,
    quarantine,
    recorded,
    republished,
    resolve,
    servers,
)
from cayiforge.data.bars import INTERVALS, Interval, bar_type, candles_to_bars, gaps, resample
from cayiforge.data.catalog import locked, replace_instrument, replace_series, upsert

FUNDING_OVERLAP_MS = 24 * 3_600_000
# Código de salida cuando la ingesta de Binance para por algo que tiene que mirar una persona. Los
# del 2 al 7 ya los usa record-hyperliquid.sh (docs/servidor.md).
BINANCE_STOP = 8
# El de un pull que para porque una copia del PC ya no es la que se trajo (`delta.PcCopyError`).
PC_COPY_STOP = 9
# El de un pull de north aceptado, pero sin el mark: ops no pudo listar `marks/` en el servidor.
MARKS_UNREAD = 7
ODD_SHOWN = 5  # extras con otra forma que se nombran en el aviso


def report_bars(bars: list[Bar], interval: Interval, note: str = "") -> None:
    """Imprime el resumen de una serie de barras: cuántas, desde/hasta y sus huecos."""
    ts = pd.to_datetime([b.ts_event for b in bars], utc=True)
    g = gaps(ts, interval)
    biggest = f", the largest of {g.max()} ends {g.idxmax():%Y-%m-%d %H:%M}" if len(g) else ""
    print(
        f"  {interval.name:>3}: {len(bars):>9,} bars, closes {ts[0]:%Y-%m-%d %H:%M} -> "
        f"{ts[-1]:%Y-%m-%d %H:%M}, {len(g)} gaps{biggest}{note}"
    )


def ingest_binance(
    catalog: ParquetDataCatalog,
    symbol: str,
    raw_dir: Path,
    state: binance_state.State,
    run: corrections.Run | None = None,
) -> str | None:
    """Reconstruye por completo las barras y el funding de `symbol` desde los zips de Binance.

    Lo lee y lo comprueba todo antes de escribir nada, cada zip con la huella del repo
    (`state.pins`), que gana las de los zips nuevos; los días rehechos y las excepciones del
    testigo, también los del repo. Si Binance ha republicado algún zip, resuelve lo que puede
    comprobar (`republished.settle_republished`) y lo aplica; igual con una diferencia nueva del
    testigo, que intenta arreglar con los trades de su día (`discrepancies.settle_discrepancies`).
    Si queda algo sin resolver o al 1m le falta algún minuto que el catálogo ya tiene
    (`lost_minutes`), no toca el catálogo de `symbol`.

    :returns: None si lo ha escrito; si no, el aviso de por qué paró.
    """
    inst = binance.instrument(symbol)
    run = run or corrections.Run(raw_dir, pd.Timestamp.now(tz="UTC"))
    if cut := cut_while_writing(run, symbol):
        run.half_written[symbol] = cut
    try:
        run.check_disk(0)
    except corrections.CapReached as e:  # "si hay problemas en el disco se avisa"
        stop = corrections.Stop("cap", f"nothing was downloaded: {e}", data={"cap": e.cap})
        return stopped(run, symbol, [stop])
    notes, stops = republished.finish_interrupted(symbol, state, run)
    for note in notes:
        print(f"{symbol}: {note}")
    if stops:
        return stopped(run, symbol, stops, notes=notes)
    read = read_binance(symbol, raw_dir, state, run)
    if isinstance(read, str):
        return read
    cache, reading = read
    # Primero los republicados: el testigo tiene que mirar el 1m que va a quedar.
    if cache.republished:
        read = settle_and_reread(republished.settle_republished, symbol, raw_dir, state, run, read)
        if isinstance(read, str):
            return read
        _, reading = read
    if reading.judge(symbol, state)[0]:
        read = settle_and_reread(
            discrepancies.settle_discrepancies, symbol, raw_dir, state, run, read
        )
        if isinstance(read, str):
            return read
        _, reading = read
    problems, compared = reading.judge(symbol, state)
    if problems:
        stop = corrections.Stop("witness", "the witness does not agree", problems)
        return stopped(run, symbol, [stop], witness_warning(symbol, problems))
    if len(lost := lost_minutes(catalog, inst, reading.candles)):
        warning = shorter_warning(symbol, lost)
        return stopped(run, symbol, [corrections.Stop("shorter", warning)], warning)
    # Antes de escribir: si un corte llega a medias, la siguiente ingesta sabe que el catálogo
    # del par puede estar a medias (`cut_while_writing`).
    run.log("writing", symbol)
    try:
        write_binance(catalog, inst, reading.candles, reading.funding, reading.repaired, compared)
    except Exception as e:  # cualquiera: lo que importa es que el par queda a medias
        raise HalfWritten(symbol) from e
    run.log("written", symbol, candles=len(reading.candles), repaired=len(reading.repaired))
    if symbol in run.half_written:
        print(f"{symbol}: rewrote its catalog whole, half-written since {run.half_written[symbol]}")
    return None


def cut_while_writing(run: corrections.Run, symbol: str) -> str | None:
    """La hora de la última ingesta de `symbol` que empezó a escribir el catálogo y no acabó.

    Un corte (un apagado, el OOM) a mitad de `write_binance` deja unas series nuevas y otras
    viejas sin que nada lo diga después; el registro sí lo sabe: un `writing` sin su `written`.
    """
    last = None
    for event in ledger.read(run.raw_dir / corrections.EVENTS):
        if event.get("symbol") == symbol and event.get("kind") in ("writing", "written"):
            last = event
    return str(last["time"]) if last is not None and last["kind"] == "writing" else None


def settle_and_reread(
    settle: Callable[
        [str, corrections.Reading, binance.Cache, binance_state.State, corrections.Run],
        corrections.Outcome,
    ],
    symbol: str,
    raw_dir: Path,
    state: binance_state.State,
    run: corrections.Run,
    read: tuple[binance.Cache, corrections.Reading],
) -> tuple[binance.Cache, corrections.Reading] | str:
    """Resuelve lo que puede `settle` y, si cambió algo de lo que se lee, vuelve a leer el par.

    :param settle: `republished.settle_republished` o `discrepancies.settle_discrepancies`.
    :param read: la caché y lo leído hasta ahora (`read_binance`).
    :returns: la caché y lo leído, releídos si hizo falta; o el aviso de por qué paró.
    """
    cache, reading = read
    outcome = settle(symbol, reading, cache, state, run)
    for note in outcome.notes:
        print(f"{symbol}: {note}")
    if outcome.stops:
        return stopped(run, symbol, outcome.stops, notes=outcome.notes)
    if not outcome.changed_data:
        return read
    reread = read_binance(symbol, raw_dir, state, run)
    if isinstance(reread, str):
        return reread
    cache, _ = reread
    if cache.republished:  # Binance ha republicado algo más entre medias
        stop = corrections.Stop(
            "republished",
            f"Binance republished {len(cache.republished)} more zips while settling",
            [str(change) for change in cache.republished],
            [change.key for change in cache.republished],
        )
        warning = republished_warning(symbol, cache.republished, while_settling=True)
        return stopped(run, symbol, [stop], warning)
    return reread


def stopped(
    run: corrections.Run,
    symbol: str,
    stops: list[corrections.Stop],
    warning: str | None = None,
    notes: list[str] | None = None,
) -> str:
    """Escribe el expediente de cada parada de `symbol`, la apunta y devuelve su aviso.

    El aviso acaba con la ruta de cada expediente (`resolve.write_dossier`).

    :param warning: el aviso, si no es el de `stops_warning`.
    :param notes: lo que se resolvió solo antes de parar, para el expediente.
    """
    if symbol in run.half_written:
        half = (
            f"Also: an ingest at {run.half_written[symbol]} was cut while writing {symbol} to the "
            f"catalog, so {symbol} may be half-written there (some series new, some old) until an "
            f"ingest writes it whole. Do not backtest {symbol} meanwhile."
        )
        for stop in stops:
            stop.evidence.append(half)
        warning = (warning or stops_warning(symbol, stops)) + "\n  " + half
    dossiers = []
    for n, stop in enumerate(stops, 1):
        dossier = resolve.write_dossier(run, symbol, stop, n, notes or [])
        dossiers.append(dossier)
        run.log(
            "stop",
            symbol,
            stop=stop.kind,
            summary=stop.summary,
            evidence=stop.evidence,
            keys=stop.keys,
            dossier=str(dossier),
        )
    listed = "".join(f"\n  dossier: {path}" for path in dossiers)
    return (warning or stops_warning(symbol, stops)) + listed


def read_binance(
    symbol: str, raw_dir: Path, state: binance_state.State, run: corrections.Run
) -> tuple[binance.Cache, corrections.Reading] | str:
    """Lee el par (`corrections.read`) con las huellas, los rechazos y lo demás del repo.

    :returns: la caché, con los zips republicados apuntados, y lo leído; o el aviso de por qué
        paró, si un zip republicado ya no estaba guardado.
    """
    cache = binance.Cache(raw_dir, state.pins, state.rejected)
    try:
        reading = corrections.read(symbol, cache, state)
    except binance.Republished as e:  # sin el zip guardado: no se puede seguir leyendo
        changes = [*cache.republished, *e.changes]
        stop = corrections.pin_only_stop(e.changes[0], [str(change) for change in changes])
        stop.keys = [change.key for change in changes]
        return stopped(run, symbol, [stop], republished_warning(symbol, changes, complete=False))
    for change in cache.still_rejected:
        print(f"NOTE: {symbol}: Binance still publishes the rejected {change}; kept the stored one")
    return cache, reading


def stops_warning(symbol: str, stops: list[corrections.Stop]) -> str:
    """Compone el aviso de que la ingesta de `symbol` paró por lo que no pudo resolver sola."""
    lines = [stop.summary + "".join(f"\n      {e}" for e in stop.evidence) for stop in stops]
    things = "1 thing" if len(stops) == 1 else f"{len(stops)} things"
    return (
        f"STOPPED: the ingest of {symbol} found {things} it cannot check on its own, so {symbol} "
        "was not written to the catalog. What it could check is already applied (printed above). "
        "Each dossier below has the evidence and the options, with the exact command of each "
        '(docs/datos.md, "Lo que la ingesta resuelve sola"):\n  ' + "\n  ".join(lines)
    )


class HalfWritten(Exception):
    """La ingesta de un par falló escribiendo: unas series del catálogo son nuevas y otras viejas.

    La causa va en `__cause__`.
    """


def write_binance(
    catalog: ParquetDataCatalog,
    inst: Instrument,
    candles_1m: pd.DataFrame,
    funding: list[FundingRateUpdate],
    repaired: list[str],
    compared: str,
) -> None:
    """Sustituye en el catálogo el instrumento, las barras de cada intervalo y el funding del par.

    Cada serie, entera o nada (`replace_series`), pero una tras otra: si algo falla a medias, las
    escritas son nuevas y las demás, viejas.
    """
    replace_instrument(catalog, inst)
    print(f"{inst.id}: {len(candles_1m):,} 1m candles, checksums verified")
    for note in repaired:
        print(f"  {note}")
    print(f"  {compared}: all agree")
    for interval in INTERVALS.values():
        if interval.name == "1m":
            candles, note = candles_1m, ""
        else:
            candles = resample(candles_1m, interval)
            minutes = candles_1m.volume.resample(interval.freq).count().loc[candles.index]
            partial = int((minutes < interval.delta / pd.Timedelta("1min")).sum())
            note = f", {partial} built from incomplete minutes"
        # Se reconstruye entera desde los zips en cada ejecución: se sustituye, no se fusiona.
        series = candles_to_bars(candles, inst, interval)
        replace_series(catalog, series)
        report_bars(series, interval, note)
    replace_series(catalog, funding)  # también se reconstruye entero desde los zips
    report_funding(funding)


def lost_minutes(
    catalog: ParquetDataCatalog, inst: Instrument, candles_1m: pd.DataFrame
) -> np.ndarray:
    """Los cierres (ns) de las velas de 1m que el catálogo ya guarda y al 1m nuevo le faltan.

    Binance se sustituye entero, no se fusiona: un listado que viniera sin algún mes (al
    principio, al final o en medio) dejaría el catálogo con menos historia, y el testigo solo
    mira lo que trae el 1m nuevo. Se leen solo los cierres, con pyarrow, sin construir una `Bar`
    por vela: con la historia de BTCUSDT, unos 30 MB y 2,5 s en total (medido el 2026-11-26).
    """
    folder = Path(catalog.path) / "data" / "bar" / str(bar_type(inst, INTERVALS["1m"]))
    files = sorted(str(f) for f in folder.glob("*.parquet"))
    if not files:
        return np.array([], dtype=np.int64)
    table = ds.dataset(files, format="parquet").to_table(columns=["ts_event"])
    # En int64 los dos: con uint64 frente a int64, numpy compararía en float y redondearía los ns.
    stored = table["ts_event"].to_numpy().astype(np.int64)
    closes = pd.DatetimeIndex(candles_1m.index + pd.Timedelta("1min")).as_unit("ns").asi8
    return stored[~np.isin(stored, closes)]


def shorter_warning(symbol: str, lost: np.ndarray) -> str:
    """Compone el aviso de que la ingesta de `symbol` paró porque el 1m nuevo trae menos minutos.

    :param lost: los cierres (ns) de los minutos que faltan (`lost_minutes`).
    """
    first, last = (
        pd.Timestamp(int(ns), tz="UTC") - pd.Timedelta("1min") for ns in (lost.min(), lost.max())
    )
    return (
        f"STOPPED: the new 1m of {symbol} lacks {len(lost):,} minutes the catalog already has "
        f"(opening {first:%Y-%m-%d %H:%M} to {last:%Y-%m-%d %H:%M}), so {symbol} was not written: "
        "replacing it would lose that history. Most likely Binance's listing came short (a month "
        "missing); run the ingest again later, and if it keeps happening, look at what "
        "data.binance.vision lists for those months."
    )


def ingest_binance_or_stop(
    catalog: ParquetDataCatalog,
    symbol: str,
    raw_dir: Path,
    state: binance_state.State,
    run: corrections.Run | None = None,
) -> str | None:
    """Hace `ingest_binance`, y convierte en aviso STOPPED un error al leer o al escribir.

    Así un par que falla no impide ingerir el otro ni Hyperliquid. Al leer, solo
    `binance.READ_ERRORS`: un error de programación (TypeError, KeyError…) sigue saliendo como
    siempre. Al escribir, cualquiera (`HalfWritten`): el aviso dice que el par quedó a medias. En
    los dos casos imprime antes la traza, porque `ValueError` es también el tipo de muchos fallos
    nuestros (pandas, numpy) y no puede pasar por un problema de Binance sin saber dónde fue.

    Lo que cambió en `binance-state/` se guarda acabe como acabe (las huellas nuevas, p. ej.: cada
    una es de un zip ya bajado y comprobado con su CHECKSUM).

    :returns: None si lo ha escrito; si no, el aviso de por qué paró.
    """
    run = run or corrections.Run(raw_dir, pd.Timestamp.now(tz="UTC"))
    try:
        return ingest_binance(catalog, symbol, raw_dir, state, run)
    except HalfWritten as e:
        traceback.print_exc()
        cause = e.__cause__
        warning = (
            f"STOPPED: the ingest of {symbol} failed while writing the catalog "
            f"({type(cause).__name__}: {cause}; traceback above). {symbol} IS HALF-WRITTEN: the "
            "series printed above are new and the rest old. Fix the cause and run the ingest "
            f"again before launching any backtest that reads {symbol}."
        )
        stop = corrections.Stop("half-written", warning, [f"{type(cause).__name__}: {cause}"])
        return stopped(run, symbol, [stop], warning)
    except binance.READ_ERRORS as e:
        traceback.print_exc()
        # El error puede traer texto de un zip (su nombre, una fila): en una línea (D-1).
        said = corrections.one_line(f"{type(e).__name__}: {e}")
        warning = (
            f"STOPPED: the ingest of {symbol} failed before writing anything ({said}; traceback "
            f"above), so {symbol} was not touched. Fix the cause and run it again."
        )
        keys = [e.key] if isinstance(e, binance.PinMismatch) else []
        data = {"accepted_before": accepted_before(run, e)}
        stop = corrections.Stop("error", warning, [said], keys, data)
        return stopped(run, symbol, [stop], warning)
    finally:
        save_state(state, symbol, run)


def accepted_before(run: corrections.Run, error: Exception) -> bool:
    """Dice si la huella de `data/raw` de un `PinMismatch` es una versión que se aceptó.

    Entonces la copia de `data/raw` puede ser la única de esa versión, y su expediente no ofrece
    apartarla (`resolve.options_for`).
    """
    if not isinstance(error, binance.PinMismatch):
        return False
    pin = binance.pin_path(run.raw_dir, error.key)
    local = binance.sha256_of(pin.read_text()) if pin.exists() else None
    return any(
        e.get("kind") in ("accepting", "accepted")
        and e.get("key") == error.key
        and e.get("published") == local
        for e in ledger.read(run.raw_dir / corrections.EVENTS)
    )


def save_state(state: binance_state.State, symbol: str, run: corrections.Run) -> None:
    """Guarda lo que `symbol` cambió en `binance-state/`, si algo, y lo dice.

    También lo que ya se guardó en cuanto se decidió (`binance_state.State`).
    """
    state.save()
    added, written = list(state.pins.added), list(state.written)
    state.pins.added.clear()
    state.pins.replaced.clear()
    state.written.clear()
    if added:
        print(f"{symbol}: pinned {len(added)} new zips (e.g. {added[0]})")
        run.log("pinned", symbol, keys=added)
    if written:
        print(
            f"{symbol}: changed {', '.join(str(p) for p in written)}; commit it, so that it "
            "outlives this disk and gives the same catalog on any machine"
        )


def witness_warning(symbol: str, problems: list[str]) -> str:
    """Compone el aviso de que la ingesta de `symbol` paró porque el testigo no cuadra."""
    return (
        f"STOPPED: the 1m of {symbol} does not agree with Binance's own 1h and 1d candles in "
        f"{len(problems)} places that its known exceptions do not explain, so {symbol} was not "
        "written to the catalog. Check each one against that day's trades: if the 1m is missing "
        f"trades, rebuild the day from them ({resolve.COMMAND} add-repair); if Binance's candle "
        f"is the wrong one, note it as an exception ({resolve.COMMAND} add-exception); "
        'docs/datos.md, "El testigo":\n  ' + "\n  ".join(problems)
    )


def republished_warning(
    symbol: str,
    changes: list[binance.Republication],
    complete: bool = True,
    while_settling: bool = False,
) -> str:
    """Compone el aviso de que la ingesta de `symbol` paró por zips que Binance ha republicado.

    :param complete: False si se dejó de leer en el último (`binance.Republished`): la lista
        puede ser más larga.
    :param while_settling: True si aparecieron al releer el par tras resolver otros.
    """
    short = (
        ""
        if complete
        else " This list may be short: reading stopped at the last one, whose zip is no longer "
        "stored, so the zips after it were not checked."
    )
    # Al resolver otros, lo que se pudo comprobar ya está aplicado (m6 del revisor).
    touched = (
        "what it had checked before is already applied (printed above)"
        if while_settling
        else "nothing stored was touched"
    )
    gone = (
        " Where only the pin is left there is nothing to compare the new zip with: accepting it "
        "means moving that pin away."
        if any(not change.kept for change in changes)
        else ""
    )
    return (
        f"STOPPED: Binance republished {len(changes)} zips of {symbol} that this PC pinned. The "
        f"new ones were not downloaded, {touched}, and {symbol} was not written "
        f"to the catalog.{short}{gone} A person decides what to do with them: the dossier below "
        'has the options (docs/datos.md, "Huella fija"):\n  '
        + "\n  ".join(str(change) for change in changes)
    )


class Source(NamedTuple):
    """Lo grabado por un servidor, visto desde `ingest_hyperliquid`."""

    name: str
    archive: Path
    fills: bool  # si no (está bloqueado), solo cuenta lo que quema (`ledger.burned`)


def ingest_hyperliquid(
    catalog: ParquetDataCatalog,
    archive: Path | None,
    official: dict[str, list[dict]] | None = None,
    now: pd.Timestamp | None = None,
    *others: Source,
) -> list[str]:
    """Añade al catálogo las velas que sirve hoy la API, las grabadas en `archive` y el funding.

    Lo grabado solo rellena huecos: la API gana al catálogo y el catálogo a lo
    grabado, así que una vela ya guardada nunca cambia por una grabación. Y de lo grabado, solo
    lo cuadrado con las velas oficiales en algún pull, en su primera versión cuadrada
    (`ledger.first_verified`); cada relleno se anota
    en `ledger.FILLS_LOG`. Las grabadas que no coinciden con la guardada se cuentan. Con
    `archive` None (lo grabado está bloqueado por un incidente), solo la API. Si ya se pidieron
    a la API para cuadrar lo grabado, `official` trae sus respuestas de `now`, y no se piden
    otra vez (el peso de API). De la API, solo lo cerrado hace `crosscheck.SETTLE`: Hyperliquid
    corrige a veces una vela recién cerrada, y la que saliera de la ventana antes de la siguiente
    ingesta se quedaría en el catálogo sin corregir.

    :param archive: el de SOUTH, el primero en rellenar.
    :param others: los demás servidores con `servers.Server.fills_catalog`, y el de SOUTH si está
        bloqueado. Los que rellenan (`Source.fills`) ponen solo lo que siga faltando tras los de
        antes, y lo anotan en su propio registro: revocar en uno no quita lo que rellenó otro. Pero
        lo que quema uno, aunque esté bloqueado, ya no lo rellena ninguno (`ledger.burned`): una
        NOTE dice cuántas velas y de quién. Uno sin `fills_catalog` no cuenta para nada.
    :returns: una línea por intervalo con velas grabadas distintas de las del catálogo (cuántas
        y un ejemplo), para avisar al final.
    """
    inst = asyncio.run(hyperliquid.instrument())
    replace_instrument(catalog, inst)
    print(f"{inst.id}:")
    differences = []
    known = [*([Source(servers.SOUTH.name, archive, True)] if archive else []), *others]
    burned = {source.name: ledger.burned(source.archive) for source in known}
    gone = set().union(*burned.values())
    sources_of = [(source.name, source.archive) for source in known if source.fills]
    verified: dict[str, dict[str, set[int]]] = {}
    held: set[tuple[str, int]] = set()  # las que tendría algún servidor y quemó otro
    for name, path in sources_of:
        verified[name] = {}
        for file, opens in ledger.first_verified(path).items():
            burnt = {t for t in opens if (file.split("/")[1], t) in gone}
            verified[name][file] = opens - burnt
            held |= {(file.split("/")[1], t) for t in burnt}
    left_out = dict.fromkeys(burned, 0)
    settled = (now or pd.Timestamp.now(tz="UTC")) - crosscheck.SETTLE
    for interval in INTERVALS.values():
        identifier = str(bar_type(inst, interval))
        stored = {b.ts_event: b for b in catalog.bars(bar_types=[identifier])}
        if official and now:
            api = hyperliquid.clean_candles(official[interval.name], interval, settled)
        else:
            api = hyperliquid.candles(interval, settled)
        api_bars = candles_to_bars(api, inst, interval) if len(api) else []
        from_api = {b.ts_event for b in api_bars}
        fills: list[Bar] = []
        for name, path in sources_of:
            from_server = recorded.candles(path, interval, verified[name])
            filled, differ = fill_gaps(from_server, inst, interval, stored, from_api)
            if filled:
                # Antes de escribirlos: un relleno sin anotar no se podría quitar tras un incidente.
                ledger.record_fills(
                    path,
                    now or pd.Timestamp.now(tz="UTC"),
                    identifier,
                    sources(filled, from_server, interval),
                )
                stored |= {b.ts_event: b for b in filled}  # el siguiente servidor ya no lo rellena
                fills += filled
            if differ:
                stored_bar, recorded_bar = differ[0]
                differences.append(
                    f"{'' if name == servers.SOUTH.name else f'{name} '}{interval.name}: "
                    f"{len(differ):,}, e.g. the one "
                    f"closing {pd.Timestamp(stored_bar.ts_event, tz='UTC'):%Y-%m-%d %H:%M}: "
                    f"catalog {ohlcv(stored_bar)}, recorded {ohlcv(recorded_bar)}"
                )
        step_ms = int(interval.delta / pd.Timedelta("1ms"))
        here = from_api | stored.keys()
        missing = {
            t for i, t in held if i == interval.name and (t + step_ms) * 1_000_000 not in here
        }
        for name, candles in burned.items():
            left_out[name] += sum((interval.name, t) in candles for t in missing)
        new = sorted([*api_bars, *fills], key=lambda b: b.ts_event)
        if not new and not stored:
            print(f"  {interval.name:>3}: no closed candles yet")
            continue
        series = upsert(catalog, Bar, identifier, new)
        report_bars(series, interval, f", {len(fills):,} filled in from the server's recordings")
    report_funding(ingest_hyperliquid_funding(catalog, inst))
    for name, count in left_out.items():
        if count:
            print(
                f"NOTE: {count:,} candles missing from the catalog were not filled in, though "
                f"another server recorded them: the first {name} brought were revoked or ignored, "
                'and that loses them for every server (docs/datos.md, "Lo de north")',
                file=sys.stderr,
            )
    return differences


def fill_gaps(
    candles: pd.DataFrame,
    inst: Instrument,
    interval: Interval,
    stored: dict[int, Bar],
    from_api: set[int],
) -> tuple[list[Bar], list[tuple[Bar, Bar]]]:
    """Separa las velas grabadas en las que rellenan un hueco y las que difieren de la guardada.

    Las que también da la API no cuentan: manda la API.

    :returns: las barras que rellenan huecos, y los pares (guardada, grabada) que no coinciden.
    """
    fills: list[Bar] = []
    differ: list[tuple[Bar, Bar]] = []
    for bar in candles_to_bars(candles, inst, interval) if len(candles) else []:
        if bar.ts_event in from_api:
            continue
        old = stored.get(bar.ts_event)
        if old is None:
            fills.append(bar)
        elif ohlcv(old) != ohlcv(bar):
            differ.append((old, bar))
    return fills, differ


def sources(fills: list[Bar], candles: pd.DataFrame, interval: Interval) -> dict[str, list[int]]:
    """Agrupa los cierres (en ms) de `fills` por el archivo grabado del que sale cada uno.

    :param candles: las velas grabadas de donde salen, con su columna `file` (`recorded.candles`).
    """
    step_ms = int(interval.delta / pd.Timedelta("1ms"))
    opens = pd.DatetimeIndex(candles.index).as_unit("ms").asi8
    files = dict(zip(opens, candles["file"], strict=True))
    by_file: dict[str, list[int]] = {}
    for bar in fills:
        close_ms = bar.ts_event // 1_000_000
        by_file.setdefault(files[close_ms - step_ms], []).append(close_ms)
    return by_file


def ohlcv(bar: Bar) -> str:
    """Resume una barra como `O/H/L/C V`, para comparar y para avisar."""
    return f"{bar.open}/{bar.high}/{bar.low}/{bar.close} {bar.volume}"


def ingest_hyperliquid_funding(
    catalog: ParquetDataCatalog, inst: Instrument
) -> list[FundingRateUpdate]:
    """Pide a Hyperliquid el funding que falta en el catálogo y lo fusiona con el guardado.

    Pide desde un día antes del último registro guardado, no toda la historia, que son decenas de
    páginas y rozan el límite de peticiones de la API. El día repetido hace que el intervalo de los
    registros nuevos salga, como en una descarga completa, de su separación con el anterior; el
    primero pedido, que no tiene anterior, no se guarda.

    :returns: la serie fusionada.
    """
    stored = catalog.query(FundingRateUpdate, identifiers=[inst.id.value])
    start_ms = 0
    if stored:
        last_ms = max(u.ts_event for u in stored) // 1_000_000
        start_ms = max(0, last_ms - FUNDING_OVERLAP_MS)
    updates = hyperliquid.funding_updates(hyperliquid.funding_history(start_ms), inst)
    if start_ms:
        # El primero pedido solo es el ancla: no tiene anterior, así que su intervalo es una
        # suposición, y el guardado, deducido con su anterior, es el bueno.
        updates = updates[1:]
    return upsert(catalog, FundingRateUpdate, inst.id.value, updates)


def report_funding(series: list[FundingRateUpdate]) -> None:
    """Imprime el resumen del funding: registros, intervalos de pago y huecos."""
    by_interval = pd.Series([u.interval for u in series]).value_counts().sort_index()
    spacing_h = (pd.Series([u.ts_event for u in series]).diff().dropna() / 3.6e12).round()
    holes = int((~spacing_h.isin([u.interval // 60 for u in series])).sum())
    first, last = (pd.Timestamp(u.ts_event, tz="UTC") for u in (series[0], series[-1]))
    print(
        f"  funding: {len(series):,} records {first:%Y-%m-%d %H:%M} -> {last:%Y-%m-%d %H:%M}, "
        + ", ".join(f"{n:,} every {m // 60}h" for m, n in by_interval.items())
        + f", {holes} gaps"
    )


def symlink_in(path: Path) -> Path | None:
    """Devuelve el primer symlink por el que pasa `path` (relativo, desde el directorio actual).

    Mira cada tramo tal como está escrito, sin resolver los `..`: en `mid/../catalog`, `mid`
    puede ser un symlink, y entonces el `..` sale de su destino y no del directorio actual.
    """
    absolute = path.absolute()
    return next((p for p in [absolute, *absolute.parents] if p.is_symlink()), None)


def refuse_symlinked(paths: Iterable[Path], what: str) -> None:
    """Para si alguna de `paths` pasa por un symlink (`symlink_in`).

    En un worktree, data/ es un symlink al catálogo del principal: escribir desde allí, con código
    aún sin revisar, tocaría el único catálogo, cuya historia de Hyperliquid no se puede volver a
    descargar.

    :param what: quién escribiría, para el mensaje ("this ingest").
    :raises SystemExit: con el symlink y cómo forzarlo (--allow-symlinked-data).
    """
    for path in paths:
        if link := symlink_in(path):
            raise SystemExit(
                f"{path} goes through the symlink {link} -> {os.readlink(link)}, so {what} "
                "would write into another copy's data (a worktree's data/ is the main one's). "
                "Run it there, or pass --allow-symlinked-data if that is what you mean."
            )


def pull_from_server(
    tar: Path, archive: Path, now: pd.Timestamp, server: servers.Server = servers.SOUTH
) -> tuple[dict[str, pd.Timestamp], dict[str, list[dict]], bool]:
    """Guarda como evidencia el tar traído del servidor, lo comprueba, lo cuadra y copia lo nuevo.

    Las horas del mark que trae se copian crudas, sin cuadrarlas con nada (no hay con qué) y sin
    ingerirlas. De un pull aceptado, además, avisa si al PC le faltan horas del mark que ya trajo
    (`missing_marks`).

    Antes de abrirlo, pide las velas oficiales y compara el reloj del PC con el de la API. Un
    incidente (`recorded.Suspicious`, también velas que no cuadran con las oficiales) bloquea lo
    grabado y sale con 6; un fallo inocente (`recorded.Incomplete`, también no poder pedir las
    oficiales o el reloj del PC desviado), con 5. En los dos casos no se importa nada de ese
    tar. Que una vela ya fijada deje de cuadrar (Hyperliquid la ha cambiado) solo da una nota, y
    los archivos ignorados al desbloquear (`ledger.ignored`) ni se miran ni se copian.
    Cada pull, acabe como acabe, se anota en `ledger.PULLS_LOG` (de uno aceptado, también qué se
    cuadró). De north, el tar trae solo lo nuevo y un manifiesto de todo (`delta`): si una copia
    del PC ya no es la que se trajo, sale con 9 (`PC_COPY_STOP`), sin bloquear ni importar nada.
    Después se poda `pulls/` (`quarantine.prune`): todo al acabar un pull limpio, tras copiar lo
    nuevo; solo los incompletos anteriores tras uno incompleto; nada tras un incidente.

    :param server: el servidor del que viene; `archive` es el suyo.
    :returns: el `fin` más reciente de cada intervalo en el tar, las velas oficiales de `now`, y si
        north dice que no pudo listar `marks/` (en SOUTH lo dice el código de ssh, al script).
    """
    lacking = missing_marks(archive)
    evidence = quarantine.store_pull(tar, archive, now)
    print(f"server recordings: kept untouched as {evidence}")
    try:
        # Antes de mirar el tar: con el reloj del PC mal, un `fin` honrado parecería futuro.
        official = official_candles(now)
        if server is servers.SOUTH:
            pull = recorded.read_tar(evidence, now, ledger.ignored(archive))
        else:
            pull = delta.read(evidence, now, archive, server, ledger.ignored(archive))
        pinned = ledger.pinned_candles(ledger.pinned(archive), pull.members, pull.candles)
        coverage = crosscheck.verify(pull.candles, official, now, pinned, pull.starts)
        skip = ledger.revoked(archive) | pull.ignored
        sent = pull.members.keys() if pull.sent is None else pull.sent
        brought = {name: pull.members[name] for name in sent}
        new = recorded.import_files(evidence, brought, archive, skip)
    except recorded.Suspicious as e:
        # Sin podar: tras un incidente, los tars anteriores pueden decir cuándo empezó.
        files = e.files if isinstance(e, crosscheck.Mismatch) else None
        ledger.record_failed(archive, now, evidence, "incident", str(e), files)
        quarantine.block(archive, str(e), evidence, now)
        print(incident_warning(str(e), evidence, server), file=sys.stderr)
        raise SystemExit(6) from None
    except recorded.Incomplete as e:
        ledger.record_failed(archive, now, evidence, "incomplete", str(e))
        # Solo los incompletos anteriores: un servidor que corta a propósito podría mandar 1 GB
        # cada vez. Los aceptados se podan al acabar un pull limpio.
        quarantine.prune(archive, ("incomplete",))
        print(
            f"WARNING: the pull is incomplete, nothing imported: {e}. Not a security problem "
            "(a cut connection, usually): pull again.",
            file=sys.stderr,
        )
        streak = quarantine.incomplete_streak(archive)
        if streak >= quarantine.INCOMPLETE_STREAK:
            print(
                f"WARNING: {streak} incomplete pulls in a row. Once is a cut connection; this "
                "often, look at the server and its journal: a compromised one could be cutting "
                "the transfer on purpose so that nothing is ever checked (docs/servidor.md).",
                file=sys.stderr,
            )
        raise SystemExit(5) from None
    except delta.PcCopyError as e:
        ledger.record_failed(archive, now, evidence, "pc_copy", str(e))
        quarantine.prune(archive, ("incomplete",))  # cada reintento guarda otro tar
        print(
            f"STOPPED: nothing imported, because of this PC and not of the server: {e}. Something "
            "happened to that file here after it was brought (a disk error, a hand edit), and "
            "without it the new recordings cannot be checked. Restore it from a copy, or move it "
            "away and pull again: the server sends it again, and it has to be the same "
            '(docs/datos.md, "Lo de north").',
            file=sys.stderr,
        )
        raise SystemExit(PC_COPY_STOP) from None
    pull.candles.clear()  # ya cuadradas; con un año de north ocupan cientos de MB
    verified = {interval: cov.sources for interval, cov in coverage.items()}
    removed = ledger.record_accepted(
        archive,
        now,
        evidence,
        pull.members,
        verified,
        pull.listed,
        marks_unread=pull.marks_unread,
        left_out=pull.odd_about,
    )
    quarantine.prune(archive)
    print("server recordings, checked against the official candles:")
    for interval, cov in coverage.items():
        print(f"  {interval:>3}: {cov}")
    marks = [name for name in new if recorded.is_mark(name)]
    print(f"server recordings: {len(new) - len(marks)} new files copied to {archive}")
    if marks or pull.has_marks:
        span = f", {recorded.mark_span(marks)}" if marks else ""
        print(f"server marks: {len(marks)} new hour files copied to {archive / 'marks'}{span}")
    if pull.odd:
        print(odd_warning(pull.odd), file=sys.stderr)
    if waiting := len((pull.listed or set()) - pull.members.keys() - pull.odd.keys()):
        print(f"server marks: {waiting} more hour files wait for the next --pull")
    if pull.ignored:
        print(
            f"server recordings: {len(pull.ignored)} files left out, ignored when unblocking "
            f"(e.g. {min(pull.ignored)})"
        )
    for cov in coverage.values():
        for change in cov.changes:
            print(f"NOTE: {change}", file=sys.stderr)
    if removed:
        # Inocente tras un uninstall --purge; si no, el servidor ha borrado algo. El PC guarda
        # su copia, así que no se pierde nada.
        print(
            f"NOTE: the server no longer has {len(removed)} files the last pull brought, e.g. "
            f"{removed[0]}; an honest recorder never deletes them (only uninstall --purge does). "
            f"This PC keeps its copies.",
            file=sys.stderr,
        )
    warn_missing_marks(lacking, missing_marks(archive), archive)
    if not server.fills_catalog:
        print(
            f"{server.name}: kept and checked, but none of it goes into the catalog yet "
            '(docs/datos.md, "Lo de north")'
        )
    return pull.newest, official, pull.marks_unread


def odd_warning(odd: dict[str, str]) -> str:
    """Compone el aviso de los extras de north que no se importan (`recorded.Pull.odd`)."""
    shown = [f"{name}: {why}" for name, why in sorted(odd.items())[:ODD_SHOWN]]
    more = [f"and {len(odd) - ODD_SHOWN} more"] if len(odd) > ODD_SHOWN else []
    return (
        f"WARNING: {len(odd)} files (funding, meta or fees) do not have the expected shape and "
        "were not imported; the rest of the pull was. Usually Hyperliquid changed its answer. They "
        "stay on the server, and each --pull will ask for them and say this again until "
        "src/cayiforge/data/extras.py takes them:\n  " + "\n  ".join([*shown, *more])
    )


def missing_marks(archive: Path) -> dict[str, str]:
    """Las horas del mark que el registro da por traídas y no están en el PC como llegaron.

    En `marks/` o, apartadas por una revocación, en `revoked/marks/`. Solo mira el tamaño, que es
    barato; el sha256 lo comprueba `uninstall --purge` antes de borrar las del servidor. El PC es
    la otra copia del mark, y nada más vigila que siga ahí.

    :returns: por nombre, qué le pasa ("missing", o su tamaño frente al traído).
    """
    found = {}
    for name, (size, _) in ledger.known(archive).items():
        if not recorded.is_mark(name):
            continue
        copies = [p for p in (archive / name, archive / quarantine.REVOKED / name) if p.exists()]
        sizes = [p.stat().st_size for p in copies]
        if not sizes:
            found[name] = "missing"
        elif size not in sizes:
            found[name] = f"{sizes[0]} bytes, brought with {size}"
    return found


def warn_missing_marks(before: dict[str, str], after: dict[str, str], archive: Path) -> None:
    """Avisa de las horas del mark que faltaban al empezar el pull y de las que aún faltan."""
    back = sorted(set(before) - set(after))
    if back:
        print(
            f"NOTE: {len(back)} mark hours were missing from this PC and the server sent them "
            f"again (e.g. {back[0]})",
            file=sys.stderr,
        )
    if after:
        name = min(after)
        print(
            f"WARNING: {len(after)} mark hours this PC brought are missing from {archive / 'marks'}"
            f" or changed size (e.g. {name}: {after[name]}). The server is the only other copy: "
            "each --pull asks it again for the missing ones it still has, but one that changed "
            "size stays as it is. Restore them from the backup, if there is one (docs/servidor.md, "
            '"Desinstalar"), and do not uninstall --purge meanwhile.',
            file=sys.stderr,
        )


def official_candles(now: pd.Timestamp) -> dict[str, list[dict]]:
    """Pide a la API las velas oficiales con que se cuadra lo grabado (`crosscheck.OFFICIAL`).

    Y comprueba que el reloj del PC va con el de la API (su `Date`; sin él, no se puede): con él
    se decide qué `fin` es futuro y qué vela está cerrada.

    :raises recorded.Incomplete: si no se pueden pedir o no son velas (sin ellas no se puede
        cuadrar), o si el reloj del PC se aparta más de `recorded.MAX_CLOCK_SKEW`.
    """
    try:
        official = {o: hyperliquid.raw_candles(INTERVALS[o], now) for o in crosscheck.OFFICIAL}
        api_now = hyperliquid.api_time()
    # OSError: URLError, HTTPError y TimeoutError lo son. ValueError: un JSON roto.
    except (OSError, http.client.HTTPException, ValueError) as e:
        reason = f"could not get the official candles to check against ({e!r:.200})"
        raise recorded.Incomplete(reason) from e
    for name, rows in official.items():
        if not candle_list(rows):
            raise recorded.Incomplete(
                f"the API's answer for the official {name} candles is not a list of candles: "
                f"{rows!r:.200}"
            )
    if api_now is None:
        print("NOTE: the API sent no Date, so this PC's clock was not checked", file=sys.stderr)
    skew = pd.Timestamp.now(tz="UTC") - api_now if api_now is not None else pd.Timedelta(0)
    if abs(skew) > recorded.MAX_CLOCK_SKEW:
        raise recorded.Incomplete(
            f"this PC's clock is {skew.total_seconds():+.0f} s off the API's: set it right (NTP) "
            "and pull again; with it the PC decides which recordings are from the future"
        )
    return official


def candle_list(rows: object) -> bool:
    """Dice si `rows` es una respuesta de `candleSnapshot`: velas con lo que mira el cuadre."""
    return isinstance(rows, list) and all(
        isinstance(c, dict)
        and type(c.get("t")) is int
        and all(isinstance(c.get(k), str) for k in "ohlcv")
        for c in rows
    )


def incident_warning(reason: str, evidence: Path, server: servers.Server) -> str:
    """Compone el aviso de posible manipulación del servidor."""
    bar = "=" * 98
    flag = server_flag(server)
    return (
        f"{bar}\n"
        "POSSIBLE TAMPERING ON THE SERVER: what it sent is not what an honest recorder sends.\n"
        f"  Found: {reason}\n"
        f"  Evidence, kept untouched and read-only: {evidence}\n"
        "  Nothing from this pull was imported. Everything recorded on the server is now BLOCKED:\n"
        "  --pull and the ingest refuse it until someone checks the server and runs\n"
        f'  scripts/record-hyperliquid.sh --unblock{flag} (docs/servidor.md, "Modelo de amenaza"). '
        "If it\n"
        "  was real, first take out what earlier pulls filled in:\n"
        f"  scripts/record-hyperliquid.sh --revoke-since <date>{flag}\n"
        "  Meanwhile, record from the API alone: scripts/record-hyperliquid.sh (without --pull).\n"
        f"{bar}"
    )


def server_flag(server: servers.Server) -> str:
    """Lo que hay que añadir a las órdenes que se sugieren para que vayan con `server`."""
    return "" if server is servers.SOUTH else f" --server {server.name}"


def utc(text: str) -> pd.Timestamp:
    """Lee una fecha u hora; sin zona, en UTC."""
    when = pd.Timestamp(text)
    return when.tz_localize("UTC") if when.tzinfo is None else when.tz_convert("UTC")


def main() -> None:
    """Ingesta las fuentes pedidas, con el catálogo bloqueado mientras tanto."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--source", choices=["binance", "hyperliquid", "all"], default="all")
    parser.add_argument("--catalog", type=Path, default=Path("data/catalog"))
    parser.add_argument("--raw", type=Path, default=Path("data/raw"), help="caché de descargas")
    parser.add_argument(
        "--state",
        type=Path,
        default=binance_state.STATE_DIR,
        help="lo que la ingesta de Binance fija en el repo (huellas, días rehechos, excepciones)",
    )
    caps = corrections.Limits()
    parser.add_argument(
        "--max-republished",
        type=int,
        default=caps.republished,
        help=f"zips republicados de Binance en {caps.window.days} días antes de parar (los de "
        "ingestas anteriores cuentan)",
    )
    parser.add_argument(
        "--max-trades-days",
        type=int,
        default=caps.trades_days,
        help="días de trades de Binance que bajar para comprobar, por ingesta",
    )
    parser.add_argument(
        "--max-trades-mb",
        type=int,
        default=caps.trades_bytes // 1_000_000,
        help="MB de trades de Binance que bajar para comprobar, por ingesta",
    )
    parser.add_argument(
        "--min-free-gb",
        type=float,
        default=caps.free_bytes / 1e9,
        help="GB que tienen que quedar libres en el disco tras bajar de Binance",
    )
    parser.add_argument(
        "--recorded-tar",
        type=Path,
        help="tar con lo grabado en el servidor; se copia antes a <raw>/hyperliquid",
    )
    parser.add_argument(
        "--unblock",
        action="store_true",
        help="desbloquear lo grabado en el servidor tras un incidente (pide confirmación)",
    )
    parser.add_argument(
        "--ignore",
        action="append",
        default=[],
        metavar="FILE",
        help="con --unblock: ignorar ese archivo grabado (candles/<intervalo>/<fin>.json.gz) de "
        "un tramo que no cuadró en el último incidente; se puede repetir",
    )
    parser.add_argument(
        "--revoke-since",
        type=utc,
        metavar="DATE",
        help="quitar lo que rellenaron los pulls desde DATE (UTC) tras un incidente (pide "
        "confirmación)",
    )
    parser.add_argument(
        "--server",
        choices=list(servers.SERVERS),
        default=servers.SOUTH.name,
        help="de qué servidor es lo de --recorded-tar, --unblock o --revoke-since",
    )
    parser.add_argument(
        "--allow-symlinked-data",
        action="store_true",
        help="escribir aunque --catalog o --raw pasen por un symlink (el data/ de un worktree)",
    )
    args = parser.parse_args()
    if args.recorded_tar and args.source == "binance":
        parser.error("--recorded-tar is for --source hyperliquid or all")
    if args.ignore and not args.unblock:
        parser.error("--ignore goes with --unblock")
    server = servers.SERVERS[args.server]
    asks_server = args.recorded_tar or args.unblock or args.revoke_since is not None
    if server is not servers.SOUTH and not asks_server:
        parser.error("--server goes with --recorded-tar, --unblock or --revoke-since")
    if not args.allow_symlinked_data:
        refuse_symlinked((args.catalog, args.raw), "this ingest")
    # Absoluta: ParquetDataCatalog es un singleton por argumentos (Nautilus 1.231.0), y con la
    # misma ruta relativa devolvería el de la primera vez, resuelto con el directorio de entonces.
    catalog = ParquetDataCatalog(str(args.catalog.absolute()))
    archives = {name: s.archive(args.raw / "hyperliquid") for name, s in servers.SERVERS.items()}
    archive = archives[server.name]
    marks_unread = False
    stale: list[str] = []
    differences: list[str] = []
    stopped: list[str] = []
    with locked(catalog):
        now = pd.Timestamp.now(tz="UTC")
        if args.unblock:
            quarantine.unblock(
                archive, now, ignore=args.ignore, catalog=catalog, server=server.name
            )
            return
        if args.revoke_since is not None:
            quarantine.revoke_since(catalog, archive, args.revoke_since, now, server=server.name)
            return
        if (reason := quarantine.blocked(archive)) and args.recorded_tar:
            print(f"BLOCKED: not pulling from the server after an incident:\n{reason}"
                  f"Check the server, then scripts/record-hyperliquid.sh --unblock"
                  f"{server_flag(server)}",
                  file=sys.stderr)  # fmt: skip
            raise SystemExit(6)
        south = archives[servers.SOUTH.name]
        reason = quarantine.blocked(south)
        official: dict[str, list[dict]] = {}
        if args.recorded_tar:
            newest, official, marks_unread = pull_from_server(
                args.recorded_tar, archive, now, server
            )
            stale = recorded.stale(newest, now, server.stale_after, server.intervals)
        if args.source in ("binance", "all"):
            try:
                state = binance_state.State.load(args.state)
            except ValueError as e:
                raise SystemExit(str(e)) from None
            if changes := binance_state.uncommitted(args.state):
                print(
                    f"NOTE: {args.state} has {len(changes)} changes nobody committed (e.g. "
                    f"{changes[0].strip()}), from an earlier ingest or resolve: commit them, or a "
                    "git checkout, stash or reset would undo them",
                    file=sys.stderr,
                )
            if note := corrections.unlogged_warning(args.raw):
                print(note, file=sys.stderr)
            limits = corrections.Limits(
                republished=args.max_republished,
                trades_bytes=args.max_trades_mb * 1_000_000,
                trades_days=args.max_trades_days,
                free_bytes=int(args.min_free_gb * 1e9),
            )
            run = corrections.Run(args.raw, now, limits)
            for symbol in binance.SYMBOLS:
                if warning := ingest_binance_or_stop(catalog, symbol, args.raw, state, run):
                    # También ahora: si después falla Hyperliquid, el del final no se vería.
                    print(warning, file=sys.stderr)
                    stopped.append(warning)
        # Los demás que rellenan. Sin `fills_catalog`, nada de lo que diga su registro cuenta.
        others: list[Source] = []
        left_out: list[str] = []
        for name, other in servers.SERVERS.items():
            if other is servers.SOUTH or not other.fills_catalog:
                continue
            why = quarantine.blocked(archives[name])
            others.append(Source(name, archives[name], not why))
            if why:
                left_out.append(f"NOTE: {name}'s recordings were left out, blocked since:\n{why}")
        if others and reason:  # bloqueado, SOUTH no rellena, pero lo que quemó cuenta para ellos
            others.insert(0, Source(servers.SOUTH.name, south, False))
        if args.source in ("hyperliquid", "all"):
            differences = ingest_hyperliquid(
                catalog, None if reason else south, official, now, *others
            )
            for note in left_out:
                print(note, file=sys.stderr)
    if reason and args.source != "binance":
        print(f"NOTE: the server's recordings were left out, blocked since:\n{reason}",
              file=sys.stderr)  # fmt: skip
    # Al final, para que sea lo último que se ve (los STOPPED, por segunda vez).
    if differences:
        print(
            "NOTE: some candles recorded on the server differ from the catalog's, which were "
            "kept (recordings only fill gaps):\n  " + "\n  ".join(differences),
            file=sys.stderr,
        )
    for warning in stopped:
        print(warning, file=sys.stderr)
    if marks_unread:
        print(
            "WARNING: ops could not list /var/lib/hl-recorder/marks on the server, so no mark came "
            "and nothing was checked about the hours brought before: check its permissions "
            "(docs/servidor.md). The rest did come.",
            file=sys.stderr,
        )
    # Sustituye a una notificación del servidor.
    if stale:
        print(
            "WARNING: the server has stopped recording; check it before the API window (1m: "
            "about 3.5 days) loses what is missing:\n  " + "\n  ".join(stale),
            file=sys.stderr,
        )
        raise SystemExit(4)
    if stopped:
        raise SystemExit(BINANCE_STOP)
    if marks_unread:
        raise SystemExit(MARKS_UNREAD)


if __name__ == "__main__":
    main()
