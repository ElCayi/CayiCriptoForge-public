"""El vivo de las alarmas: un ciclo sobre las velas que dejó curl en `seen/`, y sale.

El servicio corre sin red (docs/alarmas.md, "En vivo"): otra unidad pide las velas a la API y
deja cada respuesta de `candleSnapshot` tal cual, comprimida, en
`<state>/seen/<instrumento>/<barra>/<AAAAMMDD>/<fin>.json.gz`. Cada ciclo lee lo que hay, repite
cada alarma desde su cursor con el `replay()` de siempre y deja un sobre por aviso en la
bandeja-carpeta `<state>/outbox/alarms/<id>.json`, que reparte otro proceso. Al acabar, apunta qué
velas pedir la próxima vez (`want/`).

Dónde está cada cosa en `<state>` lo dice `layout`; `link()` falla si el sobre ya está: así no se
repite un id.

Este módulo queda fuera de `config.ENGINE`, como `lab.py`: cómo se entrega un aviso no decide
dónde suena, y retocarlo no cambia el `engine_sha256`. Los avisos salen de `replay()`, así que
sus ids son los del Lab sobre las mismas velas.
"""

import fcntl
import hashlib
import importlib.metadata
import json
import os
import re
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

import pandas as pd
from nautilus_trader.model.currencies import BTC, USD
from nautilus_trader.model.data import Bar
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Price, Quantity

from cayiforge.alarms import config, lab, layout, replay
from cayiforge.alarms.alert import Alert
from cayiforge.alarms.config import AlarmSpec
from cayiforge.data import recorded
from cayiforge.data.bars import INTERVALS, Interval, candles_to_bars
from cayiforge.data.hyperliquid import clean_candles

SOURCE = layout.SOURCE
ENVELOPE_V = 1
FRESH_MS = 5 * 60_000  # un aviso suena solo si se detecta en los 5 min tras el cierre de su vela
# …pero uno urgente suena con hasta 6 h de retraso. El repartidor
# (server/cayi-notify/src/notifier.rs) tiene la misma constante; un test comprueba que es igual.
URGENT_MAX_DELAY = 6 * 3_600_000  # ms
OVERLAP_BARS = 60  # las velas de más que pide cada ciclo, por si la API corrige una cerrada
API_ROWS = recorded.API_ROWS  # las velas que da una respuesta, la abierta incluida
# Lo más atrás que mira un ciclo: lo que da la API y una segunda petición tras una caída larga.
# Lo que quede antes, si el vivo estuvo parado o fallando más tiempo, sale en un "missed".
MAX_LOOKBACK_BARS = 2 * API_ROWS
# Un ciclo está ciego si la última vela cerrada de un par tiene más de estos pasos de edad.
STALE_STEPS = 2
BLIND_EXIT = 3  # el código de salida de un ciclo ciego: ni 0 (bien) ni 1 (no arrancó)
DAY_MS = 86_400_000
KEEP_DAYS = 90  # lo de más de 90 días se poda de `seen/` y de `outbox/alarms/`
TMP_KEEP_MS = DAY_MS  # un temporal de más de un día es de un ciclo que murió
FILE_MODE = 0o640  # el repartidor, otro usuario del mismo grupo, lee los sobres
OUTBOX_MODE = 0o750  # y lista la bandeja: sin la `x` del grupo no vería ningún sobre
MAX_TEXT = 4096  # lo que cabe en un mensaje de Telegram
SEEN_NAME = re.compile(r"\d{8}T\d{6}Z\.json\.gz")
SEEN_DAY = re.compile(r"\d{8}")
SHA256 = re.compile(r"[0-9a-f]{64}")
MANIFEST_LINE = re.compile(r"(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)==(?P<version>\S+)")
# La precisión de precio y tamaño de cada instrumento que puede vigilar el vivo, la del catálogo
# (un test la compara): con otra, las velas no serían las del Lab. Solo Hyperliquid: el vivo no
# pide nada a Binance.
PRECISIONS = {"BTC-USD-PERP.HYPERLIQUID": (1, 5)}
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@dataclass(frozen=True)
class LiveAlarm:
    """Una alarma activa en vivo: su config y si suena una sola vez (`once`, Once-1)."""

    spec: AlarmSpec
    once: bool = False


class Response(NamedTuple):
    """Una respuesta guardada en `seen/`: su `fin` (ms) y sus velas cerradas, o por qué no vale.

    Una vela está cerrada si la misma respuesta trae otra posterior: la última de cada respuesta
    no cuenta, sin mirar ningún reloj. `end` es None si el nombre no da una hora posible.
    """

    path: Path
    end: int | None
    closed: list[dict]
    problem: str | None = None


class Seen(NamedTuple):
    """Las velas cerradas de un par leídas de `seen/`: por apertura en ms, la versión que manda.

    `last_close` es el cierre (ms) de la última; None si no hay ninguna. `skipped` explica los
    archivos que no se pudieron usar; `newest_used` y `newest_skipped` son el `fin` (ms) del más
    nuevo que sí y del más nuevo que no.
    """

    candles: dict[int, dict]
    last_close: int | None
    skipped: list[str]
    newest_used: int | None = None
    newest_skipped: int | None = None


@dataclass
class Cycle:
    """Lo que hizo un ciclo: los avisos de cada clase, los sobres nuevos y lo que falló.

    `blind` dice por qué el ciclo no vio lo que debía (un par sin velas recientes, sin ningún
    archivo nuevo que valga, o que falló); con algo ahí, la orden sale con `BLIND_EXIT`.
    `pairs` lleva, por par, la última vela evaluada y su edad.
    """

    sounding: int = 0  # los que suenan por sí solos (`sounds`)
    recovered: int = 0
    muted_once: int = 0
    missed_bars: int = 0
    written: int = 0  # sobres nuevos en la bandeja (los ya presentes no cuentan)
    skipped: list[str] = field(default_factory=list)
    blind: list[str] = field(default_factory=list)
    pairs: list[str] = field(default_factory=list)

    def text(self) -> str:
        """Lo resume en una línea en inglés para el journal."""
        pairs = f"; {'; '.join(self.pairs)}" if self.pairs else ""
        return (
            f"{lab.plural(self.sounding, 'sounding alert')}, {self.recovered} recovered, "
            f"{self.muted_once} muted by once, {lab.plural(self.missed_bars, 'missed bar')}, "
            f"{lab.plural(self.written, 'new envelope')}{pairs}"
        )


@dataclass
class Plan:
    """Lo que un ciclo escribe al final, tras los sobres: los cursores y el motor que evaluó."""

    cursors: dict[Path, int] = field(default_factory=dict)
    first_evaluated: int | None = None  # el cierre (ms) de la vela más vieja evaluada


# --- Arranque -------------------------------------------------------------------------------


def refuse_credentials(environ: Mapping[str, str] | None = None) -> None:
    """Se niega a seguir si hay una clave a mano o cualquier credencial de systemd.

    `replay.refuse_keys` y, además, `$CREDENTIALS_DIRECTORY` con algo dentro, aunque el Lab
    llegara a admitir alguna: el token de Telegram es del repartidor, no de este proceso.

    :raises RuntimeError: si encuentra algo.
    """
    env = os.environ if environ is None else environ
    replay.refuse_keys(env)
    credentials = env.get("CREDENTIALS_DIRECTORY")
    if credentials and Path(credentials).exists() and any(Path(credentials).iterdir()):
        raise RuntimeError(
            "refusing to run the live alarms with systemd credentials ($CREDENTIALS_DIRECTORY "
            "is not empty): the Telegram token belongs to the dispatcher"
        )


def normalized(name: str) -> str:
    """Normaliza el nombre de una distribución como PyPI: minúsculas y `-_.` seguidos a `-`."""
    return re.sub(r"[-_.]+", "-", name).lower()


def check_manifest(path: Path) -> None:
    """Comprueba que lo instalado es exactamente el manifiesto `path`: ni más ni menos.

    Una línea `nombre==versión` por distribución (las de `uv.lock` y `cayiforge`, que deja el
    despliegue, sin `pip`); se ignoran las vacías y las que empiezan por `#`. Compara con
    `importlib.metadata`: cada una tiene que estar con esa versión, y no puede haber instalada
    ninguna que no nombre.

    :raises RuntimeError: si una línea no tiene esa forma, o algo falta, sobra o tiene otra
        versión: dice qué.
    """
    wanted: dict[str, tuple[str, str]] = {}
    for number, line in enumerate(path.read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = MANIFEST_LINE.fullmatch(line)
        if match is None:
            raise RuntimeError(f"{path}:{number}: not a 'name==version' line: {line[:80]!r}")
        wanted[normalized(match["name"])] = (match["name"], match["version"])
    installed: dict[str, set[str]] = {}
    for dist in importlib.metadata.distributions():
        installed.setdefault(normalized(dist.name), set()).add(dist.version)
    wrong = []
    for key, (name, version) in wanted.items():
        have = installed.get(key)
        if not have:
            wrong.append(f"{name} (not installed, the manifest says {version})")
        elif have != {version}:
            versions = ", ".join(sorted(have))
            wrong.append(f"{name} ({versions} installed, the manifest says {version})")
    if extra := sorted(set(installed) - set(wanted)):
        wrong.append(f"installed but not in the manifest: {', '.join(extra)}")
    if wrong:
        raise RuntimeError(
            f"refusing to run: the installed versions are not the manifest's: {', '.join(wrong)}"
        )


@contextmanager
def locked(state: Path, wait: bool = False) -> Iterator[None]:
    """Toma el candado del ciclo (`flock` sobre `layout.lock`); sin esperar, salvo con `wait`.

    Crea la carpeta del vivo si no está (en el servidor la crea install.sh: ahí la raíz es de root).

    :raises RuntimeError: si otro ciclo lo tiene y no se espera.
    """
    layout.live(state).mkdir(mode=OUTBOX_MODE, exist_ok=True)
    with open(layout.lock(state), "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"another live cycle holds {layout.lock(state)}") from exc
        yield


def load_live(path: Path) -> list[LiveAlarm]:
    """Lee `live.toml`: las alarmas activas, cada una con su config y su `once`.

        [[alarm]]
        config = "btc-46500.toml"   # relativa a la carpeta de live.toml
        once = false                # opcional (false): sonar una sola vez hasta reactivarla

    Nada de lo que entra en `alarm_sha256`: el id del Lab y el del vivo siguen iguales.

    :raises ValueError: si sobra o falta algo, una config no vale, dos alarmas comparten nombre o
        `alarm_sha256` (tendrían el mismo cursor y los mismos ids), o el instrumento no es uno
        que el vivo sepa leer (`PRECISIONS`).
    """
    with path.open("rb") as f:
        raw = tomllib.load(f)
    if extra := sorted(set(raw) - {"alarm"}):
        raise ValueError(f"{path}: unknown keys: {', '.join(extra)}")
    entries = raw.get("alarm", [])
    if not isinstance(entries, list):
        raise ValueError(f"{path}: alarm must be an array of tables ([[alarm]])")
    out = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError(f"{path}: each [[alarm]] is a table")
        if extra := sorted(set(entry) - {"config", "once"}):
            raise ValueError(f"{path}: unknown alarm keys: {', '.join(extra)}")
        where, once = entry.get("config"), entry.get("once", False)
        if not isinstance(where, str) or not where:
            raise ValueError(f"{path}: each [[alarm]] needs config = <path of its TOML>")
        if not isinstance(once, bool):
            raise ValueError(f"{path}: once must be true or false, got {once!r}")
        spec = config.load(path.parent / where)
        if spec.instrument not in PRECISIONS:
            raise ValueError(
                f"{spec.name}: the live alarms only read {', '.join(PRECISIONS)}, "
                f"not {spec.instrument}"
            )
        out.append(LiveAlarm(spec, once))
    for what in ("name", "alarm_sha256"):
        seen = [getattr(a.spec, what) for a in out]
        if len(set(seen)) != len(seen):
            raise ValueError(f"{path}: two alarms with the same {what}")
    return out


# --- Las velas que vio el vivo --------------------------------------------------------------


def step_ms(interval: Interval) -> int:
    """Devuelve la duración de `interval` en ms: el paso entre dos velas."""
    return int(interval.delta / pd.Timedelta("1ms"))


def seen_folder(state: Path, spec: AlarmSpec) -> Path:
    """Devuelve dónde deja curl las respuestas del par de `spec`, en una carpeta por día."""
    return layout.seen(state) / spec.instrument / spec.bar


def day_name(ms: int) -> str:
    """Devuelve la carpeta de día (UTC, `AAAAMMDD`) de una hora en ms."""
    return f"{pd.Timestamp(ms, unit='ms', tz='UTC'):%Y%m%d}"


def seen_end(path: Path) -> int:
    """Devuelve el `fin` (ms) de una respuesta de `seen/`, sacado de su nombre.

    :raises ValueError: si el nombre no da una hora posible (`20261340T250000Z`), o la
        respuesta no está en la carpeta de su día.
    """
    try:
        end = int(recorded.end_time(path.name).timestamp() * 1000)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{path.name} is not a possible time") from exc
    if day_name(end) != path.parent.name:
        raise ValueError(f"{path.name} is not in the folder of its day")
    return end


def check_seen_file(path: Path, interval: Interval, end: int) -> list[dict]:
    """Lee una respuesta guardada en `seen/` y la comprueba como el PC lo grabado en el servidor.

    Antes de descomprimirla mira su tamaño, el mismo tope que `recorded`. Devuelve sus velas,
    la última (quizá abierta) incluida.

    :raises recorded.Suspicious: si es demasiado grande o no pasa `recorded.check_file`.
    :raises OSError: si no se puede leer.
    """
    if path.stat().st_size > recorded.MAX_FILE_BYTES:
        raise recorded.Suspicious(f"{path.name}: larger than {recorded.MAX_FILE_BYTES} bytes")
    return recorded.check_file(
        path.read_bytes(), path.name, interval, pd.Timestamp(end, unit="ms", tz="UTC")
    )


def responses(
    folder: Path,
    interval: Interval,
    newest_first: bool = True,
    ends: tuple[int, int] | None = None,
    now_ms: int | None = None,
) -> Iterator[Response]:
    """Recorre las respuestas de `folder` por su `fin`, día a día, y las comprueba.

    Solo lista los días que recorre: quien deja de pedir, deja de listar. Con `ends`, solo las de
    `fin` en ese rango (ms, ambos incluidos). Con `now_ms`, una de `fin` posterior no vale: un
    `fin` en el futuro no adelanta nada. Las que no valen salen con su `problem`.
    """
    days = sorted(p for p in folder.glob("*") if SEEN_DAY.fullmatch(p.name) and p.is_dir())
    if ends is not None:
        days = [d for d in days if day_name(ends[0]) <= d.name <= day_name(ends[1])]
    for day in reversed(days) if newest_first else days:
        names = sorted((p.name for p in day.glob("*.json.gz") if SEEN_NAME.fullmatch(p.name)),
                       reverse=newest_first)  # fmt: skip
        for name in names:
            path = day / name
            try:
                end = seen_end(path)
            except ValueError as exc:
                yield Response(path, None, [], str(exc))
                continue
            if ends is not None and not ends[0] <= end <= ends[1]:
                continue
            if now_ms is not None and end > now_ms:
                now = pd.Timestamp(now_ms, unit="ms", tz="UTC")
                yield Response(path, end, [], f"ends after now ({now:%Y-%m-%d %H:%M:%S} UTC)")
                continue
            try:
                rows = check_seen_file(path, interval, end)
            except (recorded.Suspicious, OSError) as exc:
                yield Response(path, end, [], str(exc))
                continue
            yield Response(path, end, rows[:-1])


def read_seen(folder: Path, interval: Interval, now_ms: int, oldest: Callable[[int], int]) -> Seen:
    """Junta las velas cerradas de las respuestas guardadas en `folder`, de la más nueva atrás.

    Cada archivo pasa `check_seen_file` (lo mismo que exige el PC a lo que graba el servidor);
    uno que no la pasa, con un nombre imposible o con un `fin` en el futuro, se salta y se dice.
    De cada uno solo cuentan las velas con otra detrás (`Response`). Si una vela sale en
    varios, manda el de `fin` más reciente: Hyperliquid corrige velas recién cerradas. Deja de
    leer cuando un archivo ya llega a `oldest(last_close)`, la apertura más vieja que hace
    falta, o a `MAX_LOOKBACK_BARS` antes de la última vela.
    """
    step = step_ms(interval)
    candles: dict[int, dict] = {}
    skipped: list[str] = []
    newest_used: int | None = None
    newest_skipped: int | None = None
    stop_at: int | None = None  # la apertura a la que basta llegar; la fija el primer archivo útil
    for response in responses(folder, interval, now_ms=now_ms):
        if response.problem is not None or not response.closed:
            why = response.problem or "no closed bar (one candle only)"
            skipped.append(f"{response.path}: {why}")
            if response.end is not None:
                newest_skipped = max(newest_skipped or response.end, response.end)
            continue
        end = response.end or 0  # con velas, siempre tiene `fin`
        newest_used = max(newest_used or end, end)
        for row in response.closed:
            candles.setdefault(row["t"], row)
        if stop_at is None:
            newest_close = max(candles) + step
            stop_at = max(oldest(newest_close), newest_close - MAX_LOOKBACK_BARS * step)
        if response.closed[0]["t"] <= stop_at:
            break
    last_close = max(candles) + step if candles else None
    return Seen(candles, last_close, skipped, newest_used, newest_skipped)


def instrument(instrument_id: str) -> CryptoPerpetual:
    """Crea el instrumento mínimo para fechar las velas: su id y sus precisiones (`PRECISIONS`)."""
    price_precision, size_precision = PRECISIONS[instrument_id]
    iid = InstrumentId.from_str(instrument_id)
    return CryptoPerpetual(
        instrument_id=iid,
        raw_symbol=iid.symbol,
        base_currency=BTC,
        quote_currency=USD,
        settlement_currency=USD,
        is_inverse=False,
        price_precision=price_precision,
        size_precision=size_precision,
        price_increment=Price(Decimal(1).scaleb(-price_precision), price_precision),
        size_increment=Quantity(Decimal(1).scaleb(-size_precision), size_precision),
        ts_event=0,
        ts_init=0,
    )


def to_bars(candles: Mapping[int, dict], instrument_id: str, interval: Interval) -> list[Bar]:
    """Pasa velas cerradas de la API (por apertura en ms) a barras fechadas al cierre."""
    if not candles:
        return []
    rows = [candles[t] for t in sorted(candles)]
    last_close = rows[-1]["t"] + step_ms(interval)
    frame = clean_candles(rows, interval, pd.Timestamp(last_close, unit="ms", tz="UTC"))
    return candles_to_bars(frame, instrument(instrument_id), interval)


# --- El estado ------------------------------------------------------------------------------


@contextmanager
def tmp_copy(state: Path, data: str, target: Path) -> Iterator[Path]:
    """Escribe `data` en un temporal de `layout.tmp`, con fsync, para llevarlo luego a `target`.

    Crea también la carpeta de `target`. El archivo queda en `FILE_MODE`, sin depender del
    umask. Un temporal con el mismo nombre es de un ciclo que murió con este pid (hay candado):
    se borra antes. Al salir, el temporal se borra si sigue ahí: pase lo que pase, no queda a
    medias en `tmp/`.
    """
    tmp_dir = layout.tmp(state)
    tmp_dir.mkdir(exist_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / f"{target.name}.{os.getpid()}.tmp"
    tmp.unlink(missing_ok=True)
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), FILE_MODE)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        yield tmp
    finally:
        tmp.unlink(missing_ok=True)


def write_new(state: Path, data: str, target: Path) -> bool:
    """Escribe `data` en `target` solo si no existe: en `tmp/`, con fsync y `os.link`.

    :returns: si lo escribió (False: ya estaba, y no se toca).
    """
    with tmp_copy(state, data, target) as tmp:
        try:
            os.link(tmp, target)  # falla si ya existe; un rename lo pisaría
        except FileExistsError:
            return False
    recorded.fsync_dir(target.parent)
    return True


def write_replace(state: Path, data: str, target: Path) -> None:
    """Sustituye `target` por `data` de forma atómica: en `tmp/`, con fsync y `os.replace`."""
    with tmp_copy(state, data, target) as tmp:
        os.replace(tmp, target)
    recorded.fsync_dir(target.parent)


def read_int(path: Path) -> int | None:
    """Lee el entero en texto de `path`; None si no existe.

    :raises ValueError: si existe y no es un entero no negativo.
    """
    try:
        text = path.read_text().strip()
    except FileNotFoundError:
        return None
    if not text.isascii() or not text.isdigit():
        raise ValueError(f"{path} is not a non-negative integer: {text[:40]!r}")
    return int(text)


def cursor_path(state: Path, spec: AlarmSpec) -> Path:
    """Devuelve el cursor de `spec`, por `alarm_sha256`: con otra config, empieza de nuevo."""
    return layout.cursor(state) / spec.alarm_sha256


def since_path(state: Path, spec: AlarmSpec) -> Path:
    """Devuelve dónde se apuntan los tramos en que el vivo vigiló la alarma `spec`."""
    return layout.since(state) / spec.alarm_sha256


class Watch(NamedTuple):
    """Un tramo vigilado de una alarma: el cierre (ms) de su primera vela y el de la última.

    `last` es None en el tramo en curso, y también si no se sabe dónde acabó (el ciclo murió antes
    de apuntar su cursor): entonces llega hasta el siguiente. Un `last` anterior a `first` es un
    tramo en que no llegó a evaluar ninguna vela.
    """

    first: int
    last: int | None


def read_since(path: Path) -> list[Watch]:
    """Lee los tramos de `since/<alarm_sha256>`, del más viejo al más nuevo; ninguno sin archivo.

    Una línea por suceso, y el archivo solo crece: `on <cierre>` cuando el vivo empieza a vigilar
    la alarma (su primera vela) y `off <cierre>` (la última que evaluó) antes del `on` de una
    vuelta. Una línea con solo el número es un `on`.

    :raises ValueError: si una línea no es así, un `off` no sigue a un `on` o un `on` no va
        después de todo lo anterior.
    """
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return []
    watches: list[Watch] = []
    previous = -1
    for line in lines:
        words = line.split()
        if len(words) == 1:
            words = ["on", *words]
        if len(words) != 2 or words[0] not in ("on", "off") or not words[1].isdigit():
            raise ValueError(f"{path} has a line that is not 'on|off <ms>': {line[:60]!r}")
        what, at = words[0], int(words[1])
        if what == "off" and (not watches or watches[-1].last is not None):
            raise ValueError(f"{path}: 'off' does not follow an 'on'")
        if what == "on":
            if at <= previous:
                raise ValueError(f"{path}: {line!r} goes back in time")
            watches.append(Watch(at, None))
        else:
            watches[-1] = Watch(watches[-1].first, at)
        previous = max(previous, at)
    return watches


def record_since(state: Path, spec: AlarmSpec, first: int) -> None:
    """Apunta en `since/` que el vivo vigila `spec` desde la vela que cierra en `first`.

    Si vuelve tras un tramo anterior, apunta antes dónde acabó aquel (`off`, su cursor). Un `on`
    repetido (un ciclo que murió antes de su cursor) no se duplica. Se reescribe de forma atómica:
    nunca queda una línea a medias.
    """
    path = since_path(state, spec)
    try:
        old = path.read_text()
    except FileNotFoundError:
        old = ""
    try:
        watches = read_since(path)
    except ValueError:  # se deja como está y se sigue apuntando: parity dirá que es ilegible
        watches = []
    if watches and watches[-1] == Watch(first, None):
        return
    lines = [] if old.endswith("\n") or not old else ["\n"]
    if watches and watches[-1].last is None:
        try:
            cursor = read_int(cursor_path(state, spec))
        except ValueError:
            cursor = None
        if cursor is not None and cursor < first:
            lines.append(f"off {cursor}\n")
    lines.append(f"on {first}\n")
    write_replace(state, old + "".join(lines), path)


def read_active(state: Path) -> set[str]:
    """Lee las alarmas (`alarm_sha256`) activas en el ciclo anterior; ninguna si no hay archivo.

    :raises ValueError: si una línea no es un sha256.
    """
    try:
        lines = layout.active(state).read_text().split()
    except FileNotFoundError:
        return set()
    if bad := [line for line in lines if not SHA256.fullmatch(line)]:
        raise ValueError(f"{layout.active(state)} has a line that is not a sha256: {bad[0][:70]!r}")
    return set(lines)


def read_engines(state: Path) -> dict[str, int]:
    """Lee `layout.engines`: por `engine_sha256`, el cierre (ms) de su primera vela evaluada.

    :raises ValueError: si alguno no es un entero.
    """
    out = {}
    for path in sorted(layout.engines(state).glob("*")):
        if SHA256.fullmatch(path.name) and (value := read_int(path)) is not None:
            out[path.name] = value
    return out


def record_engine(state: Path, first: int, engine: str) -> None:
    """Apunta que `engine` evaluó desde la vela que cierra en `first` (ms).

    Si el último motor apuntado (el de vela más nueva) no es este, el vivo acaba de cambiar de
    motor, o vuelve a uno anterior: se reescribe su comienzo. Si ya es este, solo se adelanta su
    comienzo si ahora evaluó una vela anterior (tras una caída, otro par).
    """
    engines = read_engines(state)
    newest = max(engines, key=lambda e: engines[e]) if engines else None
    if newest != engine or first < engines[engine]:
        write_replace(state, f"{first}\n", layout.engines(state) / engine)


def once_path(state: Path, spec: AlarmSpec) -> Path:
    """Devuelve la marca de "ya sonó" de una alarma `once`."""
    return layout.once(state) / spec.alarm_sha256


def once_since(state: Path, spec: AlarmSpec) -> int | None:
    """Devuelve el cierre (ms) del aviso que apagó la alarma `once`; None si está armada.

    La marca es `<bar_close> <id> <nombre>`.
    """
    try:
        text = once_path(state, spec).read_text().split()
    except FileNotFoundError:
        return None
    if not text or not text[0].isdigit():
        raise ValueError(f"{once_path(state, spec)} is not '<bar_close> <id> <name>'")
    return int(text[0])


def rearm(state: Path, spec: AlarmSpec) -> bool:
    """Reactiva una alarma `once`: borra su marca. Dice si había una.

    En el servidor, `scripts/deploy-alarms.sh rearm <nombre>` hace lo mismo sin Python: borra la
    marca que lleva ese nombre (en `layout.once`, con `<bar_close> <id> <nombre>`).
    """
    path = once_path(state, spec)
    existed = path.exists()
    path.unlink(missing_ok=True)
    return existed


def want_path(state: Path, spec: AlarmSpec) -> Path:
    """Devuelve dónde se dice a curl desde cuándo pedir las velas del par de `spec`."""
    return layout.want(state) / f"{spec.instrument}-{spec.bar}"


def api_floor(now_ms: int, step: int) -> int:
    """Devuelve la apertura más vieja que cabe en una respuesta pedida en `now_ms`."""
    return (now_ms // step - (API_ROWS - 1)) * step


def want_start(state: Path, alarms: Sequence[AlarmSpec], now_ms: int) -> int:
    """Calcula el `startTime` (ms) que pedir para el par: el cursor más viejo, con calentamiento.

    Por alarma, su cursor menos `lead` velas; de todas, el más viejo, menos `OVERLAP_BARS`. Nunca
    antes de lo que cabe en dos respuestas (`MAX_LOOKBACK_BARS`): si pide antes de la ventana de
    una, `fetch.sh` hace una segunda petición que acaba donde empieza la primera (tras una caída
    larga; la API guarda unos 228 min más en 1m, docs/datos.md). Sin ningún cursor, la ventana
    de una respuesta.
    """
    step = step_ms(INTERVALS[alarms[0].bar])
    starts = [
        cursor - spec.lead * step
        for spec in alarms
        if (cursor := read_int(cursor_path(state, spec))) is not None
    ]
    if not starts:
        return api_floor(now_ms, step)
    floor = api_floor(now_ms, step) - (MAX_LOOKBACK_BARS - API_ROWS) * step
    return max(min(starts) - OVERLAP_BARS * step, floor)


class Missed(NamedTuple):
    """Las velas que faltan tras un cursor: cuántas y cada hueco, (primer, último) cierre en ms."""

    missing: int
    holes: tuple[tuple[int, int], ...]

    @property
    def first(self) -> int:
        """El cierre (ms) de la primera vela que falta."""
        return self.holes[0][0]

    @property
    def last(self) -> int:
        """El cierre (ms) de la última vela que falta."""
        return self.holes[-1][1]


# --- Los textos -----------------------------------------------------------------------------


def number(x: float | None) -> str:
    """Escribe un precio con separador de miles y sin ceros de más: 46,500 o 46,512.5."""
    return "n/a" if x is None else f"{x:,.10g}"


def madrid(ms: int) -> datetime:
    """Pasa una hora en ms a la hora de Madrid."""
    return datetime.fromtimestamp(ms / 1000, lab.madrid())


def with_date(t: datetime) -> str:
    """Escribe una hora con su fecha, con los meses a mano (sin depender del locale)."""
    return f"{MONTHS[t.month - 1]} {t.day} {t:%H:%M}"


def when(ms: int, now_ms: int) -> str:
    """Escribe una hora en Madrid: `14:15` si es de hoy allí, `Dec 11 14:15` si no."""
    t = madrid(ms)
    return f"{t:%H:%M}" if t.date() == madrid(now_ms).date() else with_date(t)


def span(first: int, last: int, now_ms: int) -> str:
    """Escribe un tramo en Madrid: `14:11-14:20`; si cruza días, los dos con fecha."""
    a, b = madrid(first), madrid(last)
    if a.date() == b.date():
        return f"{when(first, now_ms)}-{b:%H:%M}"
    return f"{with_date(a)}-{with_date(b)}"


def when_pub(ms: int) -> str:
    """Escribe una hora para el correo: el día y la hora en Madrid, sin minutos (`Dec 18, 14h`)."""
    t = madrid(ms)
    return f"{MONTHS[t.month - 1]} {t.day}, {t:%H}h"


def spa_mail(first: int, last: int) -> str:
    """Escribe un tramo como `when_pub`: `Dec 18, 03h-08h`, o los dos con fecha si cruza días."""
    a, b = when_pub(first), when_pub(last)
    if a == b:
        return a
    same_day = madrid(first).date() == madrid(last).date()
    return f"{a}-{b.split(', ')[1]}" if same_day else f"{a}-{b}"


def rule_detail(alert: Alert) -> str:
    """Escribe el porqué de cada regla con sus `values`: el umbral y lo que lo cruzó."""
    v, rule = alert.values, alert.rule
    level = number(v.get("level"))
    if rule.startswith("touch_"):
        side = "high" if rule.endswith("_up") else "low"
        return f"{level} · {side} {number(v.get(side))}"
    if rule in ("close_up", "close_down", "close_above", "close_below"):
        return f"{level} · close {number(alert.close)}"
    if rule.startswith("failed_break_"):
        side = "high" if rule.endswith("_up") else "low"
        bars = int(v.get("bars") or 0)
        back = "same bar" if bars == 0 else f"back after {lab.plural(bars, 'bar')}"
        return f"{level} · {side} {number(v.get('extreme'))} · {back}"
    if rule in ("above_upper", "below_lower"):
        band = number(v.get("upper" if rule == "above_upper" else "lower"))
        pct_b = v.get("pct_b")
        pct = "n/a" if pct_b is None else f"{pct_b:.2f}"
        return f"{band} · close {number(alert.close)} · %B {pct}"
    return " · ".join(f"{k} {number(x)}" for k, x in v.items())  # una regla sin texto propio


def alert_line(alert: Alert, at: str) -> str:
    """Escribe la línea de un aviso con `at` como hora: la vela, la regla, su porqué y el id."""
    coin = alert.instrument.split("-")[0]
    return f"{coin} {alert.bar} {alert.rule} {rule_detail(alert)} · {at} · {alert.id[:8]}"


def alert_text(alert: Alert, now_ms: int) -> str:
    """Escribe el aviso en una línea, en inglés y con la hora de Madrid (Txt-1).

    `BTC 15m touch_up 46,500 · high 46,512 · 14:15 Madrid · a1b2c3d4`: la vela, la regla, su
    porqué (`rule_detail`), la hora de su cierre y el id corto al final.
    """
    return alert_line(alert, f"{when(alert.bar_close, now_ms)} Madrid")


def alert_text_pub(alert: Alert) -> str:
    """Escribe el aviso para el correo ("sin cifras", docs/live.md, Priv-1).

    `BTC 15m touch_up 46,500 · high 46,512 · Dec 18, 14h Madrid (15m bar) · a1b2c3d4`: los precios
    son del mercado, públicos; la hora, sin minutos y con la vela del marco. Una alarma no sabe
    nada de la cuenta; un productor que sí sepa pone aquí solo % y la entrada redondeada.
    """
    return alert_line(alert, f"{when_pub(alert.bar_close)} Madrid ({alert.bar} bar)")


def summary_text(texts: Sequence[str]) -> str:
    """Escribe el resumen de los recuperados: una cabecera y un aviso por línea, hasta `MAX_TEXT`.

    `texts` van de lo más reciente a lo más viejo (Resumen-1): lo que no cabe, lo más viejo, se
    cuenta al final (`… and 3 older`).
    """
    head = f"Recovered {lab.plural(len(texts), 'alert')} while down (no sound):"
    lines, size = [head], len(head)
    for k, text in enumerate(texts):
        after = len(texts) - k - 1  # los que quedarían detrás de este
        need = 1 + len(text) + (len(f"\n… and {after} older") if after else 0)
        if size + need > MAX_TEXT:  # siempre cabe la cola: se reservó en la vuelta anterior
            lines.append(f"… and {len(texts) - k} older")
            break
        lines.append(text)
        size += 1 + len(text)
    return "\n".join(lines)


def missed_line(gap: Missed, bar: str, at: str) -> str:
    """Escribe la línea de un hueco con `at` como tramo."""
    holes = f" in {len(gap.holes)} gaps" if len(gap.holes) > 1 else ""
    plural = "" if gap.missing == 1 else "s"
    return f"Missed {gap.missing:,} {bar} bar{plural}{holes}, {at} Madrid"


def missed_text(gap: Missed, bar: str, now_ms: int) -> str:
    """Escribe el hueco: `Missed 312 1m bars, 03:10-08:22 Madrid` (`in 2 gaps`, si son varios).

    Las horas son los cierres de la primera y la última vela que faltan.
    """
    return missed_line(gap, bar, span(gap.first, gap.last, now_ms))


def missed_text_pub(gap: Missed, bar: str) -> str:
    """Escribe el hueco para el correo: `Missed 312 1m bars, Dec 18, 03h-08h Madrid`."""
    return missed_line(gap, bar, spa_mail(gap.first, gap.last))


# --- Los sobres -----------------------------------------------------------------------------


def canonical(obj: object) -> str:
    """Escribe `obj` como JSON canónico, como los avisos: claves ordenadas, sin espacios ni NaN."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False,
                      ensure_ascii=False)  # fmt: skip


def envelope(
    id_: str,
    urgent: bool,
    text: str,
    data: dict,
    ts: int,
    group: str | None = None,
    text_pub: str | None = None,
) -> dict:
    """Construye el sobre del diseño del aviso (§4): `{v, id, source, urgent, text, data, ts}`.

    `text` va a Telegram. `text_pub` es lo único del sobre que va al correo
    (docs/live.md): ni importes de la cuenta, ni cantidades de BTC, ni la hora
    exacta; su primera línea hace de asunto. Sin él, el aviso no va al correo.

    `ts` es la hora del hecho en ms (el cierre de la vela de un aviso; la del ciclo, para un
    resumen o un hueco): de ella mide el repartidor si un urgente llega tarde. `group` (el
    `alarm_sha256` de un aviso) le dice qué urgentes son de lo mismo: de varios pendientes, solo
    suena el más reciente (Urg-2). Ninguno de los dos entra en los ids. El contrato entero, en
    server/cayi-notify/README.md, "El sobre".
    """
    env = {"v": ENVELOPE_V, "id": id_, "source": SOURCE, "urgent": urgent, "text": text,
           "data": data, "ts": ts}  # fmt: skip
    if group is not None:
        env["group"] = group
    if text_pub is not None:
        env["text_pub"] = text_pub
    return env


def short_id(*parts: object) -> str:
    """Calcula un id de 16 hex para un sobre que no es un aviso (resumen o hueco)."""
    key = "|".join(str(p) for p in (ENVELOPE_V, *parts))
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def envelope_path(state: Path, id_: str) -> Path:
    """Devuelve dónde está el sobre `id_` en la bandeja."""
    return layout.outbox(state) / f"{id_}.json"


def outbox_folder(state: Path) -> Path:
    """Devuelve `<state>/outbox/alarms/`, y la crea si no está.

    La crea (y `outbox/`) en `OUTBOX_MODE`, sea cual sea el umask. Una carpeta que ya existe no se
    toca: sus permisos son del despliegue.
    """
    folder = layout.outbox(state)
    for path in (folder.parent, folder):
        try:
            path.mkdir(mode=OUTBOX_MODE)
        except FileExistsError:
            continue
        os.chmod(path, OUTBOX_MODE)
    return folder


def post(state: Path, env: dict) -> bool:
    """Deja el sobre `env` en la bandeja; dice si es nuevo (un id ya presente no se toca)."""
    outbox_folder(state)
    return write_new(state, canonical(env) + "\n", envelope_path(state, env["id"]))


def delivered(state: Path, id_: str) -> bool:
    """Dice si el sobre `id_` ya está en la bandeja sin `muted`: el repartidor lo entrega solo.

    Uno que no se puede leer cuenta como no entregado: mejor repetirlo en un resumen que callarlo.
    """
    try:
        env = json.loads(envelope_path(state, id_).read_text())
    except (OSError, ValueError):
        return False
    data = env.get("data") if isinstance(env, dict) else None
    return isinstance(data, dict) and "muted" not in data


def missed(candles: Mapping[int, dict], since: int, last_close: int, step: int) -> Missed | None:
    """Cuenta las velas que faltan con cierre en (`since`, `last_close`]; None si no falta ninguna.

    Sin construir la lista de las esperadas: un cursor de hace un mes son 43 200 velas de 1m.
    """
    closes = sorted(t + step for t in candles if since < t + step <= last_close)
    expected = (last_close - since) // step
    if expected <= len(closes):
        return None
    holes: list[tuple[int, int]] = []
    previous = since
    for close in [*closes, last_close + step]:
        if close - previous > step:
            holes.append((previous + step, close - step))
        previous = close
    return Missed(expected - len(closes), tuple(holes))


def muted_by(state: Path, alarm: LiveAlarm, alert: Alert, on_time: bool) -> str | None:
    """Dice por qué no suena un aviso: `once` o `recovered`; None si suena.

    `once`: su alarma ya sonó con un aviso de una vela anterior. `recovered`: no le toca sonar
    (`on_time` falso): ni fresco, ni el urgente más reciente de su alarma que aún suena (`sounds`).
    """
    off = once_since(state, alarm.spec) if alarm.once else None
    if off is not None and alert.bar_close > off:
        return "once"
    return None if on_time else "recovered"


def alert_envelope(
    alarm: LiveAlarm, alert: Alert, fresh: bool, muted: str | None, now_ms: int
) -> dict:
    """Construye el sobre de un aviso: el aviso entero en `data`, con `kind`, `fresh` y `muted`.

    Es urgente solo si su config lo pide y el aviso suena.
    """
    data = {**alert.to_dict(), "kind": "alert", "fresh": fresh}
    if muted:
        data["muted"] = muted
    urgent = alarm.spec.urgent and muted is None
    text = alert_text(alert, now_ms)
    return envelope(alert.id, urgent, text, data, alert.bar_close, group=alert.alarm_sha256,
                    text_pub=alert_text_pub(alert))  # fmt: skip


def summary_envelope(recovered: Sequence[Alert], now_ms: int) -> dict:
    """Construye el sobre que resume los recuperados de un ciclo, de la vela más nueva atrás."""
    ordered = sorted(recovered, key=lambda a: (a.bar_close, a.id), reverse=True)
    ids = [a.id for a in ordered]
    data = {"kind": "summary", "fresh": False, "alerts": ids}
    text = summary_text([alert_text(a, now_ms) for a in ordered])
    text_pub = summary_text([alert_text_pub(a) for a in ordered])
    return envelope(short_id("summary", *ids), False, text, data, now_ms, text_pub=text_pub)


def missed_envelope(spec: AlarmSpec, alarms: Sequence[str], gap: Missed, now_ms: int) -> dict:
    """Construye el sobre de un hueco: a qué alarmas (`alarm_sha256`) afecta y cada hueco.

    Su id sale del par, de las alarmas y de los huecos.
    """
    holes = [list(h) for h in gap.holes]
    data = {"kind": "missed", "fresh": False, "instrument": spec.instrument, "bar": spec.bar,
            "alarms": sorted(alarms), "missing": gap.missing, "first": gap.first,
            "last": gap.last, "holes": holes}  # fmt: skip
    gap_id = short_id("missed", spec.instrument, spec.bar, *sorted(alarms), *gap.holes)
    text, text_pub = missed_text(gap, spec.bar, now_ms), missed_text_pub(gap, spec.bar)
    return envelope(gap_id, False, text, data, now_ms, text_pub=text_pub)


# --- El ciclo -------------------------------------------------------------------------------


def run(
    state: Path,
    live_toml: Path,
    manifest: Path | None = None,
    now: Callable[[], int] | None = None,
    environ: Mapping[str, str] | None = None,
) -> Cycle:
    """Hace un ciclo del vivo y sale: lee `seen/`, repite, deja los sobres, el cursor y `want/`.

    Antes, los candados: nada de claves ni credenciales (`refuse_credentials`), las versiones del
    manifiesto (`check_manifest`) y un solo ciclo a la vez (`locked`).

    :param now: el reloj, en ms UTC (los tests lo inyectan).
    :raises RuntimeError: si un candado lo impide.
    :raises ValueError: si `live.toml`, una config o `active` no valen.
    """
    refuse_credentials(environ)
    if manifest is not None:
        check_manifest(manifest)
    if not state.is_dir():
        raise ValueError(f"the state folder {state} does not exist")
    alarms = load_live(live_toml)
    clock = now or clock_ms
    with locked(state):
        return cycle(state, alarms, clock())


def clock_ms() -> int:
    """Devuelve la hora de ahora en ms UTC."""
    return int(pd.Timestamp.now(tz="UTC").timestamp() * 1000)


def cycle(state: Path, alarms: Sequence[LiveAlarm], now_ms: int) -> Cycle:
    """Repite cada par (instrumento, barra) desde los cursores y lo entrega (`run`, sin candados).

    Cada par va aparte: uno que falla (un cursor ilegible, un error al repetir) se apunta en
    `blind` y no para a los demás. El orden importa si el proceso muere: primero los sobres (y la
    marca de `once` tras el suyo, `since/`), luego el motor, los cursores, `active` y al final
    `want/`. Si muere antes del cursor, el ciclo siguiente repite lo mismo y `link()` deduplica
    por id.

    :raises ValueError: si `active` no vale.
    """
    done = Cycle()
    pairs: dict[tuple[str, str], list[LiveAlarm]] = {}
    for a in alarms:
        pairs.setdefault((a.spec.instrument, a.spec.bar), []).append(a)
    active_before = read_active(state)
    recovered: list[Alert] = []
    plan = Plan()
    for (instrument_id, bar), group in pairs.items():
        try:
            recovered += pair_cycle(state, group, now_ms, done, active_before, plan)
        except Exception as exc:  # un par que falla no deja ciegos a los demás
            done.blind.append(f"{instrument_id} {bar}: the cycle failed: {exc!r}")
    if recovered:
        done.written += post(state, summary_envelope(recovered, now_ms))
    if plan.first_evaluated is not None:
        record_engine(state, plan.first_evaluated, config.loaded_engine_sha256())
    for path, value in plan.cursors.items():
        write_replace(state, f"{value}\n", path)
    active = sorted(a.spec.alarm_sha256 for a in alarms)
    write_replace(state, "".join(f"{sha}\n" for sha in active), layout.active(state))
    wanted = set()
    for group in pairs.values():
        specs = [a.spec for a in group]
        path = want_path(state, specs[0])
        wanted.add(path.name)
        try:
            start = want_start(state, specs, now_ms)
        except ValueError:  # un cursor ilegible, ya en `blind`: que pida la ventana entera
            start = api_floor(now_ms, step_ms(INTERVALS[specs[0].bar]))
        write_replace(state, f"{start}\n", path)
    for path in layout.want(state).glob("*"):  # los de pares que ya no se vigilan
        if path.name not in wanted and path.is_file():
            path.unlink()
    return done


def pair_cycle(
    state: Path,
    group: Sequence[LiveAlarm],
    now_ms: int,
    done: Cycle,
    active_before: set[str],
    plan: Plan,
) -> list[Alert]:
    """Repite las alarmas de un par, deja sus sobres y apunta en `plan` dónde quedan.

    Una alarma sin cursor, o que no estaba activa en el ciclo anterior (nueva, con la config
    cambiada o que vuelve a `live.toml`), empieza en la última vela cerrada: la evalúa solo si
    aún es fresca, no repasa la historia y apunta en `since/` desde cuándo vigila. Para cada una
    que sigue, las velas que faltan entre su cursor y la última dan un sobre `missed`.

    :returns: los avisos recuperados (no frescos y no entregados antes), para el resumen.
    """
    first = group[0].spec
    interval = INTERVALS[first.bar]
    step = step_ms(interval)
    saved = {
        a.spec.alarm_sha256: read_int(cursor_path(state, a.spec))
        if a.spec.alarm_sha256 in active_before
        else None
        for a in group
    }

    def start(a: LiveAlarm, last_close: int) -> int:
        """El cursor de `a` para este ciclo: el guardado o, sin él, el de su primera vela."""
        cursor = saved[a.spec.alarm_sha256]
        if cursor is not None:
            return cursor
        return last_close - step if is_fresh(last_close, now_ms) else last_close

    def oldest(last_close: int) -> int:
        """La apertura más vieja que necesita alguna alarma del par, con su calentamiento."""
        return min(start(a, last_close) - a.spec.lead * step for a in group)

    seen = read_seen(seen_folder(state, first), interval, now_ms, oldest)
    done.skipped += seen.skipped
    last_close = seen.last_close
    pair = f"{first.instrument} {first.bar}"
    if blind := blindness(seen, [c for c in saved.values() if c is not None], now_ms, step):
        done.blind.append(f"{pair}: {blind}")
    if last_close is None:
        done.pairs.append(f"{pair} no bar")
        return []
    age = (now_ms - last_close) // 1000
    done.pairs.append(f"{pair} last bar {lab.utc_text(last_close)} UTC, {age} s ago")
    starts = {a.spec.alarm_sha256: start(a, last_close) for a in group}
    holes: dict[Missed, list[str]] = {}
    for sha, cursor in saved.items():
        if cursor is not None and cursor < last_close:
            if gap := missed(seen.candles, cursor, last_close, step):
                holes.setdefault(gap, []).append(sha)
    for gap, shas in holes.items():
        done.missed_bars += gap.missing
        done.written += post(state, missed_envelope(first, shas, gap, now_ms))
    todo = [a for a in group if starts[a.spec.alarm_sha256] < last_close]
    bars = to_bars(seen.candles, first.instrument, interval) if todo else []
    alerts = replay.replay([a.spec for a in todo], bars) if todo else []
    by_sha = {a.spec.alarm_sha256: a for a in group}
    window = [a for a in alerts if starts[a.alarm_sha256] < a.bar_close <= last_close]
    # Urg-2: de cada alarma, de lo que aún suena, solo el más reciente; lo fresco, siempre.
    latest: dict[str, tuple[int, str]] = {}
    for a in window:
        if sounds(by_sha[a.alarm_sha256].spec.urgent, a.bar_close, now_ms):
            latest[a.alarm_sha256] = max(latest.get(a.alarm_sha256, (-1, "")), (a.bar_close, a.id))
    recovered = []
    for alert in window:
        alarm = by_sha[alert.alarm_sha256]
        fresh = is_fresh(alert.bar_close, now_ms)
        on_time = fresh or latest.get(alert.alarm_sha256) == (alert.bar_close, alert.id)
        alert = alert.replace(detected_at=now_ms)
        muted = muted_by(state, alarm, alert, on_time)
        new = post(state, alert_envelope(alarm, alert, fresh, muted, now_ms))
        done.written += new
        # Ya en la bandeja sin `muted`: sonó en un ciclo que murió antes del cursor.
        if muted is None or (not new and delivered(state, alert.id)):
            done.sounding += muted is None
            if alarm.once:  # tras dejar el sobre: si muere entre medias, se repite sin perderlo
                marker = f"{alert.bar_close} {alert.id} {alarm.spec.name}\n"
                write_new(state, marker, once_path(state, alarm.spec))
        elif muted == "recovered":
            recovered.append(alert)
            done.recovered += 1
        else:
            done.muted_once += 1
    for a in group:
        sha = a.spec.alarm_sha256
        if saved[sha] is None:  # nueva o que vuelve: desde aquí vigila
            record_since(state, a.spec, starts[sha] + step)
        if saved[sha] is None or starts[sha] < last_close:
            plan.cursors[cursor_path(state, a.spec)] = last_close
    if todo:
        evaluated = min(starts[a.spec.alarm_sha256] for a in todo) + step
        plan.first_evaluated = min(plan.first_evaluated or evaluated, evaluated)
    return recovered


def is_fresh(bar_close: int, now_ms: int) -> bool:
    """Dice si un aviso de la vela que cierra en `bar_close` es fresco: de los últimos `FRESH_MS`.

    Sea o no la última vela cerrada: un ciclo perdido por la red sigue sonando en el siguiente.
    Una vela que cierra después de `now_ms` no es fresca (ni debería estar).
    """
    return 0 <= now_ms - bar_close <= FRESH_MS


def sounds(urgent: bool, bar_close: int, now_ms: int) -> bool:
    """Dice si un aviso detectado en `now_ms` aún puede sonar por sí solo, sin ir al resumen.

    Uno que no es urgente, solo si es fresco. Uno urgente, con hasta `URGENT_MAX_DELAY` de retraso
    desde el cierre de su vela (Urg-1): lo detecte tarde el vivo o lo recupere tras una caída. De
    los que no son frescos, suena solo el más reciente de su alarma (Urg-2, en `pair_cycle`).
    """
    if urgent:
        return 0 <= now_ms - bar_close <= URGENT_MAX_DELAY
    return is_fresh(bar_close, now_ms)


def blindness(seen: Seen, cursors: Sequence[int], now_ms: int, step: int) -> str | None:
    """Dice por qué el vivo no ve un par, o None si lo ve.

    Ciego si no hay ninguna vela cerrada, si la última tiene más de `STALE_STEPS` pasos, o si
    todos los archivos nuevos (con `fin` tras la vela siguiente al cursor más nuevo) se saltaron.
    """
    if seen.last_close is None:
        return "no closed bar in seen/"
    if now_ms - seen.last_close > STALE_STEPS * step:
        return f"the last closed bar is {(now_ms - seen.last_close) // 1000} s old"
    # Un archivo es nuevo si llegó después de la vela siguiente al cursor: el que trajo el
    # cursor tiene un `fin` unos segundos tras su cierre.
    after = max(cursors) + step if cursors else -1
    if (
        seen.newest_skipped is not None
        and seen.newest_skipped > after
        and (seen.newest_used is None or seen.newest_used <= after)
    ):
        return "every new file in seen/ was skipped"
    return None


# --- La poda --------------------------------------------------------------------------------


def prune(state: Path, now_ms: int, days: int = KEEP_DAYS, seen: bool = True) -> int:
    """Borra lo de más de `days` días de `seen/` (por su `fin`) y de `outbox/alarms/` (por mtime).

    Borra también los temporales de `tmp/` de más de un día, de ciclos que murieron, y las
    carpetas de día que quedan vacías. Un nombre que no da una hora posible se deja. Cada uno poda
    lo suyo: nunca toca la bandeja de otro productor ni `state/`, el estado del repartidor (que
    borra él las marcas de un sobre que ya no está). Tampoco cursores, `since/`, `engines/`,
    marcas de `once` ni `want/`. Con `seen=False` no toca `seen/`: en el servidor es de otro
    usuario, el que pide las velas, y lo poda él (server/cayi-alarms/fetch.sh).

    :returns: cuántos archivos borró.
    """
    limit = now_ms - days * DAY_MS
    gone = 0
    for day in layout.seen(state).glob("*/*/*") if seen else ():
        if not (SEEN_DAY.fullmatch(day.name) and day.is_dir()):
            continue
        for path in day.glob("*.json.gz"):
            try:
                old = SEEN_NAME.fullmatch(path.name) is not None and seen_end(path) < limit
            except ValueError:
                continue
            if old:
                path.unlink()
                gone += 1
        if not any(day.iterdir()):
            day.rmdir()
    old = [
        (layout.outbox(state).glob("*"), limit),
        (layout.tmp(state).glob("*"), now_ms - TMP_KEEP_MS),
    ]
    for paths, before in old:
        for path in paths:
            if path.is_file() and path.stat().st_mtime * 1000 < before:
                path.unlink()
                gone += 1
    return gone


def run_prune(state: Path, now: Callable[[], int] | None = None, seen: bool = True) -> int:
    """Poda la carpeta de estado (`prune`), esperando a que acabe el ciclo que esté en marcha.

    :raises ValueError: si la carpeta no existe.
    """
    if not state.is_dir():
        raise ValueError(f"the state folder {state} does not exist")
    with locked(state, wait=True):
        return prune(state, (now or clock_ms)(), seen=seen)
