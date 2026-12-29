"""El Lab de las alarmas: apunta cada repetición y cuenta cuántas configuraciones se han probado.

Ajustar una alarma mirando dónde suena es buscar sobre los datos (Al-x), así que cada repetición
del Lab queda apuntada: `record_replay` repite (`replay.replay_catalog`), guarda la salida en
`alarm-runs/<replay_id>/` y, después, apunta un evento `alarm_replay` en el registro de pruebas
(`trials.append`). No es una prueba de trading: no es un `launch`, no cuenta en ninguna M y nunca
se congela; judge, freeze y la vista de pruebas solo miran `launch`, `result` y `freeze`. Pero
hereda las anclas del registro (su foto, `not_grown`, la regla de una sola máquina): repetir una
alarma en el Lab solo funciona en la máquina del registro, como un backtest.

`replay()` y `replay_catalog()` nunca escriben: la repetición del vivo llama a `replay()` y no
apunta nada, porque sus avisos no son intentos. Este módulo queda fuera de `config.ENGINE`:
retocar cómo se apunta no cambia el `engine_sha256` de los avisos.

Lo único que mide el Lab es el ritmo de cada alarma (`rhythm`), con las horas de los avisos y
del tramo. Nunca mira una vela posterior a un aviso: "¿acierta?" se pregunta con una estrategia,
por `runner.run` y con su M (docs/alarmas.md).
"""

import fcntl
import hashlib
import itertools
import json
import math
import shutil
import statistics
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pandas as pd

from cayiforge.alarms import config, replay
from cayiforge.alarms.alert import Alert
from cayiforge.alarms.config import AlarmSpec, split_path
from cayiforge.backtest import store, trials
from cayiforge.data.bars import INTERVALS, bar_type

EVENT = "alarm_replay"
ALARM_RUNS = "alarm-runs"  # junto al registro: en el común, en el worktree principal
ALERTS = "alerts.jsonl"
RECORD = "replay.json"
RECORD_V = 1  # el formato de `replay.json`: su `v`, para que pueda crecer
MADRID = "Europe/Madrid"
NIGHT_HOURS = (0, 8)  # la franja nocturna, de fábrica: lo que importa para una alarma urgente
DAY_MS = 86_400_000
HOUR_MS = 3_600_000
NS_PER_MS = 1_000_000  # Nautilus cuenta en ns; los avisos y el registro, en ms


class NoBars(ValueError):
    """El catálogo no tiene velas en el tramo pedido: no hay nada que repetir ni que apuntar."""


@dataclass(frozen=True)
class Replay:
    """Una repetición apuntada: su id, su carpeta, su línea del registro, lo repetido y su ritmo."""

    replay_id: str
    directory: Path
    line: dict  # el evento tal como quedó en el registro, con `v`, `at` y `prev`
    replayed: replay.Replayed
    rhythm: dict


def alarm_runs_location(root: Path | None = None) -> Path:
    """Devuelve dónde se guardan las repeticiones: `alarm-runs/`, junto al registro `root`.

    Con el registro común, en el worktree principal, como `runs/`. Su sitio sale siempre del
    registro: una repetición apuntada en él deja su salida donde el panel la buscará.
    """
    return (root or trials.location()).parent / ALARM_RUNS


def record_replay(
    alarms: Sequence[AlarmSpec],
    start: pd.Timestamp,
    end: pd.Timestamp,
    catalog: str | Path = "data/catalog",
) -> Replay:
    """Repite `alarms` sobre el catálogo, guarda la salida y la apunta en el registro de pruebas.

    En ese orden, como `runner.run` (Ef-6a): si guardar falla, no se apunta nada; si apuntar
    falla, queda una carpeta sin evento (huérfana), que `tried_text` cuenta y señala.

    Antes de nada, `trials.not_from_a_test`: un test sin `CAYIFORGE_TRIALS` no lee, no repite
    ni guarda; si no, dejaría una carpeta en el `alarm-runs/` del registro común antes de que
    `trials.append` lo frenara.

    :raises RuntimeError: si es un test sin `CAYIFORGE_TRIALS`, el registro falta o le falta la
        cola (`trials.read_checked`), o no está la zona de Madrid (`madrid`), antes de repetir
        nada; y lo de `replay.replay`, como el código cambiado durante la repetición.
    :raises NoBars: si no hay velas en el tramo; no guarda ni apunta nada.
    :raises ValueError: si no hay alarmas, y lo de `replay.replay_catalog`.
    """
    trials.not_from_a_test()
    if not alarms:
        raise ValueError("no alarms to replay")
    madrid()  # sin la zona, el ritmo fallaría al final: mejor antes de repetir
    root = trials.location()
    trials.read_checked(root)  # como un backtest: sin registro, se niega antes de empezar
    replay_id = trials.new_id(id_name(alarms), pd.Timestamp.now(tz="UTC"))
    git = store.git_state()
    replayed = replay.replay_catalog(alarms, start, end, catalog)
    first = alarms[0]
    if replayed.read is None or replayed.closes is None:
        raise NoBars(f"no {first.bar} bars of {first.instrument} in that range in {catalog}")
    output = "".join(a.to_json() + "\n" for a in replayed.alerts)
    by_alarm = {a.name: Counter[str]() for a in alarms}
    for alert in replayed.alerts:
        by_alarm[alert.alarm][alert.rule] += 1
    span = window(replayed, first, start, end)
    event = {
        "event": EVENT,
        "replay_id": replay_id,
        "git": {"commit": git["commit"], "dirty": git["dirty"]},
        "checkout": str(store.REPO),  # como el `launch` de un backtest, con el mismo nombre
        "catalog_path": str(Path(catalog).resolve()),
        "window": span,
        "data_read_sha256": data_read_sha256(catalog, first, *replayed.read),
        "alarms": [alarm_entry(a, by_alarm[a.name]) for a in alarms],
        "engine_sha256": config.loaded_engine_sha256(),
        "output_sha256": hashlib.sha256(output.encode()).hexdigest(),
    }
    interval = interval_ms(first)
    since, until = span["first_bar_close"] - interval, span["last_bar_close"]
    missing = missing_in(span["gaps"], interval, since, until)
    rules = {a.name: a.rules for a in alarms}
    outside = missing_outside(span, interval)
    measured = rhythm(rules, replayed.alerts, since, until, missing, outside)
    record = {"v": RECORD_V, "event": event, "rhythm": measured}
    directory = save(alarm_runs_location(root), replay_id, output, record)
    line = trials.append(event, root)
    return Replay(replay_id, directory, line, replayed, measured)


def id_name(alarms: Sequence[AlarmSpec]) -> str:
    """Nombra una repetición por su primera alarma y cuántas más lleva ("btc-100k-and-2-more")."""
    more = len(alarms) - 1
    return alarms[0].name + (f"-and-{more}-more" if more else "")


def interval_ms(spec: AlarmSpec) -> int:
    """Devuelve lo que dura una vela de `spec`, en ms."""
    return INTERVALS[spec.bar].delta.value // NS_PER_MS


def window(
    replayed: replay.Replayed, spec: AlarmSpec, start: pd.Timestamp, end: pd.Timestamp
) -> dict:
    """Describe el tramo: el pedido, el que hubo (cierres en ms), sus velas, calentamiento y huecos.

    Cada hueco, como `[desde, hasta, velas]`: el cierre de la primera y de la última vela que
    faltan, en ms, y cuántas son.
    """
    assert replayed.closes is not None  # `record_replay` ya se negó sin velas
    interval = interval_ms(spec)
    gaps = []
    for gap in replayed.gaps:
        after = gap.before.value // NS_PER_MS  # la vela que sigue al hueco
        gaps.append([after - gap.missing * interval, after - interval, gap.missing])
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "first_bar_close": replayed.closes[0] // NS_PER_MS,
        "last_bar_close": replayed.closes[1] // NS_PER_MS,
        "bars": replayed.bars,
        "unwarmed": replayed.unwarmed,
        "gaps": gaps,
    }


def data_read_sha256(catalog: str | Path, spec: AlarmSpec, first_ns: int, last_ns: int) -> str:
    """Calcula la huella de las velas que leyó la repetición, calentamiento incluido.

    Con la misma pieza que la del runner (`store.rows_sha256` por `ts_init` sobre el tramo
    leído), dentro de un JSON canónico con el tipo de barra, pero no es la misma huella: la del
    runner (`runner.data_read_sha256`) mete además el instrumento, el funding y otras barras, que
    la repetición no lee. Nunca coinciden; sirve para lo que se pide: dos repeticiones con la
    misma huella vieron las mismas velas.
    """
    btype = str(bar_type(spec.instrument, INTERVALS[spec.bar]))
    files = sorted((Path(catalog) / "data" / "bar" / btype).glob("*.parquet"))
    return trials.digest({"bars": {btype: store.rows_sha256(files, "ts_init", first_ns, last_ns)}})


def codeless_sha256(spec: AlarmSpec) -> str:
    """Calcula el hash de una alarma sin código: su clase, params, trigger, instrumento y vela.

    Como `alarm_sha256`, pero sin el hash del módulo: un retoque de `price.py` cambia todos los
    `alarm_sha256`, y este no, así que se ve como lo que es y no como una búsqueda.
    """
    return config.digest(
        {
            "path": spec.path,
            "params": dict(spec.params),
            "trigger": spec.trigger,
            "instrument": spec.instrument,
            "bar": spec.bar,
        }
    )


def alarm_entry(spec: AlarmSpec, alerts: Counter[str]) -> dict:
    """Describe una alarma repetida en el evento: config resuelta, hashes y avisos por regla.

    Con todas las reglas que puede dar (`AlarmSpec.rules`), también las que no sonaron: un 0 dice
    que la regla estaba y calló.
    """
    return {
        "name": spec.name,
        "path": spec.path,
        "alarm_sha256": spec.alarm_sha256,
        "code_sha256": config.loaded_sha256(split_path(spec.path)[0]),
        "codeless_sha256": codeless_sha256(spec),
        "params": dict(spec.params),
        "trigger": spec.trigger,
        "instrument": spec.instrument,
        "bar": spec.bar,
        "urgent": spec.urgent,
        "alerts": {rule: alerts[rule] for rule in sorted(spec.rules)},
    }


def save(out: Path, replay_id: str, output: str, record: dict) -> Path:
    """Guarda la salida de una repetición en `out/<replay_id>/`, entera o nada.

    Se escribe en una carpeta oculta y se renombra al acabar: una a medias nunca parece una
    repetición. Si algo falla, se borra la oculta.

    :returns: la carpeta.
    :raises RuntimeError: si es un test sin `CAYIFORGE_TRIALS` (`trials.not_from_a_test`).
    """
    trials.not_from_a_test()
    out.mkdir(parents=True, exist_ok=True)
    partial = out / f".{replay_id}.partial"
    partial.mkdir()
    try:
        (partial / ALERTS).write_text(output, encoding="utf-8")
        store.write_json(partial / RECORD, record)
        partial.rename(out / replay_id)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return out / replay_id


# --- El ritmo -------------------------------------------------------------------------------


def madrid() -> ZoneInfo:
    """Devuelve la zona de Madrid, de la base de zonas del sistema (o del paquete tzdata).

    :raises RuntimeError: si no está: la noche de Madrid nunca se cuenta en UTC a escondidas.
    """
    try:
        return ZoneInfo(MADRID)
    except ZoneInfoNotFoundError as exc:
        raise RuntimeError(
            f"no time zone {MADRID} on this system (the tz database, or the tzdata package): "
            "the alerts at night in Madrid cannot be counted, and they are never counted in UTC"
        ) from exc


Missing = Sequence[tuple[int, int, int]]  # lo que tapan los huecos: (desde, hasta], velas


def missing_in(gaps: Sequence[Sequence[int]], interval: int, since: int, until: int) -> Missing:
    """Pasa los huecos de `window` a lo que tapan dentro del tramo (`since`, `until`], en ms.

    Un hueco `[cierre de la primera que falta, de la última, cuántas]` tapa (primera - `interval`,
    última]: las velas que no están. Lo que cae antes de la primera vela del tramo (en el
    calentamiento, o entre `start` y esa vela) no cuenta aquí: lo de dentro de lo pedido lo
    cuenta `missing_outside`.

    :returns: cada trozo como (desde, hasta, cuántas velas faltan en él).
    """
    out = []
    for first, last, _ in gaps:
        lo, hi = max(first - interval, since), min(last, until)
        if hi > lo:
            out.append((lo, hi, (hi - lo) // interval))
    return out


def missing_outside(span: Mapping, interval: int) -> int:
    """Cuenta las velas pedidas que faltan antes de la primera que hay y después de la última.

    `span`, el tramo de `window`: las que cerrarían desde `start` (incluida) hasta la primera
    vela, y desde la última hasta `end` (excluida), contando por velas desde las que hay. El
    ritmo no llega a ellas, pero faltan en lo pedido, como dice el resumen.
    """
    start = pd.Timestamp(span["start"]).value // NS_PER_MS
    end = pd.Timestamp(span["end"]).value // NS_PER_MS
    before = (span["first_bar_close"] - start) // interval
    after = -((span["last_bar_close"] - end) // interval) - 1  # las que cierran antes de `end`
    return before + after


def rhythm(
    rules: Mapping[str, Sequence[str]],
    alerts: Sequence[Alert],
    since: int,
    until: int,
    missing: Missing = (),
    outside: int = 0,
) -> dict:
    """Mide el ritmo de cada alarma, en total y por regla, en el tramo (`since`, `until`], en ms.

    `rules`: por nombre de alarma, las reglas que puede dar (`AlarmSpec.rules`); la que no sonó
    sale con 0. El tramo es el que cubren las velas: de la apertura de la primera al cierre de la
    última. `missing`, lo que tapan los huecos del catálogo en él (`missing_in`); `outside`, las
    velas pedidas que faltan fuera de él (`missing_outside`): `missing_bars` las suma todas.
    Solo usa las horas de los avisos (el cierre de su vela), el tramo y sus huecos: nunca otra
    vela.
    """
    zone = madrid()
    out = {}
    for name, can_give in rules.items():
        own = [a for a in alerts if a.alarm == name]
        out[name] = {
            "all": pace([a.bar_close for a in own], since, until, zone, missing),
            "rules": {
                rule: pace(
                    [a.bar_close for a in own if a.rule == rule], since, until, zone, missing
                )
                for rule in sorted(can_give)
            },
        }
    return {
        "since": since,
        "until": until,
        "missing_bars": sum(bars for _, _, bars in missing) + outside,
        "missing_bars_outside": outside,
        "time_zone": MADRID,
        "night_hours": list(NIGHT_HOURS),
        "alarms": out,
    }


def pace(
    times: Sequence[int], since: int, until: int, zone: ZoneInfo, missing: Missing = ()
) -> dict:
    """Mide el ritmo de unos avisos (sus cierres en ms, en orden) en el tramo (`since`, `until`].

    - Por día: en bloques de 24 h desde `since`; un aviso en el cierre justo de un bloque es de
      ese bloque. La mediana, solo con los bloques enteros (uno a medias la bajaría; None si no
      hay ninguno); el máximo, con todos.
    - El máximo en una hora: los avisos de cualquier hora seguida, (t - 1 h, t].
    - El silencio más largo, con los bordes del tramo (sin avisos, el tramo entero), medido sobre
      las velas que hay: sin lo que tapan los huecos (`missing`).
    - Cuántos suenan de noche en Madrid (`NIGHT_HOURS`, a la hora de su cierre).

    Los bloques por día no descuentan los huecos: uno con un hueco tiene menos avisos, y
    `rhythm_text` lo dice.
    """
    days = per_day(times, since, until)
    whole = days[: (until - since) // DAY_MS]
    quiet_from, quiet_to, quiet, left_out = longest_silence(times, since, until, missing)
    return {
        "alerts": len(times),
        "per_day_median": statistics.median(whole) if whole else None,
        "per_day_max": max(days),
        "max_in_one_hour": most_in_one_hour(times),
        "longest_silence": [quiet_from, quiet_to],
        "longest_silence_ms": quiet,
        "longest_silence_missing_bars": left_out,
        "at_night": at_night(times, zone),
    }


def per_day(times: Sequence[int], since: int, until: int) -> list[int]:
    """Cuenta los avisos de cada bloque de 24 h desde `since`; el último puede ir a medias.

    Siempre hay al menos un bloque, aunque el tramo dure menos de un día. Restar 1 ms pone un
    aviso en el cierre justo de un bloque en ese bloque, porque el tramo es (`since`, `until`].
    """
    days = [0] * max(1, math.ceil((until - since) / DAY_MS))
    for t in times:
        days[(t - since - 1) // DAY_MS] += 1
    return days


def most_in_one_hour(times: Sequence[int]) -> int:
    """Cuenta los avisos de la hora seguida más cargada, (t - 1 h, t], con `times` en orden.

    Una ventana que se desliza: con cada aviso como el último de su hora, `oldest` avanza hasta
    el primero que aún cae dentro de ella.
    """
    most, oldest = 0, 0
    for newest, t in enumerate(times):
        while times[oldest] <= t - HOUR_MS:
            oldest += 1
        most = max(most, newest - oldest + 1)
    return most


def longest_silence(
    times: Sequence[int], since: int, until: int, missing: Missing = ()
) -> tuple[int, int, int, int]:
    """Busca el silencio más largo: de dónde a dónde va, cuánto dura y cuántas velas faltan en él.

    Cuenta los bordes del tramo; sin avisos, el tramo entero. Se mide sobre las velas que hay: lo
    que tapa un hueco del catálogo (`missing`) no es la alarma callada sino velas que faltan, y
    no cuenta. Entre dos igual de largos, el último.

    :returns: desde, hasta, su duración en ms sin los huecos y cuántas velas faltan dentro.
    """
    edges = [since, *times, until]
    quiet, quiet_from, quiet_to = max(
        (b - a - covered(a, b, missing)[0], a, b) for a, b in itertools.pairwise(edges)
    )
    return quiet_from, quiet_to, quiet, covered(quiet_from, quiet_to, missing)[1]


def covered(a: int, b: int, missing: Missing) -> tuple[int, int]:
    """Dice cuánto de (`a`, `b`] tapan los huecos de `missing`: en ms y en velas."""
    ms = bars = 0
    for lo, hi, n in missing:
        if (overlap := min(b, hi) - max(a, lo)) > 0:
            ms += overlap
            bars += n * overlap // (hi - lo)  # exacto: los huecos van en velas enteras
    return ms, bars


def at_night(times: Sequence[int], zone: ZoneInfo) -> int:
    """Cuenta los avisos que suenan de noche en `zone`: los de `NIGHT_HOURS`, por su cierre."""
    night_start, night_end = NIGHT_HOURS
    return sum(
        night_start <= datetime.fromtimestamp(t / 1000, tz=zone).hour < night_end for t in times
    )


def rhythm_text(measured: dict) -> list[str]:
    """Escribe el ritmo como texto copiable, en inglés: una línea por alarma y otra por regla."""
    span = duration(measured["until"] - measured["since"])
    night = "{:02}:00-{:02}:00".format(*measured["night_hours"])
    lines = [
        f"rhythm over {span} (per day: 24 h blocks from the first bar; at night: "
        f"{night} in {measured['time_zone']}):"
    ]
    if missing := measured["missing_bars"]:
        outside = measured["missing_bars_outside"]
        where = f", {outside} before the first bar or after the last" if outside else ""
        lines.append(
            f"  {plural(missing, 'bar')} of the requested range missing in the catalog{where}: "
            "the silences leave them out, the per-day counts do not (a block with a gap has fewer "
            "alerts)"
        )
    for name, paced in measured["alarms"].items():
        lines.append(f"  {name}: {pace_text(paced['all'])}")
        lines += [f"    {rule}: {pace_text(p)}" for rule, p in paced["rules"].items()]
    return lines


def pace_text(p: dict) -> str:
    """Escribe el ritmo de `pace` en una línea."""
    median = "n/a" if p["per_day_median"] is None else f"{p['per_day_median']:g}"
    quiet_from, quiet_to = (utc_text(t) for t in p["longest_silence"])
    left_out = p["longest_silence_missing_bars"]
    gap = f", leaving out {plural(left_out, 'missing bar')}" if left_out else ""
    return (
        f"{plural(p['alerts'], 'alert')}; per day median {median}, max {p['per_day_max']}; "
        f"max in one hour {p['max_in_one_hour']}; longest silence "
        f"{duration(p['longest_silence_ms'])} ({quiet_from} to {quiet_to} UTC{gap}); "
        f"at night {p['at_night']}"
    )


def plural(n: int, word: str) -> str:
    """Escribe "1 alert" o "2 alerts": el número y la palabra, en plural si no es 1."""
    return f"{n} {word}{'' if n == 1 else 's'}"


def utc_text(ms: int) -> str:
    """Escribe una hora en ms como "2026-12-07 10:00", en UTC."""
    return f"{pd.Timestamp(ms, unit='ms', tz='UTC'):%Y-%m-%d %H:%M}"


def duration(ms: int) -> str:
    """Escribe una duración en minutos, horas o días, la unidad que se lea mejor."""
    if ms < HOUR_MS:
        return f"{ms / 60_000:g} min"
    if ms < 2 * DAY_MS:
        return f"{ms / HOUR_MS:.1f} h"
    return f"{ms / DAY_MS:.1f} days"


# --- El contador ----------------------------------------------------------------------------


@dataclass
class Tried:
    """Lo probado de una clase de alarma, con todos los instrumentos juntos."""

    configs: set[str] = field(default_factory=set)  # `alarm_sha256` distintos, en bruto
    codeless: set[str] = field(default_factory=set)  # `codeless_sha256` distintos
    replays: set[str] = field(default_factory=set)  # los `replay_id` en que se repitió
    unrecorded: set[str] = field(default_factory=set)  # los de `replays` guardados sin apuntar
    first: pd.Timestamp | None = None  # cuándo empezó la primera repetición (su `replay_id`)
    last: pd.Timestamp | None = None  # y la última


def tried(events: Iterable[dict], unrecorded: Iterable[dict] = ()) -> dict[str, Tried]:
    """Cuenta, por clase de alarma (su `path`), las configs probadas en los `alarm_replay`.

    `events`, los del registro; `unrecorded`, los de las huérfanas, leídos de su `replay.json`.
    Se salta lo que no sea un `alarm_replay` que se pueda leer (`unreadable`): `tried_text` lo
    cuenta aparte. Todo es BTC: cambiar el instrumento en el TOML es otra config, pero no otro
    contador.
    """
    out: dict[str, Tried] = {}
    for event, saved_only in [*((e, False) for e in events), *((e, True) for e in unrecorded)]:
        if unreadable(event):
            continue
        replay_id = event["replay_id"]
        when = started(replay_id)
        for alarm in event["alarms"]:
            found = out.setdefault(alarm["path"], Tried())
            found.configs.add(alarm["alarm_sha256"])
            found.codeless.add(alarm["codeless_sha256"])
            found.replays.add(replay_id)
            if saved_only:
                found.unrecorded.add(replay_id)
            found.first = when if found.first is None else min(found.first, when)
            found.last = when if found.last is None else max(found.last, when)
    return dict(sorted(out.items()))


def unreadable(event: object) -> str | None:
    """Dice por qué un `alarm_replay` no se puede contar, o None si se puede.

    Hace falta `"event": "alarm_replay"`, un `replay_id` como el id de un run (de él sale la
    hora) y una lista de alarmas, cada una con su `path` y sus dos hashes. Lo demás del evento,
    el contador no lo lee.
    """
    if not isinstance(event, dict):
        return "not an object"
    if event.get("event") != EVENT:
        return f"its event is {event.get('event')!r}, not {EVENT!r}"
    replay_id = event.get("replay_id")
    if not isinstance(replay_id, str) or trials.ID.fullmatch(replay_id) is None:
        return f"its replay_id {replay_id!r} is not like a run id"
    try:
        started(replay_id)
    except ValueError:
        return f"its replay_id {replay_id} has no valid date"
    alarms = event.get("alarms")
    keys = ("path", "alarm_sha256", "codeless_sha256")
    if not isinstance(alarms, list) or not alarms:
        return "no list of alarms"
    if not all(
        isinstance(a, dict) and all(isinstance(a.get(k), str) for k in keys) for a in alarms
    ):
        return f"an alarm without its {', '.join(keys)}"
    return None


def started(replay_id: str) -> pd.Timestamp:
    """Devuelve cuándo empezó una repetición: la hora UTC con que empieza su `replay_id`.

    :raises ValueError: si no empieza por una fecha válida.
    """
    return pd.Timestamp(datetime.strptime(replay_id[:15], "%Y%m%d-%H%M%S"), tz="UTC")


def recorded_replays(root: Path) -> list[tuple[int, dict]]:
    """Lee los `alarm_replay` del registro de `root`, con su número de línea.

    `trials.read` da los eventos sin su línea, y el contador la necesita para decir cuál no se
    lee. Lo que no es JSON ya lo avisa la cadena (`Registry.problems`): aquí se salta.
    """
    path = root / trials.LOG
    if not path.exists():
        return []
    with open(path, "rb") as f:
        fcntl.flock(f, fcntl.LOCK_SH)  # como `trials.read`: nunca una línea a medio escribir
        lines = f.read().splitlines()
    found = []
    for n, raw in enumerate(lines, start=1):
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("event") == EVENT:
            found.append((n, event))
    return found


@dataclass
class Saved:
    """Lo que hay en `alarm-runs/` frente a lo apuntado en el registro."""

    orphans: dict[str, dict] = field(default_factory=dict)  # sin evento: el de su replay.json
    broken: list[str] = field(default_factory=list)  # sin evento, con un replay.json ilegible
    missing: list[str] = field(default_factory=list)  # apuntadas sin carpeta
    changed: list[str] = field(default_factory=list)  # con un alerts.jsonl que no es el apuntado
    record_changed: list[str] = field(default_factory=list)  # con otro evento en su replay.json
    partial: list[str] = field(default_factory=list)  # `.<id>.partial`: un guardado a medias


def saved(out: Path, ids: set[str], events: Iterable[dict]) -> Saved:
    """Compara `out` (`alarm-runs/`) con las repeticiones apuntadas.

    `ids`, los `replay_id` de todas las líneas `alarm_replay`, también las que no se leen (su
    carpeta no es huérfana: ya cuentan como "unreadable"); `events`, las que se leen.
    """
    names = sorted(d.name for d in out.iterdir() if d.is_dir()) if out.is_dir() else []
    folders = {n for n in names if not n.startswith(".")}
    found = Saved(partial=[n for n in names if n.startswith(".") and n.endswith(".partial")])
    for name in sorted(folders - ids):
        if (event := saved_event(out / name)) is None:
            found.broken.append(name)
        else:
            found.orphans[name] = event
    recorded = {e["replay_id"]: e for e in events}
    found.missing = sorted(set(recorded) - folders)
    for replay_id, event in sorted(recorded.items()):
        if replay_id not in folders:
            continue
        if output_sha256(out / replay_id) != event.get("output_sha256"):
            found.changed.append(replay_id)
        elif not record_matches(out / replay_id, event):
            found.record_changed.append(replay_id)
    return found


def read_record(directory: Path) -> dict | None:
    """Lee el `replay.json` de una repetición: None si no se lee o no es de este formato (`v`)."""
    try:
        record = json.loads((directory / RECORD).read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("v") != RECORD_V:
        return None
    return record


def record_matches(directory: Path, line: dict) -> bool:
    """Dice si el evento del `replay.json` de una repetición es el de su línea del registro.

    El de la línea, sin `v`, `at` ni `prev`. Su salida se comprueba aparte, por `output_sha256`.
    El ritmo no se vuelve a medir: es el que se midió al repetir, como el `metrics.json` de un
    run, y retocar cómo se mide no cambia las repeticiones guardadas.
    """
    record = read_record(directory)
    event = {k: v for k, v in line.items() if k not in ("v", "at", "prev")}
    return record is not None and record.get("event") == event


def saved_event(directory: Path) -> dict | None:
    """Lee el evento del `replay.json` de una repetición: None si no se lee o no es de ella."""
    record = read_record(directory)
    event = None if record is None else record.get("event")
    if unreadable(event) or not isinstance(event, dict) or event["replay_id"] != directory.name:
        return None
    return event


def tried_text(root: Path) -> tuple[list[str], list[str]]:
    """Escribe el contador del registro de `root`, y los avisos sobre lo que no cuadra.

    Cuentan también las huérfanas (guardadas en `alarm-runs/` sin su evento): una repetición
    vista es un intento, se apuntara o no. Se leen de su `replay.json`, que nada ancla: pueden
    sumar, nunca restar. Lo que no se puede leer (una línea mal formada, un `replay.json` roto)
    cuenta como "unreadable", sin clase.

    :returns: las líneas del contador (en inglés, copiables) y las de los avisos.
    """
    warnings, events, ids, bad = [], [], set(), 0
    for n, event in recorded_replays(root):
        if isinstance(event.get("replay_id"), str):
            ids.add(event["replay_id"])
        if reason := unreadable(event):
            bad += 1
            warnings.append(
                f"warning: line {n} of {root / trials.LOG} is an {EVENT} that cannot be read "
                f"({reason}): counted as unreadable"
            )
        else:
            events.append(event)
    out = alarm_runs_location(root)
    found = saved(out, ids, events)
    bad += len(found.broken)
    lines = []
    for path, counted in tried(events, found.orphans.values()).items():
        unrecorded = len(counted.unrecorded)
        lines.append(
            f"{path.split(':')[-1]} ({path}): at least {plural(len(counted.configs), 'config')} "
            f"tried ({len(counted.codeless)} without counting code changes), in "
            f"{plural(len(counted.replays), 'replay')}"
            f"{f', including {unrecorded} saved but not recorded' if unrecorded else ''}, "
            f"from {when_text(counted.first)} to {when_text(counted.last)} UTC"
        )
    if bad:
        lines.append(f"plus {plural(bad, 'unreadable replay')}, of no alarm (see the warnings)")
    if lines:
        lines.append(
            "at least: tuning an alarm by eye on the chart leaves no trace, so more were tried"
        )
    else:
        lines.append(f"no alarm replays in {root / trials.LOG}")
    return lines, warnings + saved_text(out, found)


def when_text(when: pd.Timestamp | None) -> str:
    """Escribe una hora como "2026-12-07 10:00" (en UTC), o "?" si no hay."""
    return "?" if when is None else f"{when:%Y-%m-%d %H:%M}"


SHOWN = 3  # cuántos ids enseña una nota que puede crecer sin fin


def saved_text(out: Path, found: Saved) -> list[str]:
    """Escribe los avisos sobre `alarm-runs/` (`saved`), una línea por tipo."""
    where, lines = f"{out}/", []
    if found.orphans:
        lines.append(
            f"warning: {plural(len(found.orphans), 'replay')} in {where} with no {EVENT} in "
            "the registry (recording failed, or the line is gone: check the chain), counted from "
            f"{RECORD}, which nothing anchors: {', '.join(found.orphans)}"
        )
    if found.broken:
        lines.append(
            f"warning: {plural(len(found.broken), 'replay')} in {where} with no {EVENT} in "
            f"the registry and with a {RECORD} that cannot be read, counted as unreadable: "
            f"{', '.join(found.broken)}"
        )
    if found.partial:
        lines.append(
            f"warning: {plural(len(found.partial), 'unfinished save')} in {where} (a replay died "
            "while saving it, or is saving it right now): not counted, and safe to delete once "
            f"no replay is running: {', '.join(found.partial)}"
        )
    if found.changed:
        lines.append(
            f"warning: {plural(len(found.changed), 'replay')} in {where} with an {ALERTS} that "
            f"is not the recorded one: {', '.join(found.changed)}"
        )
    if found.record_changed:
        lines.append(
            f"warning: {plural(len(found.record_changed), 'replay')} in {where} with a {RECORD} "
            f"that is not the recorded event: {', '.join(found.record_changed)}"
        )
    if found.missing:
        more = len(found.missing) - SHOWN
        lines.append(
            f"note: {plural(len(found.missing), 'recorded replay')} with no saved output in "
            f"{where}: still counted (the registry keeps the hashes); the output is not "
            "recovered, and replaying makes a new replay, to compare by output_sha256: "
            f"{', '.join(found.missing[:SHOWN])}{f' and {more} more' if more > 0 else ''}"
        )
    return lines


def output_sha256(directory: Path) -> str | None:
    """Calcula el sha256 del `alerts.jsonl` de una repetición; None si no se puede leer."""
    try:
        return hashlib.sha256((directory / ALERTS).read_bytes()).hexdigest()
    except OSError:
        return None
