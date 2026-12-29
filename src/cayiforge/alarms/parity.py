"""Comparar el vivo con el Lab: la orden `parity` (docs/alarmas.md, "Comparar el vivo con el Lab").

Lee una copia del estado del vivo (`layout`: `seen/`, `outbox/alarms/` y, de `live/`, `cursor/`,
`since/`, `engines/` y `active`), repite en el PC cada alarma que el vivo vigilaba con el
`replay_catalog` de siempre y compara por `id` los avisos del Lab con los del vivo, también los
silenciados. Cada diferencia se explica con una sola causa (`classify`); `not_watched` y
`unexplained` son fallos. Es lo que
TradingView llama "repainting": lo que se calcula en tiempo real no es siempre lo que se calcula
sobre la historia.

No escribe nada: ni en el registro de pruebas (no llama a `lab.record_replay`), ni en
`alarm-runs/`, ni en el estado, ni en el catálogo. Queda fuera de `config.ENGINE`, como `live.py`
y `lab.py`: comparar no decide dónde suena una alarma.
"""

import itertools
import json
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

import pandas as pd
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.alarms import config, lab, layout, live, replay
from cayiforge.alarms.alert import Alert, is_int
from cayiforge.alarms.base import Candle, candle
from cayiforge.alarms.config import AlarmSpec
from cayiforge.data import recorded
from cayiforge.data.bars import INTERVALS, Interval

PARITY_V = 1  # la versión del formato de la salida, para la página Alerts
CAUSES = (
    "version",
    "inactive",
    "corrected",
    "catalog_gap",
    "live_down",
    "not_watched",
    "unexplained",
)
FAILURES = ("not_watched", "unexplained")  # las causas que son un fallo
CAUSE_TEXT = {
    "version": "other version",
    "inactive": "not active",
    "corrected": "corrected bar",
    "catalog_gap": "catalog gap",
    "live_down": "live down",
    "not_watched": "not watched",
    "unexplained": "unexplained",
}
SIDE_TEXT = {"lab": "only in the Lab", "live": "only live"}
OHLC = ("open", "high", "low", "close")


class Envelope(NamedTuple):
    """Un aviso del vivo leído de la bandeja, con el silencio que llevaba (`muted`)."""

    alert: Alert
    muted: str | None


class Gap(NamedTuple):
    """Un hueco que el vivo dijo (`missed`): sus alarmas y cada hueco, (primer, último) cierre."""

    instrument: str
    bar: str
    alarms: frozenset[str]
    holes: tuple[tuple[int, int], ...]
    id: str


@dataclass
class Outbox:
    """Lo que se lee de la bandeja: avisos, huecos y los sobres que no se pudieron leer."""

    alerts: list[Envelope] = field(default_factory=list)
    gaps: list[Gap] = field(default_factory=list)
    unreadable: list[tuple[str, str]] = field(default_factory=list)  # (ruta, por qué)


@dataclass(frozen=True)
class Difference:
    """Un aviso que da un lado y no el otro (`side`: "lab" o "live"), con su causa."""

    side: str
    alert: Alert
    cause: str
    detail: str


@dataclass
class AlarmParity:
    """La comparación de una alarma: cuántos iguales, las diferencias o por qué no se comparó."""

    alarm_sha256: str
    name: str | None
    instrument: str | None = None
    bar: str | None = None
    equal: int = 0
    differences: list[Difference] = field(default_factory=list)
    live_engines: list[str] = field(default_factory=list)  # los `engine_sha256` de sus sobres
    not_compared: str | None = None

    def causes(self) -> Counter[str]:
        """Cuenta las diferencias por causa."""
        return Counter(d.cause for d in self.differences)

    def lab_only(self) -> int:
        """Cuenta los avisos que da el Lab y no el vivo."""
        return sum(d.side == "lab" for d in self.differences)

    def live_only(self) -> int:
        """Cuenta los avisos que da el vivo y no el Lab."""
        return sum(d.side == "live" for d in self.differences)


class Coverage(NamedTuple):
    """Las velas de un par que tiene el catálogo con cierre en el tramo, frente a las que caben.

    `have` de `expected`; si le falta la cola, `behind_from` es el cierre desde el que falta.
    """

    instrument: str
    bar: str
    have: int
    expected: int
    behind_from: int | None


class Versions(NamedTuple):
    """Cuántas velas de un par vio el vivo (`bars`) y cuántas en más de una versión (`changed`)."""

    instrument: str
    bar: str
    bars: int
    changed: int


@dataclass
class Parity:
    """El resultado de `compare`: una entrada por alarma, lo ilegible y los avisos de lectura."""

    start: pd.Timestamp
    end: pd.Timestamp
    engine_sha256: str
    alarms: list[AlarmParity] = field(default_factory=list)
    unreadable: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    versions: list[Versions] = field(default_factory=list)
    coverage: list[Coverage] = field(default_factory=list)

    def causes(self) -> Counter[str]:
        """Cuenta las diferencias de todas las alarmas por causa."""
        return sum((a.causes() for a in self.alarms), Counter[str]())

    def failed(self) -> Counter[str]:
        """Cuenta las diferencias que son un fallo (`FAILURES`), por causa."""
        causes = self.causes()
        return Counter({c: causes[c] for c in FAILURES if causes[c]})

    def compared(self) -> int:
        """Cuenta las alarmas que se compararon."""
        return sum(a.not_compared is None for a in self.alarms)

    def not_compared(self) -> int:
        """Cuenta las alarmas que vigilaba el vivo y no se pudieron repetir."""
        return sum(a.not_compared is not None for a in self.alarms)

    def behind(self) -> int:
        """Cuenta los pares cuyo catálogo no llega al final del tramo."""
        return sum(c.behind_from is not None for c in self.coverage)

    def ok(self) -> bool:
        """Dice si todo cuadra: algo comparado, ningún fallo, nada sin comparar ni ilegible.

        Lo que no se pudo mirar cuenta como fallo: una comparación que no compara no es un
        aprobado, y tampoco la de un tramo cuyo final aún no está en el catálogo.
        """
        return bool(self.compared()) and not (
            self.failed() or self.not_compared() or self.unreadable or self.behind()
        )


def ms(t: pd.Timestamp) -> int:
    """Pasa una hora de pandas a ms UTC, como los avisos."""
    return t.value // lab.NS_PER_MS


# --- Leer la copia del estado ---------------------------------------------------------------


def holes_of(data: Mapping[str, object]) -> tuple[tuple[int, int], ...]:
    """Lee los huecos de un sobre `missed`: una lista no vacía de `[primer, último]` en ms.

    :raises ValueError: si no lo son.
    """
    raw = data.get("holes")
    if not isinstance(raw, list) or not raw:
        raise ValueError("a missed envelope needs its holes")
    out = []
    for hole in raw:
        if not (isinstance(hole, list) and len(hole) == 2 and all(map(is_int, hole))):
            raise ValueError("each hole is [first, last], in ms")
        if hole[0] > hole[1]:
            raise ValueError("a hole needs first <= last")
        out.append((hole[0], hole[1]))
    return tuple(out)


def read_outbox(state: Path) -> Outbox:
    """Lee los sobres de `<state>/outbox/alarms/`: avisos (`alert`) y huecos (`missed`).

    Cada aviso pasa `Alert.from_json` (formato y `id`), y el nombre del archivo tiene que ser su
    id. Los resúmenes (`summary`) solo repiten ids, y los de prueba (`test`, de `deploy-alarms.sh
    test`) no son de ninguna alarma: se saltan. Lo que no se puede leer se apunta en `unreadable`,
    sin parar.
    """
    out = Outbox()
    for path in sorted(layout.outbox(state).glob("*.json")):
        try:
            env = json.loads(path.read_text())
            if not isinstance(env, dict) or env.get("id") != path.stem:
                raise ValueError("not an envelope whose id is its file name")
            data = env.get("data")
            if not isinstance(data, dict):
                raise ValueError("an envelope without data")
            kind = data.get("kind")
            if kind == "alert":
                fields = {k: v for k, v in data.items() if k not in ("fresh", "muted")}
                alert = Alert.from_json(live.canonical(fields))
                muted = data.get("muted")
                if alert.id != path.stem or not (muted is None or isinstance(muted, str)):
                    raise ValueError("the alert does not match its envelope")
                out.alerts.append(Envelope(alert, muted))
            elif kind == "missed":
                instrument, bar, alarms = (
                    data.get("instrument"),
                    data.get("bar"),
                    data.get("alarms"),
                )
                if not (isinstance(instrument, str) and isinstance(bar, str)):
                    raise ValueError("a missed envelope needs its instrument and bar")
                if not (isinstance(alarms, list) and alarms and all(
                    isinstance(a, str) and live.SHA256.fullmatch(a) for a in alarms
                )):  # fmt: skip
                    raise ValueError("a missed envelope needs the alarm_sha256 of its alarms")
                gap = Gap(instrument, bar, frozenset(alarms), holes_of(data), path.stem)
                out.gaps.append(gap)
            elif kind not in ("summary", "test"):
                raise ValueError(f"unknown kind {kind!r}")
        # json.JSONDecodeError es un ValueError; RecursionError, un JSON con miles de corchetes.
        except (ValueError, OSError, RecursionError) as exc:
            out.unreadable.append((str(path), str(exc)))
    return out


def read_ints(folder: Path) -> tuple[dict[str, int], list[tuple[str, str]]]:
    """Lee los archivos `<sha256>` de `folder` (cursores, `since/`, `engines/`): un entero cada uno.

    :returns: los valores por nombre y los que no se pudieron leer, (ruta, por qué).
    """
    values: dict[str, int] = {}
    unreadable: list[tuple[str, str]] = []
    for path in sorted(folder.glob("*")):
        if not live.SHA256.fullmatch(path.name):
            continue
        try:
            value = live.read_int(path)
        except (ValueError, OSError) as exc:
            unreadable.append((str(path), str(exc)))
            continue
        if value is not None:
            values[path.name] = value
    return values, unreadable


def read_since(folder: Path) -> tuple[dict[str, list[live.Watch]], list[tuple[str, str]]]:
    """Lee `since/`: por `alarm_sha256`, los tramos en que el vivo vigiló la alarma (`live.Watch`).

    :returns: los tramos por nombre (solo los que tienen alguno) y los archivos que no se pudieron
        leer, (ruta, por qué).
    """
    values: dict[str, list[live.Watch]] = {}
    unreadable: list[tuple[str, str]] = []
    for path in sorted(folder.glob("*")):
        if not live.SHA256.fullmatch(path.name):
            continue
        try:
            watches = live.read_since(path)
        except (ValueError, OSError) as exc:
            unreadable.append((str(path), str(exc)))
            continue
        if watches:
            values[path.name] = watches
    return values, unreadable


def config_index(configs: Path) -> dict[str, list[AlarmSpec]]:
    """Carga las configs de `configs` (menos `live.toml`) y las indexa por `alarm_sha256`.

    Una que no carga se salta: si era la que hacía falta, lo dirá la alarma sin comparar.
    """
    index: dict[str, list[AlarmSpec]] = {}
    for path in sorted(configs.glob("*.toml")):
        if path.name == "live.toml":
            continue
        try:
            spec = config.load(path)
        except (ValueError, OSError):  # tomllib.TOMLDecodeError es un ValueError
            continue
        index.setdefault(spec.alarm_sha256, []).append(spec)
    return index


def find_spec(index: Mapping[str, list[AlarmSpec]], sha: str, name: str | None) -> AlarmSpec | None:
    """Devuelve la config con ese `alarm_sha256`; si hay varias, la que se llama `name`."""
    found = index.get(sha, [])
    return next((s for s in found if s.name == name), found[0] if found else None)


def ohlc(row: Mapping[str, object]) -> tuple[float, ...]:
    """Devuelve lo que ve una alarma de una vela de la API: su OHLC, sin el volumen."""
    return tuple(float(str(row[k])) for k in "ohlc")


@dataclass
class SeenPair:
    """Lo que vio el vivo de un par: cada vela cerrada con sus versiones, y cuándo llegó cada una.

    `changes` guarda, por cierre (ms), `(fin, vela)` cada vez que una respuesta la trajo distinta
    de la anterior: la primera es la que el vivo evaluó, y la de un `fin` dado es la última
    anterior a él.
    """

    changes: dict[int, list[tuple[int, dict]]] = field(default_factory=dict)
    newest: int | None = None  # el `fin` (ms) de la respuesta más nueva que vale
    skipped: list[str] = field(default_factory=list)

    def first_fin(self, close: int) -> int | None:
        """Devuelve el `fin` de la primera respuesta que trajo cerrada esa vela, o None."""
        found = self.changes.get(close)
        return found[0][0] if found else None

    def as_of(self, close: int, fin: int) -> dict | None:
        """Devuelve esa vela como estaba en la última respuesta con `fin` hasta `fin`, o None."""
        last = None
        for when, row in self.changes.get(close, ()):
            if when > fin:
                break
            last = row
        return last

    def changed(self) -> int:
        """Cuenta las velas que el vivo vio en más de una versión."""
        return sum(len({ohlc(r) for _, r in found}) > 1 for found in self.changes.values())


def read_seen(folder: Path, interval: Interval, since: int, until: int) -> SeenPair:
    """Lee lo que vio el vivo de un par, con cierre en [since, until), de la respuesta más vieja.

    Cada archivo de `seen/` pasa la misma comprobación que en el vivo (`live.responses`), y solo
    cuentan sus velas cerradas (con otra detrás en la misma respuesta).
    """
    step = live.step_ms(interval)
    out = SeenPair()
    # Una respuesta no trae más de `MAX_ROWS` velas: una pedida más tarde no llega a `until`.
    ends = (since, until + recorded.MAX_ROWS * step)
    for response in live.responses(folder, interval, newest_first=False, ends=ends):
        if response.problem is not None or response.end is None:
            out.skipped.append(f"{response.path}: {response.problem}")
            continue
        out.newest = response.end
        for row in response.closed:
            close = row["t"] + step
            if since <= close < until:
                versions = out.changes.setdefault(close, [])
                if not versions or ohlc(versions[-1][1]) != ohlc(row):
                    versions.append((response.end, row))
    return out


def catalog_candles(catalog: Path, spec: AlarmSpec, since: int, until: int) -> dict[int, Candle]:
    """Lee del catálogo las velas del par de `spec` con cierre en [since, until) (`base.Candle`)."""
    bars = replay.catalog_bars(
        ParquetDataCatalog(str(catalog)),
        spec,
        pd.Timestamp(since, unit="ms", tz="UTC"),
        pd.Timestamp(until, unit="ms", tz="UTC"),
    )
    return {c.close_ms: c for c in map(candle, bars)}


# --- Explicar una diferencia ----------------------------------------------------------------


@dataclass
class Evidence:
    """Lo que se sabe de un par para explicar sus diferencias."""

    step: int
    engine: str  # el `engine_sha256` de este proceso
    engines: dict[str, int]  # por `engine_sha256`, la primera vela que evaluó (`engines/`)
    catalog: dict[int, Candle]
    seen: SeenPair
    gaps: list[Gap]
    cursors: dict[str, int]
    since: dict[str, list[live.Watch]]
    active: set[str] | None  # las alarmas de `active`; None si la copia no lo trae
    live_ids: dict[tuple[str, int], set[str]]  # por (alarma, vela), los ids que dio el vivo
    replays: dict[tuple[str, int], set[str]] = field(default_factory=dict)  # lo ya repetido


def not_evaluated(alert: Alert, ev: Evidence) -> tuple[str, str] | None:
    """Dice por qué el vivo no evaluó la vela de un aviso que solo da el Lab, o None si la evaluó.

    `inactive`: antes de que empezara a vigilar la alarma (`since/`), entre dos tramos en que la
    vigiló (se quitó de live.toml y volvió), o tras su cursor cuando ya no está en `active` (se
    quitó y no ha vuelto). `not_watched`: tras su cursor, activa, con la
    vela ya en una respuesta anterior a la última: el ciclo pudo y no la evaluó, un fallo.
    `live_down`: tras su cursor, con la vela solo en la última respuesta o en ninguna: la copia
    acaba antes de que la evaluara.
    """
    sha, close = alert.alarm_sha256, alert.bar_close
    watches, cursor = ev.since[sha], ev.cursors[sha]
    if close < watches[0].first:
        first = utc(watches[0].first)
        return "inactive", f"the live watched this alarm from the bar closing {first}"
    for watch, back in itertools.pairwise(watches):
        if watch.last is not None and watch.last < close < back.first:
            return "inactive", (
                f"the live stopped watching this alarm after the bar closing {utc(watch.last)} "
                f"and watched it again from the bar closing {utc(back.first)}"
            )
    if close <= cursor:
        return None
    if ev.active is not None and sha not in ev.active:
        return "inactive", (
            f"the live stopped watching this alarm after the bar closing {utc(cursor)} "
            "(not in its live.toml)"
        )
    first = ev.seen.first_fin(close)
    if first is not None and ev.seen.newest is not None and first < ev.seen.newest:
        return "not_watched", (
            f"the live had this bar from {utc(first)} but its cursor stayed at {utc(cursor)}"
        )
    return "live_down", f"after the live's cursor ({utc(cursor)}) and its last response in seen/"


def other_engine(alert: Alert, side: str, ev: Evidence) -> str | None:
    """Dice si el vivo corría otro motor en esa vela, y cuál.

    Un aviso del vivo lleva su `engine_sha256`. Para uno que solo da el Lab, el motor del vivo
    en esa vela es el de `engines/` con el comienzo más nuevo hasta ella; sin ninguno, no se sabe.
    """
    if side == "live":
        return alert.engine_sha256 if alert.engine_sha256 != ev.engine else None
    before = {e: s for e, s in ev.engines.items() if s <= alert.bar_close}
    if not before:
        return None
    engine = max(before, key=lambda e: before[e])
    return engine if engine != ev.engine else None


def corrected(alert: Alert, spec: AlarmSpec, needed: Sequence[int], ev: Evidence) -> str | None:
    """Demuestra que el vivo vio las velas de otra forma, y que eso explica la diferencia.

    Repite la alarma sobre las velas como las vio el vivo al evaluar la del aviso: cada una en la
    versión de la primera respuesta que trajo cerrada la del aviso. Si da lo que dio el vivo en
    esa vela, y alguna de esas velas no es la del catálogo, la diferencia está explicada: dice
    cuál. Si no, None.
    """
    first = ev.seen.first_fin(alert.bar_close)
    if first is None:
        return None
    rows = {r["t"]: r for c in needed if (r := ev.seen.as_of(c, first)) is not None}
    bars = live.to_bars(rows, spec.instrument, INTERVALS[spec.bar])
    key = (spec.alarm_sha256, alert.bar_close)
    if key not in ev.replays:
        again = replay.replay([spec], bars)
        ev.replays[key] = {a.id for a in again if a.bar_close == alert.bar_close}
    if ev.replays[key] != ev.live_ids.get(key, set()):
        return None
    for theirs in sorted(map(candle, bars)):
        ours = ev.catalog.get(theirs.close_ms)
        if ours is not None and theirs != ours:
            fields = [
                f"{name} {live.number(getattr(ours, name))} in the catalog, "
                f"{live.number(getattr(theirs, name))} live"
                for name in OHLC
                if getattr(ours, name) != getattr(theirs, name)
            ]
            return (
                f"bar closing {utc(theirs.close_ms)}: {', '.join(fields)} (as the live saw it at "
                f"{utc(first)}, replaying it gives what the live gave)"
            )
    return None


def own_gap(alert: Alert, side: str, needed: Sequence[int], ev: Evidence) -> str | None:
    """Dice si el vivo dijo que le faltaban velas que necesitaba esta alarma (`missed`).

    Para un aviso que solo da el Lab vale cualquiera de las que importan; para uno que solo dio
    el vivo, solo las de su calentamiento: la del aviso la tuvo, puesto que sonó.
    """
    closes = needed if side == "lab" else needed[1:]
    for gap in ev.gaps:
        if alert.alarm_sha256 not in gap.alarms:
            continue
        for first, last in gap.holes:
            if any(first <= close <= last for close in closes):
                return (
                    f"the live missed bars from {lab.utc_text(first)} to {utc(last)} "
                    f"(envelope {gap.id[:8]})"
                )
    return None


def classify(alert: Alert, side: str, spec: AlarmSpec, ev: Evidence) -> tuple[str, str]:
    """Explica una diferencia con una causa (`CAUSES`) y el detalle.

    Las velas que importan son la del aviso y las `lead` anteriores: las que necesita la alarma
    para sonar como con toda la historia. Por orden: si el vivo no evaluó esa vela (solo para
    un aviso del Lab), otro motor, una vela corregida (demostrada), un hueco del catálogo, un
    hueco que dijo el vivo de esa alarma y, si nada encaja, `unexplained`.
    """
    needed = [alert.bar_close - k * ev.step for k in range(spec.lead + 1)]
    if side == "lab" and (why := not_evaluated(alert, ev)):
        return why
    if engine := other_engine(alert, side, ev):
        return "version", f"live engine {engine[:8]}, here {ev.engine[:8]}"
    if detail := corrected(alert, spec, needed, ev):
        return "corrected", detail
    if missing := [c for c in needed if c not in ev.catalog]:
        return "catalog_gap", (
            f"the catalog lacks {lab.plural(len(missing), 'bar')} it needs "
            f"(the latest closing {utc(missing[0])})"
        )
    if detail := own_gap(alert, side, needed, ev):
        return "live_down", detail
    unseen = sum(ev.seen.first_fin(c) is None for c in needed)
    return "unexplained", (
        f"seen/ lacks {lab.plural(unseen, 'bar')} it needs, with no missed envelope"
        if unseen
        else ""
    )


def utc(ms: int) -> str:
    """Escribe una hora en ms en UTC, con la zona: "2026-12-07 10:00 UTC"."""
    return f"{lab.utc_text(ms)} UTC"


# --- Comparar -------------------------------------------------------------------------------


def compare(
    state: Path,
    start: pd.Timestamp,
    end: pd.Timestamp,
    catalog: Path = Path("data/catalog"),
    configs: Path = Path("configs/alarms"),
) -> Parity:
    """Compara los avisos del vivo (la copia `state`) con los del Lab, con vela en [start, end).

    Las alarmas que se comparan son las que el vivo vigilaba en el tramo: las que tienen avisos
    en él, un cursor desde `start` o están en `active` (sin `active`, las que empezó a vigilar
    antes de `end`). La config de cada una sale de `configs`, por
    su `alarm_sha256` (el nombre del sobre solo desempata). Solo lee.

    :raises ValueError: si `state` o `catalog` no son carpetas, a la copia le faltan `cursor/` o
        `since/` (una copia a medias no explica nada), o `start` no va antes que `end`.
    :raises RuntimeError: lo de `replay` (una clave a mano, o el código cambió durante la
        repetición).
    """
    if not state.is_dir():
        raise ValueError(f"the state copy {state} is not a folder")
    for needed in (layout.cursor(state), layout.since(state)):
        if not needed.is_dir():
            what = needed.relative_to(state)
            raise ValueError(f"the state copy has no {what}/ folder: copy the whole state")
    if not catalog.is_dir():
        raise ValueError(f"the catalog {catalog} is not a folder")
    if start >= end:
        raise ValueError(f"--start ({start}) must be before --end ({end})")
    start_ms, end_ms = ms(start), ms(end)
    box = read_outbox(state)
    cursors, bad_cursors = read_ints(layout.cursor(state))
    since, bad_since = read_since(layout.since(state))
    engines, bad_engines = read_ints(layout.engines(state))
    active = live.read_active(state) if layout.active(state).exists() else None
    done = Parity(
        start,
        end,
        config.loaded_engine_sha256(),
        unreadable=box.unreadable + bad_cursors + bad_since + bad_engines,
    )
    if active is None:
        done.warnings.append(
            "the state copy has no active file: an alarm removed from live.toml looks not watched"
        )
    live_by_sha: dict[str, list[Envelope]] = {}
    names: dict[str, str] = {}
    for env in box.alerts:
        names[env.alert.alarm_sha256] = env.alert.alarm
        if start_ms <= env.alert.bar_close < end_ms:
            live_by_sha.setdefault(env.alert.alarm_sha256, []).append(env)
    # Las que vigilaba en el tramo: con avisos en él, con el cursor desde `start`, las de
    # `active` (aunque su cursor se atascara antes) y, sin `active`, las que empezó antes de `end`.
    watched = set(live_by_sha) | {sha for sha, c in cursors.items() if c >= start_ms}
    if active is not None:
        watched |= active
    else:
        watched |= {sha for sha, w in since.items() if w[0].first < end_ms}
    index = config_index(configs)
    pairs: dict[tuple[str, str], list[AlarmSpec]] = {}
    for sha in sorted(watched):
        name = names.get(sha)
        if sha not in cursors or sha not in since:
            why = "the state copy has no cursor or since/ for it"
            done.alarms.append(AlarmParity(sha, name, not_compared=why))
            continue
        spec = find_spec(index, sha, name)
        if spec is None:
            done.alarms.append(AlarmParity(sha, name, not_compared=not_found(configs, sha, name)))
            continue
        pairs.setdefault((spec.instrument, spec.bar), []).append(spec)
    live_ids: dict[tuple[str, int], set[str]] = {}
    for env in box.alerts:
        live_ids.setdefault((env.alert.alarm_sha256, env.alert.bar_close), set()).add(env.alert.id)
    for (instrument, bar), specs in pairs.items():
        interval = INTERVALS[bar]
        step = live.step_ms(interval)
        first = start_ms - max(s.lead for s in specs) * step
        seen = read_seen(layout.seen(state) / instrument / bar, interval, first, end_ms)
        done.warnings += [f"skipped {line}" for line in seen.skipped]
        if not seen.changes or min(seen.changes) > first:
            from_ = f"only from {utc(min(seen.changes))}" if seen.changes else "nothing"
            done.warnings.append(
                f"seen/ has {from_} for {instrument} {bar}, and the range needs bars from "
                f"{utc(first)}: a bar the live saw corrected there cannot be told"
            )
        done.versions.append(Versions(instrument, bar, len(seen.changes), seen.changed()))
        candles = catalog_candles(catalog, specs[0], first, end_ms)
        done.coverage.append(coverage(instrument, bar, candles, start_ms, end_ms, step))
        if not any(start_ms <= close < end_ms for close in candles):
            # Sin velas no hay con qué comparar: "0 diferencias" sería un aprobado vacío.
            why = f"the catalog has no {instrument} {bar} bar in the range"
            done.alarms += [AlarmParity(s.alarm_sha256, s.name, not_compared=why) for s in specs]
            continue
        ev = Evidence(
            step=step,
            engine=done.engine_sha256,
            engines=engines,
            catalog=candles,
            seen=seen,
            gaps=[g for g in box.gaps if (g.instrument, g.bar) == (instrument, bar)],
            cursors=cursors,
            since=since,
            active=active,
            live_ids=live_ids,
        )
        lab_alerts = replay.replay_catalog(specs, start, end, catalog).alerts
        for spec in specs:
            done.alarms.append(
                compare_alarm(
                    spec,
                    [a for a in lab_alerts if a.alarm_sha256 == spec.alarm_sha256],
                    live_by_sha.get(spec.alarm_sha256, []),
                    ev,
                )
            )
    if not done.compared():
        done.warnings.append(
            "nothing compared: no alarm with alerts in the range, a cursor from --start or in "
            "active, or none could be replayed"
        )
    done.alarms.sort(key=lambda a: (a.name or "", a.alarm_sha256))
    return done


def coverage(
    instrument: str, bar: str, candles: Mapping[int, Candle], start: int, end: int, step: int
) -> Coverage:
    """Cuenta las velas del catálogo con cierre en [start, end) frente a las que caben.

    Un hueco suelto en medio (del exchange o del grabador) se tolera: sale en la cuenta y, si
    toca un aviso, como `catalog_gap`. Que falte la cola es otra cosa: el catálogo aún no llega
    (la paridad de ayer antes de traer lo último del grabador), y lo de ahí no se comparó.
    """
    closes = range(-(-start // step) * step, end, step)
    have = sum(c in candles for c in closes)
    behind_from = None
    for close in reversed(closes):
        if close in candles:
            break
        behind_from = close
    return Coverage(instrument, bar, have, len(closes), behind_from)


def compare_alarm(
    spec: AlarmSpec, lab_alerts: Iterable[Alert], live_envs: Iterable[Envelope], ev: Evidence
) -> AlarmParity:
    """Compara por `id` los avisos de una alarma en el Lab y en el vivo; explica cada diferencia."""
    ours = {a.id: a for a in lab_alerts}
    theirs = {e.alert.id: e.alert for e in live_envs}
    out = AlarmParity(spec.alarm_sha256, spec.name, spec.instrument, spec.bar)
    out.equal = len(ours.keys() & theirs.keys())
    out.live_engines = sorted({a.engine_sha256 for a in theirs.values()})
    only = [("lab", ours[i]) for i in ours.keys() - theirs.keys()]
    only += [("live", theirs[i]) for i in theirs.keys() - ours.keys()]
    for side, alert in sorted(only, key=lambda x: (x[1].bar_close, x[1].rule, x[1].id, x[0])):
        cause, detail = classify(alert, side, spec, ev)
        out.differences.append(Difference(side, alert, cause, detail))
    return out


def not_found(configs: Path, sha: str, name: str | None) -> str:
    """Explica por qué no se encontró la config de una alarma, y qué hacer."""
    text = f"no config in {configs} has alarm_sha256 {sha[:8]}"
    if name is None:
        return text
    path = configs / f"{name}.toml"
    try:
        other = config.load(path).alarm_sha256
    except (ValueError, OSError):
        return f"{text} (and {path} does not load)"
    return (
        f"{text}; {path} has {other[:8]}: its params or its alarm code changed. Start after the "
        "change. If its params changed, pass --configs with the folder of a checkout from then; "
        "if its code changed, run parity from a checkout from then, with --catalog pointing to "
        "today's catalog"
    )


# --- La salida ------------------------------------------------------------------------------


def records(done: Parity) -> list[dict]:
    """Pasa el resultado a registros JSON, uno por línea, cada uno con `v` (`PARITY_V`).

    Cada registro lleva `type`: `warning` (lo que no se pudo leer o mirar bien), `versions` (por
    par, cuántas velas vio el vivo en más de una versión), `coverage` (por par, cuántas velas del
    tramo tiene el catálogo), `alarm` seguida de sus `difference`,
    `unreadable` y, al final, un solo `result`. Las horas, en ms UTC.
    """
    out: list[dict] = [{"type": "warning", "text": w} for w in done.warnings]
    out += [
        {
            "type": "versions",
            "instrument": v.instrument,
            "bar": v.bar,
            "bars": v.bars,
            "changed": v.changed,
        }  # fmt: skip
        for v in done.versions
    ]
    out += [
        {
            "type": "coverage",
            "instrument": c.instrument,
            "bar": c.bar,
            "have": c.have,
            "expected": c.expected,
            "behind_from": c.behind_from,
        }  # fmt: skip
        for c in done.coverage
    ]
    for a in done.alarms:
        causes = a.causes()
        out.append({
            "type": "alarm", "alarm": a.name, "alarm_sha256": a.alarm_sha256,
            "instrument": a.instrument, "bar": a.bar, "equal": a.equal,
            "lab_only": a.lab_only(), "live_only": a.live_only(),
            "causes": {c: causes[c] for c in CAUSES}, "live_engines": a.live_engines,
            "not_compared": a.not_compared,
        })  # fmt: skip
        out += [
            {
                "type": "difference",
                "alarm": a.name,
                "alarm_sha256": a.alarm_sha256,
                "side": d.side,
                "cause": d.cause,
                "id": d.alert.id,
                "rule": d.alert.rule,
                "bar_close": d.alert.bar_close,
                "detail": d.detail,
            }  # fmt: skip
            for d in a.differences
        ]
    out += [{"type": "unreadable", "path": p, "reason": r} for p, r in done.unreadable]
    totals = done.causes()
    out.append({
        "type": "result", "start": ms(done.start), "end": ms(done.end),
        "engine_sha256": done.engine_sha256, "compared": done.compared(),
        "equal": sum(a.equal for a in done.alarms), "causes": {c: totals[c] for c in CAUSES},
        "not_compared": done.not_compared(), "unreadable": len(done.unreadable),
        "catalog_behind": done.behind(), "ok": done.ok(),
    })  # fmt: skip
    return [{"v": PARITY_V, **r} for r in out]


def bar_when(ms: int) -> list[str]:
    """Escribe el cierre de una vela en Madrid y en UTC, con fecha: dos campos."""
    madrid = pd.Timestamp(ms, unit="ms", tz="UTC").tz_convert(lab.madrid())
    return [f"{madrid:%Y-%m-%d %H:%M} Madrid", utc(ms)]


def causes_text(causes: Mapping[str, int]) -> str:
    """Escribe las causas que aparecen: "1 corrected bar, 2 live down"."""
    return ", ".join(f"{causes[c]} {CAUSE_TEXT[c]}" for c in CAUSES if causes.get(c))


def text(done: Parity) -> list[str]:
    """Pasa el resultado a líneas para leer a ojo, en inglés como la interfaz.

    Una cabecera, por par cuántas velas vio el vivo en más de una versión y cuántas del tramo
    tiene el catálogo, una línea por alarma
    y, debajo, una por diferencia (separada por tabuladores: lado, causa, cierre en Madrid y en
    UTC, regla, id y detalle), lo ilegible y el resultado.
    """
    lines = [
        f"parity of bars closing from {lab.utc_text(ms(done.start))} to "
        f"{lab.utc_text(ms(done.end))} UTC, engine {done.engine_sha256[:8]}"
    ]
    lines += [
        f"{v.instrument} {v.bar}: the live saw {v.changed} of {lab.plural(v.bars, 'bar')} "
        "in more than one version"
        for v in done.versions
    ]
    for c in done.coverage:
        bars = lab.plural(c.expected, "bar")
        line = f"{c.instrument} {c.bar}: the catalog has {c.have} of {bars} in the range"
        if c.behind_from is not None:
            line += f"; it lacks the last ones, from {utc(c.behind_from)}: bring it up to date"
        lines.append(line)
    for a in done.alarms:
        who = f"{a.name or '?'} (alarm {a.alarm_sha256[:8]}"
        if a.not_compared is not None:
            lines.append(f"{who}): not compared: {a.not_compared}")
            continue
        why = causes_text(a.causes())
        line = (
            f"{who}, {a.instrument} {a.bar}): {a.equal} equal, {a.lab_only()} only in the Lab, "
            f"{a.live_only()} only live{f' ({why})' if why else ''}"
        )
        if other := [e[:8] for e in a.live_engines if e != done.engine_sha256]:
            line += f"; live engine {', '.join(other)} is not this one"
        lines.append(line)
        lines += [
            "\t".join(
                [
                    f"  {SIDE_TEXT[d.side]}",
                    CAUSE_TEXT[d.cause],
                    *bar_when(d.alert.bar_close),
                    d.alert.rule,
                    d.alert.id,
                    d.detail,
                ]
            ).rstrip("\t")  # fmt: skip
            for d in a.differences
        ]
    lines += [f"unreadable {p}: {r}" for p, r in done.unreadable]
    totals = done.causes()
    count = sum(totals.values())
    problems = [f"{n} {CAUSE_TEXT[c]}" for c, n in done.failed().items()]
    problems += [
        f"{n} {what}"
        for n, what in [
            (done.not_compared(), "not compared"),
            (len(done.unreadable), "unreadable"),
            (done.behind(), "catalog behind"),
        ]
        if n
    ]
    if not done.compared():
        problems.append("nothing compared")
    verdict = f"FAIL: {', '.join(problems)}" if problems else "OK"
    detail = f" ({causes_text(totals)})" if count else ""
    lines.append(f"result: {lab.plural(count, 'difference')}{detail}: {verdict}")
    return lines
