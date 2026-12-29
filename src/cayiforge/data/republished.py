"""Un zip que Binance ha republicado: qué se acepta solo, qué se rechaza y qué para.

La versión nueva se baja aparte, a `<raw>/republished/`, con su CHECKSUM, sin tocar la guardada, y
las dos se comparan por marca de tiempo (los trades, por `id`), nunca por posición: la única
republicación real medida (los `metrics` de liqmap) trae las mismas marcas desordenadas.
- Mismo contenido: se acepta.
- Velas de 1m que cambian: por cada día que cambia, sus trades agregados a 1m. Si el nuevo
  coincide con ellos en todos esos días, se acepta (A-1 = a); si el viejo coincidía en todos y el
  nuevo no, se rechaza y se sigue con el viejo; si no, para.
- Funding: se acepta si coincide pago a pago (hora al milisegundo y tasa) con la API pública de
  Binance (`/fapi/v1/fundingRate`), y el intervalo de cada pago con su separación del anterior
  (F-2' = b).
- Trades: se aceptan si conservan idénticas todas las operaciones de antes y solo añaden (F-2' =
  b), y si con ellos el testigo de ese día no sale peor ni cambia una excepción (la salvaguarda
  del coordinador). Si no, para.
- Velas de 1h o 1d del testigo: se aceptan si no pierden ninguna vela y, con ellas, el testigo
  da en ese mes las mismas diferencias o menos y ninguna nueva; una diferencia que deja de darse
  sin ser una excepción, solo si los trades de su día dan su 1m. Una excepción
  que deja de darse se quita de `binance-state/exceptions.json`. Si no, para.
Lo aceptado pasa a su sitio y el viejo, a `<raw>/superseded/<hora>-<sha8>/`, nunca borrado ni
pisado, y la huella del repo cambia; lo rechazado, a `<raw>/rejected/<hora>-<sha8>/`, y su
sha256, a `binance-state/rejected.txt`, para que la ingesta siga con el guardado sin volver a
pararse por él (`zip_versions.aside_path`).
"""

import hashlib
import json
import re
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pandas as pd

from cayiforge.data import binance, binance_state, ledger, witness
from cayiforge.data.corrections import (
    EVENTS,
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
from cayiforge.data.zip_versions import (
    aside_path,
    changed_days,
    day_of,
    download_new,
    funding_table,
    kind_of,
    klines,
    rename_new,
    same_content,
    staged_path,
    swap_in,
    trades_table,
    witness_interval,
)

API_URL = "https://fapi.binance.com/fapi/v1/fundingRate"
# El porqué de aceptar una versión que trae lo mismo que se lee (`same_content`): de unas velas,
# solo OHLCV; el número de operaciones y los volúmenes en USDT pueden cambiar (m2 del revisor).
SAME = {
    "1m": "same open, high, low, close and volume as the stored one, by timestamp (the other "
    "columns, which the ingest does not read, may differ)",
    "witness": "same open, high, low, close and volume as the stored one, by timestamp (the "
    "other columns, which the ingest does not read, may differ)",
    "trades": "the same trades as the stored one, by id",
    "funding": "the same payments as the stored one, by time",
}
API_LIMIT = 1000  # filas por petición de la API; un mes de pagos horarios son 744


@dataclass
class Settling:
    """Lo que necesitan las reglas de este módulo para resolver los zips republicados de un par.

    Cada regla anota en `outcome` lo que para el par (`stops`) y lo que resolvió (`notes`).
    """

    symbol: str
    reading: Reading
    cache: binance.Cache
    state: binance_state.State
    run: Run
    outcome: Outcome
    # Los días cuyo 1m se ha comprobado con sus trades en esta ingesta (`confirm_days`).
    confirmed: set[pd.Timestamp] = field(default_factory=set)


def settle_republished(
    symbol: str,
    reading: Reading,
    cache: binance.Cache,
    state: binance_state.State,
    run: Run,
) -> Outcome:
    """Decide qué hacer con cada zip que `cache` apuntó como republicado, y lo aplica.

    Antes de bajar nada, el tope de republicados (`too_many`). Después, en dos vueltas:
    - cada versión nueva se baja y se mira sola: mismo contenido, 1m (`settle_1m`), funding
      (`settle_funding`) y si unos trades solo añaden (`only_adds`);
    - lo que necesita el 1m ya resuelto: los trades, con la salvaguarda del testigo
      (`settle_trades`), y el 1h y el 1d (`settle_witness_zips`), con el testigo del 1m final.

    Lo que se acepta o se rechaza queda aplicado (archivos en su sitio y `state` al día) aunque
    otro zip pare el par. Si algo aceptado cambia lo que se lee, `Outcome.changed_data`: quien
    llama tiene que volver a leer el par.
    """
    settling = Settling(symbol, reading, cache, state, run, Outcome())
    changes = list(cache.republished)
    if too_many(settling, changes):
        return settling.outcome
    new: dict[str, tuple[binance.Republication, bytes]] = {}
    for change in changes:
        try:
            new[change.key] = change, download_new(change, run)
        except CapReached as e:
            stop_at_cap(settling, e, [change.key], what=f"{change.key} was not downloaded: ")
        except binance.READ_ERRORS as e:
            stop_republished(
                settling,
                change,
                f"its new version could not be downloaded: {type(e).__name__}: {e}",
            )
    accepted_1m: dict[str, bytes] = {}
    trades: dict[str, tuple[binance.Republication, bytes]] = {}
    witness_zips: dict[str, tuple[binance.Republication, bytes]] = {}
    for key, (change, data) in new.items():
        old = (cache.raw_dir / key).read_bytes()
        kind = kind_of(key)
        try:
            same = same_content(kind, key, old, data)
        except binance.READ_ERRORS as e:  # p. ej. un zip que cuadra con su CHECKSUM y no se abre
            stop_republished(
                settling, change, f"its new version could not be read: {type(e).__name__}: {e}"
            )
            continue
        if same:
            accept(settling, change, SAME[kind], changes_data=False)
        elif kind == "1m":
            settle_1m(settling, change, old, data, accepted_1m)
        elif kind == "funding":
            settle_funding(settling, change, old, data)
        elif kind == "trades":
            if only_adds(settling, change, old, data):
                trades[key] = change, data
        else:
            witness_zips[key] = change, data
    # El 1m con lo aceptado, y lo que encuentra el testigo con él, frente al 1h y el 1d de antes.
    candles, found = reading.candles, reading.found
    if trades:
        candles, found = settle_trades(settling, trades, accepted_1m)
    elif accepted_1m:
        candles, found = reread(settling, accepted_1m)
    if witness_zips:
        settle_witness_zips(settling, witness_zips, candles, found)
    # Los trades que se leen para comprobar el 1m (`trades_1m`) pasan por `cache`, y pueden ser
    # otros republicados: esos no se han mirado.
    for change in cache.republished[len(changes) :]:
        stop_republished(
            settling, change, "it was found while checking the others; run the ingest again"
        )
    return settling.outcome


def too_many(settling: Settling, changes: list[binance.Republication]) -> bool:
    """Apunta los republicados de ahora y dice si pasan del tope de la ventana (y entonces para).

    Cuenta los distintos (clave y sha256 nuevo) de esta ingesta y de las anteriores en la ventana
    del tope: un evento en masa llega a trozos, y por ingesta se resolvería entero sin parar. Las
    anteriores, de `binance-state/republications.txt` (en git: perder `data/raw` no pone la cuenta
    a cero; Cayi, C-4 = b) y del registro de `data/raw`. Las nuevas se apuntan en los dos, y
    `binance-state/` se guarda en el acto.
    """
    run, state = settling.run, settling.state
    recent = run.recent_republished() | state.republished_since(run.now - run.limits.window)
    for change in changes:
        if (change.key, change.published) not in recent:
            run.log(
                "republished",
                settling.symbol,
                key=change.key,
                pinned=change.pinned,
                published=change.published,
            )
            state.note("republished", change.key, change.published, run.now)
    state.save()
    total = recent | {(c.key, c.published) for c in changes}
    limit = settling.run.limits.republished
    if len(total) <= limit:
        return False
    days = settling.run.limits.window.days
    stop_at_cap(
        settling,
        CapReached(
            f"Binance republished {len(total)} zips in the last {days} days, more than {limit}: "
            "nothing was downloaded to check them",
            "republished",
        ),
        [c.key for c in changes],
        [f"{len(changes)} of them in this ingest of {settling.symbol}", *map(str, changes)],
    )
    return True


def accept(
    settling: Settling,
    change: binance.Republication,
    why: str,
    changes_data: bool = True,
    drops: tuple[binance_state.CandleKey, ...] = (),
) -> dict[binance_state.CandleKey, binance_state.KnownException]:
    """Pone en su sitio la versión nueva de un zip y aparta la vieja, y cambia su huella.

    La vieja, con su huella, va a su carpeta de `<raw>/superseded/` (`aside_path`): nunca se
    borra ni se pisa. Lo hace `put_in_place`, que guarda `binance-state/` en el acto.

    :param changes_data: False si las dos traen lo mismo: no hace falta releer el par.
    :param drops: las excepciones del testigo que deja de dar (un 1h o un 1d), que se quitan a
        la vez.
    :returns: las excepciones quitadas.
    """
    keep = aside_path(
        settling.cache.raw_dir, "superseded", change.key, change.pinned, settling.run.now
    )
    dropped = put_in_place(
        settling.run, settling.state, settling.symbol, change, why, keep, drops=list(drops)
    )
    settling.outcome.changed_data |= changes_data
    settling.outcome.notes.append(f"accepted the republished {change.key}: {why}")
    return dropped


def put_in_place(
    run: Run,
    state: binance_state.State,
    symbol: str,
    change: binance.Republication,
    why: str,
    keep: Path,
    drops: list[binance_state.CandleKey] | None = None,
    **extra: object,
) -> dict[binance_state.CandleKey, binance_state.KnownException]:
    """Acepta la versión nueva de un zip, ya bajada aparte en `republished/`, a prueba de cortes.

    Un corte se termina en la siguiente ingesta (`finish_interrupted`). En este orden: la
    intención en el registro (`accepting`, con lo necesario para terminarla), los archivos
    (`zip_versions.swap_in`), `binance-state/` guardado y el apunte `accepted`. Así un corte solo
    puede caer en una ventana de milisegundos, y la siguiente ingesta la reconoce.

    :param keep: donde va la vieja (`aside_path`); no puede existir.
    :param drops: las excepciones del testigo que se quitan con ella.
    :param extra: más campos para los dos apuntes (`by="hand"`, de `resolve`).
    :returns: las excepciones quitadas.
    :raises FileExistsError: si `keep` ya existe.
    """
    if keep.exists():
        raise FileExistsError(f"{keep} already exists; not overwriting it")
    fields: dict[str, object] = {
        "key": change.key,
        "pinned": change.pinned,
        "published": change.published,
        "why": why,
        "superseded": str(keep),
        "kept": change.kept,
        "drops": [list(d) for d in drops or []],
        # Se rechazó antes y ahora se acepta: solo entonces sale de `rejected.txt`.
        "unrejects": (change.key, change.published) in state.rejected,
        **extra,
    }
    run.log("accepting", symbol, **fields)
    swap_in(run.raw_dir, change.key, change.published, keep)
    return finish_accepting(run, state, symbol, fields)


def finish_accepting(
    run: Run, state: binance_state.State, symbol: str, fields: dict, resumed: bool = False
) -> dict[binance_state.CandleKey, binance_state.KnownException]:
    """Con la versión nueva ya en su sitio: cambia la huella del repo, guarda y lo apunta.

    Se puede repetir tras un corte sin hacer nada dos veces: solo quita las excepciones que
    sigan ahí. Quita la versión de `rejected.txt` solo si ya estaba al empezar la aceptación
    (`unrejects`): un rechazo posterior no lo borra nunca (D-2 del revisor-b, tanda 2).

    :param fields: los del apunte `accepting` (clave, las dos huellas, excepciones que quitar).
    :param resumed: la termina `finish_interrupted`: no vuelve a apuntarla en
        `republications.txt` si ya lo estaba.
    :returns: las excepciones quitadas ahora.
    """
    key, published = fields["key"], fields["published"]
    state.pins.replace(key, published)
    if fields.get("unrejects") and (key, published) in state.rejected:
        state.rejected.discard((key, published))
        state.changed.add(binance_state.REJECTED)
    dropped = {}
    for candle in map(tuple, fields.get("drops", [])):
        if candle in state.exceptions:
            dropped[candle] = state.drop_exception(candle)
    noted = any(s.kind == "accepted" and (s.key, s.sha) == (key, published) for s in state.seen)
    if not (resumed and noted):
        state.note("accepted", key, published, run.now)
    state.save()
    run.log("accepted", symbol, **fields)
    return dropped


def log_dropped(
    run: Run,
    symbol: str,
    key: str,
    dropped: dict[binance_state.CandleKey, binance_state.KnownException],
    why: str,
) -> None:
    """Apunta en el registro cada excepción del testigo que quitó la aceptación de `key`."""
    for candle, exception in dropped.items():
        run.log(
            "exception-dropped",
            symbol,
            candle=list(candle),
            difference=exception.difference,
            why=why,
            key=key,
        )


# Lo que necesita `finish_interrupted` de un apunte `accepting` o `accepted`, y de qué tipo.
ACCEPTING_FIELDS = {
    "time": str, "key": str, "pinned": str, "published": str, "why": str, "superseded": str,
    "kept": bool, "drops": list,
}  # fmt: skip
# La carpeta de una versión apartada (`aside_path`); "none" si no quedaba nada de ella.
ASIDE_FOLDER = re.compile(r"\d{8}T\d{6}Z-(?:[0-9a-f]{8}|none)")


def finish_interrupted(
    symbol: str, state: binance_state.State, run: Run
) -> tuple[list[str], list[Stop]]:
    """Termina una aceptación de `symbol` que un corte dejó a medias, o para si no se puede.

    Mira el último apunte `accepting` o `accepted` de cada zip en el registro, si es uno de los
    que escribe la ingesta (`entry_problem`; si no, para). Si el repo ya tiene la huella nueva y
    falta el apunte `accepted`, el corte cayó guardando `binance-state/`: termina lo que falte.
    Si aún tiene la vieja: termina de mover los archivos (si era `accepting`) y, si la versión
    nueva está en su sitio y la vieja apartada (las dos, comprobadas por su sha256), cambia la
    huella del repo. Pasa tras un corte entre los archivos y `binance-state/`, o si
    `binance-state/` volvió atrás (un checkout o un revert de la huella). Si falta alguna de las
    dos versiones, para sin ofrecer apartar la copia de `data/raw`: podría ser la única que
    queda. Y si una persona deshizo la aceptación después (`undone_by_hand`), para: no rehace
    lo que una persona decidió.

    :returns: una línea por aceptación terminada, y las paradas.
    """
    raw = run.raw_dir
    latest, by_hand, bad = acceptances(ledger.read(raw / EVENTS), symbol)
    notes, stops = [], [bad_entry_stop(e, "it has no key") for e in bad]
    for key, event in latest.items():
        if problem := entry_problem(raw, event):
            stops.append(bad_entry_stop(event, problem))
            continue
        pinned, published, why = event["pinned"], event["published"], event["why"]
        keep = Path(event["superseded"])
        if state.pins.get(key) == published and event["kind"] == "accepting":
            # El corte cayó guardando `binance-state/` (D-3 del revisor-b): lo que falte.
            dropped = finish_accepting(run, state, symbol, without_kind(event), resumed=True)
            log_dropped(run, symbol, key, dropped, why)
            continue
        if state.pins.get(key) != pinned:
            continue
        if sha_of(raw / key) == pinned and sha_of(staged_path(raw, key)) != published:
            continue  # nada movido y sin la versión nueva: se verá otra vez como republicado
        if undone := undone_by_hand(event, by_hand.get(key), state):
            stops.append(undone_stop(raw, event, undone))
            continue
        if event["kind"] == "accepting":
            swap_in(raw, key, published, keep)
        pin = binance.pin_path(raw, key)
        here = sha_of(raw / key) == published and pin.exists()
        here = here and binance.sha256_of(pin.read_text()) == published
        if here and old_kept(event):
            dropped = finish_accepting(run, state, symbol, without_kind(event), resumed=True)
            log_dropped(run, symbol, key, dropped, why)
            notes.append(
                f"finished accepting {key} (an ingest at {event['time']} accepted it: {why}): "
                "binance-state/ did not have it, because a cut came before saving it or "
                "binance-state/ went back (a checkout, or a revert of its pin). To undo an "
                "acceptance, reject its version with resolve reject-zip"
            )
            continue
        stops.append(
            Stop(
                "unfinished",
                f"an earlier ingest (at {event['time']}) started accepting a new version of {key} "
                "and it cannot be finished: one of the two versions is not where it should be",
                [
                    f"pinned (old) sha256 {pinned}: kept at {keep}: "
                    f"{'yes' if sha_of(keep) == pinned else 'no'}",
                    f"new sha256 {published}: in place in {raw / key}: {'yes' if here else 'no'}",
                ],
                [key],
                {"key": key, "pinned": pinned, "published": published, "superseded": str(keep)},
            )
        )
    return notes, stops


def acceptances(
    events: list[dict], symbol: str
) -> tuple[dict[str, dict], dict[str, dict], list[dict]]:
    """El último apunte de aceptación de cada zip de `symbol`, y lo que se hizo a mano después.

    :returns: por clave, su último `accepting` o `accepted`; por clave, el último apunte a mano
        (`by: hand`) posterior que toca esa versión (un `rejected` de ella o un `moved-away`);
        y los apuntes de aceptación sin clave.
    """
    latest: dict[str, dict] = {}
    by_hand: dict[str, dict] = {}
    bad = []
    for event in events:
        if event.get("symbol") != symbol:
            continue
        key = event.get("key")
        if event.get("kind") in ("accepting", "accepted"):
            if not isinstance(key, str):
                bad.append(event)
                continue
            latest[key] = event
            by_hand.pop(key, None)
        elif event.get("by") == "hand" and isinstance(key, str) and key in latest:
            # Rechazar a mano otra versión no deshace esta: solo la suya, o apartar la copia.
            if event.get("published") in (None, latest[key].get("published")):
                by_hand[key] = event
    return latest, by_hand, bad


def entry_problem(raw: Path, event: dict) -> str | None:
    """Dice qué tiene un apunte de aceptación que no es de los que escribe la ingesta, o None.

    El registro vive en `data/raw`: antes de mover nada con él, sus campos tienen que
    ser los de `put_in_place`, con una clave de Binance, dos sha256 y la vieja en su carpeta de
    `<raw>/superseded/` (D-4 del revisor-b, tanda 2).
    """
    for name, kind in ACCEPTING_FIELDS.items():
        if not isinstance(event.get(name), kind):
            return f"its {name!r} is missing or is not a {kind.__name__}"
    try:
        binance.check_key(event["key"])
    except ValueError:
        return "its key is not a data.binance.vision key"
    if not all(binance.SHA256.fullmatch(event[f]) for f in ("pinned", "published")):
        return "its two versions are not sha256"
    drops = event["drops"]
    if not all(
        isinstance(d, list) and len(d) == 3 and all(isinstance(x, str) for x in d) for d in drops
    ):
        return "its 'drops' are not witness candles"
    try:
        folder, *rest = Path(event["superseded"]).relative_to(raw / "superseded").parts
    except ValueError:  # fuera de `superseded/`, o la carpeta misma
        folder, rest = "", []
    if not (ASIDE_FOLDER.fullmatch(folder) and rest == event["key"].split("/")):
        return f"the old version would not be in a folder of {raw / 'superseded'}"
    return None


def old_kept(event: dict) -> bool:
    """Dice si la versión vieja de una aceptación está apartada donde dice su apunte.

    Si no quedaba la copia vieja (`kept: false`), al menos su huella, que `swap_in` aparta igual,
    y ningún zip en su sitio: un apunte que lo dijera sin más no termina nada (D-4).
    """
    keep = Path(event["superseded"])
    if event["kept"]:
        return sha_of(keep) == event["pinned"]
    pin = keep.with_name(keep.name + ".CHECKSUM")
    return not keep.exists() and pin.exists() and pin_sha(pin) == event["pinned"]


def pin_sha(pin: Path) -> str | None:
    """El sha256 que dice una huella (`.CHECKSUM`), o None si no se entiende."""
    try:
        return binance.sha256_of(pin.read_text())
    except (ValueError, UnicodeDecodeError):
        return None


def undone_by_hand(event: dict, later: dict | None, state: binance_state.State) -> str | None:
    """Dice cómo deshizo una persona la aceptación de `event` después de hacerla, o None.

    Un rechazo suyo en `rejected.txt` que no estaba al empezarla (`unrejects`), o un apunte a mano
    posterior (`acceptances`). Un corte o `binance-state/` vuelto atrás no dejan ninguno de los
    dos (D-2 del revisor-b, tanda 2).
    """
    if later is not None:
        return f"a later {later.get('kind')!r} by hand at {later.get('time')}"
    if (event["key"], event["published"]) in state.rejected and not event.get("unrejects"):
        return f"its new version is in {state.dir / binance_state.REJECTED}"
    return None


def undone_stop(raw: Path, event: dict, undone: str) -> Stop:
    """La parada de una aceptación que una persona deshizo y la ingesta no rehace sola."""
    key, pinned, published = event["key"], event["pinned"], event["published"]
    keep = Path(event["superseded"])
    return Stop(
        "undone",
        f"an ingest at {event['time']} accepted a new version of {key} and it was undone by hand "
        f"afterwards ({undone}), but data/raw still has the accepted one: the ingest does not "
        "redo by itself what a person decided",
        [
            f"accepted (new) sha256 {published}: in place in {raw / key}: "
            f"{'yes' if sha_of(raw / key) == published else 'no'}",
            f"pinned in the repo (old) sha256 {pinned}: kept at {keep}: "
            f"{'yes' if sha_of(keep) == pinned else 'no'}",
        ],
        [key],
        {"key": key, "pinned": pinned, "published": published, "superseded": str(keep)},
    )


def bad_entry_stop(event: dict, problem: str) -> Stop:
    """La parada de un apunte de aceptación que no es de los que escribe la ingesta (D-4)."""
    return Stop(
        "unfinished",
        f"an entry of the ingest log ({EVENTS}) about accepting a new version is not one the "
        f"ingest writes ({problem}): nothing was moved, and it cannot be finished",
        [f"the entry: {json.dumps(event, ensure_ascii=False, default=str)[:600]}"],
    )


def without_kind(event: dict) -> dict:
    """Los campos de un apunte del registro, sin los que pone `Run.log`."""
    return {k: v for k, v in event.items() if k not in ("time", "kind", "symbol")}


def sha_of(path: Path) -> str | None:
    """El sha256 del archivo `path`, o None si no existe."""
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def reject(settling: Settling, change: binance.Republication, why: str) -> None:
    """Sigue con la versión guardada y apunta la nueva como rechazada, apartada en `rejected/`.

    `binance-state/` se guarda en el acto. Un corte antes no hace daño: la siguiente ingesta la
    vuelve a ver republicada, la vuelve a bajar y la vuelve a rechazar, en otra carpeta.
    """
    raw = settling.cache.raw_dir
    new = staged_path(raw, change.key)
    keep = aside_path(raw, "rejected", change.key, change.published, settling.run.now)
    rename_new(new, keep)
    rename_new(new.with_name(new.name + ".CHECKSUM"), keep.with_name(keep.name + ".CHECKSUM"))
    settling.state.reject(change.key, change.published)
    settling.state.note("rejected", change.key, change.published, settling.run.now)
    settling.state.save()
    settling.outcome.notes.append(
        f"rejected the republished {change.key}, kept the stored one: {why}"
    )
    settling.run.log(
        "rejected",
        settling.symbol,
        key=change.key,
        pinned=change.pinned,
        published=change.published,
        why=why,
        kept_at=str(keep),
    )


def stop_at_cap(
    settling: Settling,
    cap: CapReached,
    keys: list[str],
    evidence: list[str] | None = None,
    what: str = "",
) -> None:
    """Para el par por un tope: lo que falte, en la siguiente ingesta.

    :param what: lo que se quedó a medias, delante del tope en el resumen.
    """
    summary = f"{what}{cap}"
    settling.outcome.stops.append(Stop("cap", summary, evidence or [], keys, {"cap": cap.cap}))


def stop_republished(
    settling: Settling, change: binance.Republication, why: str, evidence: list[str] | None = None
) -> None:
    """Para el par por un zip republicado que no se ha podido resolver."""
    settling.outcome.stops.append(
        Stop(
            "republished",
            f"Binance republished {change.key} and {why}",
            [
                f"pinned sha256 {change.pinned}, published today {change.published}",
                *(evidence or []),
            ],
            [change.key],
            {"key": change.key, "pinned": change.pinned, "published": change.published},
        )
    )


def settle_1m(
    settling: Settling,
    change: binance.Republication,
    old: bytes,
    new: bytes,
    accepted_1m: dict[str, bytes],
) -> None:
    """Resuelve un zip de 1m que cambia, contra los trades de cada día que cambia (A-1 = a).

    Si la versión nueva da exactas, en todos esos días, las velas de sus trades (`trades_1m`), se
    acepta; si las daba la guardada, se rechaza; si no, para. Los trades que hay que bajar
    cuentan para los topes de la ingesta: al pasar uno, para y lo que falta queda para la
    siguiente.

    :param accepted_1m: donde se apunta la versión nueva si se acepta, para leer el 1m con ella.
    """
    before, after = klines(old, binance.ONE_MINUTE), klines(new, binance.ONE_MINUTE)
    days = changed_days(before, after)
    if not days:  # los mismos valores con otro tipo (el volumen sin decimales): no cambia nada
        accept(settling, change, "the same values as the stored one, by timestamp", False)
        return
    old_ok, new_ok = [], []
    for n, day in enumerate(days):
        try:
            trades = trades_1m(settling, day)
        except CapReached as e:
            stop_at_cap(
                settling,
                e,
                [change.key],
                [f"{n} of the {len(days)} days that change were checked; their trades stay"],
                f"{change.key} was republished and checking it is left for the next ingest: ",
            )
            return
        except binance.Republished as e:  # trades fijados, borrados de data/raw y republicados
            settling.outcome.stops.append(pin_only_stop(e.changes[0]))
            stop_republished(
                settling, change, f"the trades of {day:%Y-%m-%d} could not be read: {e}"
            )
            return
        except binance.READ_ERRORS as e:
            stop_republished(
                settling, change, f"the trades of {day:%Y-%m-%d} could not be read: {e}"
            )
            return
        old_ok.append(same_minutes(before, trades, day))
        new_ok.append(same_minutes(after, trades, day))
    listed = ", ".join(f"{d:%Y-%m-%d}" for d in days)
    evidence = [
        f"{len(days)} days change: {listed}",
        f"the stored one matches their trades in {sum(old_ok)}, the new one in {sum(new_ok)}",
    ]
    if all(new_ok):
        accept(
            settling, change, f"the new one matches the trades of the {len(days)} days that change"
        )
        accepted_1m[change.key] = new
        settling.confirmed.update(days)
    elif all(old_ok):
        reject(
            settling,
            change,
            f"the stored one matches the trades of the {len(days)} days that change",
        )
    else:
        stop_republished(
            settling, change, "neither the stored one nor the new one matches the trades", evidence
        )


def trades_1m(settling: Settling, day: pd.Timestamp) -> pd.DataFrame:
    """Los trades de `day`, agregados a 1m como las velas de Binance (`binance.trades_to_1m`).

    El cierre de la víspera, del 1m que se leyó (para un día que abre sin operaciones).
    """
    return day_from_trades(
        settling.symbol, settling.reading.candles, day, settling.cache, settling.run
    )


def same_minutes(candles: pd.DataFrame, trades: pd.DataFrame, day: pd.Timestamp) -> bool:
    """Dice si las velas de `day` son exactamente las de sus trades, al céntimo y a la milésima."""
    mine = candles[(candles.index >= day) & (candles.index < day + ONE_DAY)]
    if not mine.index.equals(trades.index):
        return False
    try:
        return witness.to_units(mine).equals(witness.to_units(trades[binance.OHLCV]))
    except ValueError:  # más fino que un céntimo: no puede ser el mismo
        return False


def settle_funding(
    settling: Settling, change: binance.Republication, old: bytes, new: bytes
) -> None:
    """Resuelve un zip de funding que cambia, contra la API pública de Binance (F-2' = b).

    Se acepta si cada pago coincide con el de la API (`funding_problems`); se le piden desde la
    víspera, para la separación del primer pago del mes. Si la API falla, pudo cortar la
    respuesta (`API_LIMIT` filas) o no da ningún pago del mes, para sin comprobarlo; y para si el
    nuevo pierde algún pago que el guardado tiene.
    """
    month = binance.month_of(change.key)
    start = month.start_time.tz_localize("UTC")
    end = (month + 1).start_time.tz_localize("UTC")
    try:
        api = funding_from_api(settling.symbol, start - ONE_DAY, end)
    except (OSError, ValueError) as e:
        stop_republished(settling, change, f"Binance's API could not be asked to check it: {e}")
        return
    if len(api) >= API_LIMIT:
        stop_republished(
            settling,
            change,
            f"Binance's API gave {len(api)} rows, maybe cut, so it was not checked",
        )
        return
    mine, theirs = funding_table(new), [r for r in api if start.value // 10**6 <= r[0]]
    stored = funding_table(old)
    if not theirs:  # una respuesta vacía no confirma nada (D2 del revisor, tanda 2)
        stop_republished(
            settling, change, f"Binance's API gave no payment in {month}, so nothing confirms it"
        )
        return
    lost = stored.index.difference(mine.index)
    if len(lost):  # como el 1h y el 1d: no puede perder lo que ya había
        stop_republished(
            settling,
            change,
            f"the new one lacks {len(lost)} payments the stored one has",
            [f"e.g. at {list(lost[:5])} (ms)"],
        )
        return
    problems = funding_problems(mine, theirs, api, stored)
    if problems:
        stop_republished(settling, change, "it does not match Binance's API", problems[:10])
    else:
        accept(settling, change, f"its {len(mine)} payments match Binance's API, time and rate")


def funding_problems(
    mine: pd.DataFrame,
    theirs: list[tuple[int, Decimal]],
    api: list[tuple[int, Decimal]],
    stored: pd.DataFrame,
) -> list[str]:
    """Lo que no cuadra entre los pagos de un zip de funding y los de la API.

    :param theirs: los de la API en el mes del zip; `api`, también los de la víspera, para la
        separación del primero.
    :param stored: los del zip guardado: el intervalo del primer pago de la historia, que no
        tiene anterior, tiene que ser el suyo.
    """
    if list(mine.index) != [t for t, _ in theirs]:
        extra = sorted(set(mine.index) - {t for t, _ in theirs})
        missing = sorted({t for t, _ in theirs} - set(mine.index))
        return [
            f"{len(mine)} payments in the zip and {len(theirs)} in the API",
            f"only in the zip: {extra[:5]}; only in the API: {missing[:5]}",
        ]
    problems = []
    times = [t for t, _ in api]
    for (t, rate), (_, row) in zip(theirs, mine.iterrows(), strict=True):
        try:
            same = Decimal(row.last_funding_rate) == rate
        except (InvalidOperation, TypeError):  # un texto, o una celda vacía (NaN)
            same = False
        if not same:
            problems.append(f"{t}: rate {row.last_funding_rate} in the zip, {rate} in the API")
        earlier = [p for p in times if p < t]
        if earlier:
            expected = str(round((t - earlier[-1]) / 3_600_000))
        elif t in stored.index:
            expected = stored.funding_interval_hours[t]
        else:
            expected = None
        if row.funding_interval_hours != expected:
            problems.append(
                f"{t}: interval {row.funding_interval_hours} h in the zip, but the payment before "
                f"is {expected} h earlier"
            )
    return problems


def funding_from_api(
    symbol: str, start: pd.Timestamp, end: pd.Timestamp
) -> list[tuple[int, Decimal]]:
    """Pide a la API pública de Binance (sin clave) los pagos de funding de `start` a `end`.

    :returns: (hora en ms, tasa) de cada pago, en orden.
    :raises ValueError: si la respuesta no es una lista de pagos de `symbol`, cada uno con su
        hora y una tasa que sea un número.
    """
    url = (
        f"{API_URL}?symbol={symbol}&startTime={start.value // 10**6}"
        f"&endTime={end.value // 10**6 - 1}&limit={API_LIMIT}"
    )
    with urllib.request.urlopen(url, timeout=binance.TIMEOUT_S) as resp:
        rows = json.loads(resp.read(binance.MAX_DOWNLOAD_BYTES))
    if not isinstance(rows, list) or not all(
        isinstance(r, dict) and r.get("symbol") == symbol and type(r.get("fundingTime")) is int
        for r in rows
    ):
        raise ValueError(f"the API's answer is not a list of {symbol} payments: {rows!r:.200}")
    payments = []
    for r in rows:
        try:
            rate = Decimal(r.get("fundingRate"))
        except (InvalidOperation, TypeError, ValueError):
            rate = None
        if not isinstance(r.get("fundingRate"), str) or rate is None or not rate.is_finite():
            raise ValueError(f"the API gave a payment without a rate: {r!r:.200}")
        payments.append((r["fundingTime"], rate))
    return payments


def only_adds(settling: Settling, change: binance.Republication, old: bytes, new: bytes) -> bool:
    """Dice si un zip de trades nuevo conserva idénticas las operaciones del viejo y solo añade.

    Es la primera mitad de la regla de los trades (F-2' = b); la otra, la salvaguarda, en
    `settle_trades`. Si no, para el par.
    """
    before, after = trades_table(old), trades_table(new)
    missing = before.index.difference(after.index)
    common = before.index.intersection(after.index)
    differ = common[(before.loc[common] != after.loc[common]).any(axis=1).to_numpy()]
    if len(missing) or len(differ):
        stop_republished(
            settling,
            change,
            "it does not just add trades to the stored one",
            [
                f"{len(before):,} trades stored, {len(after):,} in the new one",
                f"{len(missing):,} stored trades are gone (e.g. id {list(missing[:3])}), "
                f"{len(differ):,} changed (e.g. id {list(differ[:3])})",
            ],
        )
        return False
    return True


def settle_trades(
    settling: Settling,
    trades: dict[str, tuple[binance.Republication, bytes]],
    accepted_1m: dict[str, bytes],
) -> tuple[pd.DataFrame, dict]:
    """Acepta los trades que solo añaden (`only_adds`) si pasan la salvaguarda (`safeguard`).

    La salvaguarda (del coordinador, sobre F-2' = b): con ellos, el testigo de su día no sale
    peor ni cambia una excepción. Se lee el 1m con todos a la vez; si alguno no pasa, otra vez
    sin él.

    :param accepted_1m: los zips de 1m ya aceptados, para leer el 1m con ellos.
    :returns: el 1m y lo que encuentra el testigo con lo aceptado.
    """
    staged = {**accepted_1m, **{k: data for k, (_, data) in trades.items()}}
    try:
        candles, found = reread(settling, staged)
    except binance.READ_ERRORS as e:  # p. ej. check_repair: con ellos, un día perdería algo
        for change, _ in trades.values():
            stop_republished(
                settling, change, f"the 1m could not be rebuilt with it: {type(e).__name__}: {e}"
            )
        return (
            reread(settling, accepted_1m)
            if accepted_1m
            else (settling.reading.candles, settling.reading.found)
        )
    passed = {k: v for k, v in trades.items() if safeguard(settling, v[0], found)}
    if len(passed) < len(trades):
        candles, found = reread(
            settling, {**accepted_1m, **{k: data for k, (_, data) in passed.items()}}
        )
    for change, _ in passed.values():
        accept(settling, change, "it keeps every trade of the stored one and only adds some")
    return candles, found


def safeguard(settling: Settling, change: binance.Republication, found: dict) -> bool:
    """Dice si, con unos trades nuevos, el testigo de su día no sale peor ni cambia una excepción.

    Si no, para el par. Peor: una diferencia que antes no estaba, o distinta.
    """
    day = day_of(change.key)
    before, after = on_day(settling.reading.found, day), on_day(found, day)
    known = witness.known_exceptions(settling.symbol, settling.state.witness_exceptions())
    worse = [k for k, v in after.items() if before.get(k) != v]
    exceptions = [k for k in on_day(known, day) if after.get(k) != before.get(k)]
    if worse or exceptions:
        stop_republished(
            settling,
            change,
            "with it the witness of that day gets worse or an exception changes",
            [
                f"{i} opening {w:%Y-%m-%d %H:%M}: before "
                f"{witness.describe_difference(before.get((i, w), {})) or 'agrees'}, with it "
                f"{witness.describe_difference(after.get((i, w), {})) or 'agrees'}"
                for i, w in sorted({*worse, *exceptions}, key=lambda k: (k[1], k[0]))
            ],
        )
        return False
    return True


def reread(settling: Settling, staged: dict[str, bytes]) -> tuple[pd.DataFrame, dict]:
    """El 1m del par con las versiones nuevas de `staged`, y el testigo con el 1h y 1d de antes."""
    cache = binance.Cache(
        settling.cache.raw_dir, settling.cache.pins, settling.cache.rejected, staged=staged
    )
    candles, _ = binance.load_1m(
        settling.symbol, settling.reading.keys, cache, settling.state.repairs_of(settling.symbol)
    )
    found, _, _ = witness.compare(candles, settling.reading.published)
    return candles, found


def settle_witness_zips(
    settling: Settling,
    zips: dict[str, tuple[binance.Republication, bytes]],
    candles: pd.DataFrame,
    found: dict,
) -> None:
    """Resuelve los zips de 1h o 1d republicados, contra el 1m ya resuelto.

    Cada zip es un mes de un intervalo. Se acepta si no pierde ninguna vela y, con él, el
    testigo de ese mes no encuentra ninguna diferencia nueva ni distinta, y si las diferencias que
    dejan de darse sin ser excepciones las confirman los trades de su día (`confirm_days`); las
    excepciones de ese mes que dejan de darse se quitan de `binance-state/exceptions.json`. Si no,
    para.

    :param candles: el 1m con lo ya aceptado; `found`, lo que encuentra el testigo con él frente
        al 1h y el 1d guardados.
    """
    staged = {key: data for key, (_, data) in zips.items()}
    cache = binance.Cache(
        settling.cache.raw_dir, settling.cache.pins, settling.cache.rejected, staged=staged
    )
    after, _, _ = witness.compare(candles, witness.published(settling.symbol, cache))
    known = witness.known_exceptions(settling.symbol, settling.state.witness_exceptions())
    for key, (change, data) in zips.items():
        interval, month = witness_interval(key), f"{binance.month_of(key):%Y-%m}"
        step = pd.Timedelta(witness.FREQS[interval])
        outside = [t for t in klines(data, step).index if f"{t:%Y-%m}" != month]
        if outside:  # solo se juzga su mes: velas de otro no las miraría nadie (m3 del revisor)
            stop_republished(
                settling,
                change,
                f"the new one has {len(outside)} candles outside {month}",
                [f"e.g. opening {outside[0]:%Y-%m-%d %H:%M}"],
            )
            continue
        lost = klines((settling.cache.raw_dir / key).read_bytes(), step).index.difference(
            klines(data, step).index
        )
        if len(lost):
            stop_republished(
                settling, change, f"the new one lacks {len(lost)} candles the stored one has"
            )
            continue
        old_month, new_month = in_month(found, interval, month), in_month(after, interval, month)
        worse = sorted(k for k, v in new_month.items() if old_month.get(k) != v)
        if worse:
            stop_republished(
                settling,
                change,
                f"with it the witness of {month} finds {len(worse)} new or changed differences",
                [
                    f"{i} opening {w:%Y-%m-%d %H:%M}: the 1m minus the new one gives "
                    f"{witness.describe_difference(new_month[i, w])}"
                    for i, w in worse[:10]
                ],
            )
            continue
        gone = sorted(set(old_month) - set(new_month))
        unexplained = sorted({when.normalize() for i, when in gone if (i, when) not in known})
        if not confirm_days(settling, change, unexplained, candles):
            continue
        drops = [
            (settling.symbol, i, f"{when:%Y-%m-%d %H:%M}") for i, when in gone if (i, when) in known
        ]
        dropped = accept(
            settling,
            change,
            f"with it the witness of {month} finds {len(gone)} fewer differences, none new",
            drops=tuple(drops),
        )
        why = f"Binance's republished {interval} now agrees with the 1m"
        for exception_key, exception in dropped.items():
            settling.run.log(
                "exception-dropped",
                settling.symbol,
                candle=list(exception_key),
                difference=exception.difference,
                why=why,
                key=key,
            )
            settling.outcome.notes.append(f"dropped the witness exception {exception_key}: {why}")


def confirm_days(
    settling: Settling,
    change: binance.Republication,
    days: list[pd.Timestamp],
    candles: pd.DataFrame,
) -> bool:
    """Dice si los trades de cada uno de `days` dan exactamente su 1m; si no, para el par.

    Una diferencia del testigo que deja de darse con un 1h o un 1d republicado, y no era una
    excepción, solo vale si el 1m de su día es el bueno: el día se rehace con sus trades, su 1m
    ya se comprobó con ellos en esta ingesta, o se bajan ahora (cuentan para los topes). Si no,
    un 1h y un 1d que Binance regenerara desde el mismo 1m malo borrarían la diferencia sin
    mirar un trade (D1 del revisor, tanda 2; Cayi, C-3 = b).

    :param candles: el 1m con lo ya aceptado.
    """
    repaired = settling.state.repairs_of(settling.symbol)
    for day in days:
        if day in settling.confirmed or repaired.get(f"{day:%Y-%m-%d}") == "trades":
            continue
        try:
            trades = trades_1m(settling, day)
        except CapReached as e:
            stop_at_cap(
                settling,
                e,
                [change.key],
                [f"with it a difference of the witness on {day:%Y-%m-%d} disappears"],
                f"{change.key} was republished and checking that day's trades is left for the "
                "next ingest: ",
            )
            return False
        except binance.Republished as e:
            settling.outcome.stops.append(pin_only_stop(e.changes[0]))
            stop_republished(
                settling, change, f"the trades of {day:%Y-%m-%d} could not be read: {e}"
            )
            return False
        except binance.READ_ERRORS as e:
            stop_republished(
                settling, change, f"the trades of {day:%Y-%m-%d} could not be read: {e}"
            )
            return False
        if not same_minutes(candles, trades, day):
            stop_republished(
                settling,
                change,
                f"with it a difference of the witness on {day:%Y-%m-%d} disappears, but that "
                "day's trades do not give its 1m",
                [
                    "Binance may have rebuilt its 1h and 1d from a 1m that lacks trades: the "
                    "witness no longer sees it, but the trades do"
                ],
            )
            return False
        settling.confirmed.add(day)
    return True


def in_month(found: dict, interval: str, month: str) -> dict:
    """Lo que encontró el testigo en las velas de `interval` que abren en `month` ("2024-05")."""
    return {k: v for k, v in found.items() if k[0] == interval and f"{k[1]:%Y-%m}" == month}
