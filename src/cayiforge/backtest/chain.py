"""Lee la cadena de la incubación sin cargar el simulador: lo que usa el panel para enseñarla.

    trials/incubation.jsonl    una línea por evento, encadenadas como el registro de pruebas:
                               `band_header`, `band`, `start`, `check`, `verdict`, `refusal`
                               y `retired`
    trials/.band/<id>.jsonl    el borrador de una banda a medias (band.py)
    trials/band-days/<id>.json el camino de cada día de cada ventana de una banda (§3), con su
                               sha256 en la línea de la banda (`days_sha256`)

Quien la escribe es `incubate` (con `band.append`); aquí solo se lee: sus nombres, su lectura con
el cotejo de `prev`, si sale de cada foto del registro (`not_grown`), lo apuntado de una congelada
(`of`), cómo va su banda (`band_state`) y el aviso de datos viejos (`stale`). La historia de
intentos de una prueba, en attempts.py, que se apoya en este. Y el camino diario de una banda,
cotejado con su línea (`band_days`).

Puro a propósito (Inc-10): no importa `trials`, `timestamp`, `band`, `incubate`, `verdict` ni el
runner, que cargan Nautilus; un test lo comprueba en un proceso limpio. La página de Incubación
del panel lo lee en cada GET. Por eso repite, tal cual, lo poco que necesita de `trials` (git sin
lo heredado, las fotos, la lectura de una cadena y cuatro constantes): un test compara cada copia
con su original, para que no se separen.

Fuera del hash del simulador (simulator.SIMULATOR): ningún backtest lo carga.
"""

import fcntl
import hashlib
import json
import os
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

LOG = "incubation.jsonl"  # en el directorio del registro (`trials.location`)
DRAFTS = ".band"  # los borradores, uno por congelada; con punto: la foto del registro no los lleva
BAND_DAYS = "band-days"  # el camino diario de cada banda, uno por congelada; la foto sí lo lleva
# Los eventos de la cadena. La cabecera de la banda, apuntada antes de calcularla (Inc-8), y la
# banda, de band.py; el arranque, cada mirada sin veredicto y el veredicto, de incubate.py.
HEADER, BAND, START, CHECK, VERDICT = "band_header", "band", "start", "check", "verdict"
INCUBATION = (START, CHECK, VERDICT)  # los de `incubate`: lo que dice si una congelada arrancó
# Una negativa de `incubate`, apuntada (tanda A del punto 4, A2): `code`, `reason` y `waiting`.
# Solo informa: no es de `INCUBATION`, así que no cambia su forma (`misshapen`) ni cómo acabó.
REFUSAL = "refusal"
# Una congelada retirada a mano, para siempre: `reason`. La última
# línea de su congelada (`Recorded.misplaced`); después, `incubate` no escribe nada más de ella, y
# para Inc-10 cuenta como abandonada (attempts.py). No es de `INCUBATION`: cabe sin arrancar.
RETIRED = "retired"
# Los `code` de una negativa, estables (la página los lee), y si basta esperar (`waiting`): otra
# llamada más tarde, o el `--pull` de rutina, la arregla sin hacer nada más. La tabla, con cuándo
# sale cada uno, en docs/backtest.md ("La negativa, apuntada").
REFUSALS = {
    "nothing_recorded": True,
    "nothing_to_judge": True,
    "not_pulled": True,
    "catalog_busy": True,
    "catalog_unfinished": True,
    "github_unreachable": True,
    "not_pushed": False,
    "not_fetched": False,
    "github_changed": False,
    "registry_changed": False,
    "no_terminal": False,
    "frozen_checks": False,
    "frozen_changed": False,
    "unjudgeable": False,
    "attempts_changed": False,
    "verdict_invalid": False,
    "simulator_changed": False,
    "strategy_changed": False,
    "strategy_loaded": False,
    "band_late": False,
    "band_invalid": False,
    "band_failed": False,
    "start_invalid": False,
    "gaps_shrunk": False,
    "run_unprepared": False,
    "failed": False,
    "retired": False,
}
# Mejora Continua, run 37: la API de Hyperliquid solo da sus 5000 últimas velas de 1m (unos 3,5
# días); a los 2,5 sin `--pull`, se avisa con las horas que quedan.
STALE = pd.Timedelta(days=2.5)
API_MINUTES = 5000
# Copias de `trials` y de `timestamp` (ver el docstring del módulo; tests/test_chain.py las
# compara): el registro de pruebas, su carpeta en una foto, las fotos, las congeladas, un id de
# `trials.new_id`, un commit de git y las variables GIT_* que pasan.
REGISTRY = "trials.jsonl"
SNAPSHOT_DIR = "trials"
SNAPSHOTS = ("refs/heads/registro", "refs/remotes/origin/registro")
FROZEN = Path("configs") / "frozen"
ID = re.compile(r"[0-9]{8}-[0-9]{6}-[A-Za-z0-9._-]+")
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
GIT_CONFIG_FILES = ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM")


@dataclass
class Chain:
    """Los eventos de una cadena, en orden, lo que no cuadra en ella y el sha256 de cada línea."""

    events: list[dict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    hashes: list[str] = field(default_factory=list)  # el sha256 de cada línea, en orden

    @property
    def head(self) -> str | None:
        """El sha256 de la última línea: lo que la siguiente pondrá en `prev`."""
        return self.hashes[-1] if self.hashes else None


def read(root: Path, log: str = LOG) -> Chain:
    """Lee una cadena de `root` y comprueba sus hashes línea a línea, como `trials.read`.

    Sin problemas, cada línea es un evento: `events` y `hashes` van a la par.

    :param root: el directorio del registro.
    :param log: el archivo: la cadena de la incubación o el registro de pruebas (`REGISTRY`).
    """
    chain = Chain()
    path = root / log
    if not path.exists():
        return chain
    with open(path, "rb") as f:
        fcntl.flock(f, fcntl.LOCK_SH)  # una línea a medio escribir daría un falso "is not JSON"
        lines = f.read().splitlines()
    for n, raw in enumerate(lines, start=1):
        expected = chain.hashes[-1] if chain.hashes else None
        chain.hashes.append(hashlib.sha256(raw).hexdigest())
        try:
            event = json.loads(raw)
        except ValueError:  # también UnicodeDecodeError: bytes que no son texto
            chain.problems.append(f"line {n} is not JSON")
            continue
        if not isinstance(event, dict):  # JSON que no es un objeto
            chain.problems.append(f"line {n} is not an event")
            continue
        if event.get("prev") != expected:
            chain.problems.append(f"line {n} does not follow the previous one")
        chain.events.append(event)
    return chain


def own_env() -> dict[str, str]:
    """Devuelve el entorno con que se llama a git, como `trials.own_env`.

    El de quien lo lanza, sin GIT_* salvo GIT_CONFIG_FILES, sin los reemplazos de `git replace`,
    sin grafts y sin el commit-graph: el porqué de cada uno, en `trials.own_env`.
    """
    return {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("GIT_") or name in GIT_CONFIG_FILES
    } | {
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_GRAFT_FILE": os.devnull,
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "core.commitGraph",
        "GIT_CONFIG_VALUE_0": "false",
        "GIT_CONFIG_KEY_1": "advice.graftFileDeprecated",
        "GIT_CONFIG_VALUE_1": "false",
    }


def own_git(repo: Path, *args: str) -> str:
    """Ejecuta git en `repo` sin las variables GIT_* heredadas, como `trials.own_git`: su salida.

    :raises OSError: si no se puede lanzar git.
    :raises subprocess.CalledProcessError: si git falla.
    """
    run = subprocess.run(
        ["git", *args], cwd=repo, env=own_env(), capture_output=True, text=True, check=True
    )
    return run.stdout.strip()


def git_bytes(repo: Path, *args: str) -> bytes | None:
    """Ejecuta git en `repo`, como `trials.git_bytes`: su salida tal cual, o None si falla.

    También si no se puede lanzar (sin git, o `repo` no existe).
    """
    try:
        run = subprocess.run(["git", *args], cwd=repo, env=own_env(), capture_output=True)
    except OSError:
        return None
    return run.stdout if run.returncode == 0 else None


def snapshots(repo: Path, remotes: Iterable[str] = ()) -> list[str]:
    """Lista las fotos del registro que tiene el git de `repo`, como `trials.snapshots`.

    La rama local y las de sus remotos, también las de los que no se llaman `origin`.

    :param remotes: los nombres de los remotos de `repo` (`git remote`).
    :raises OSError: si no se puede lanzar git.
    :raises subprocess.CalledProcessError: si git falla sin contestar.
    """
    named = {f"refs/remotes/{name}/registro" for name in remotes}
    patterns = sorted({SNAPSHOTS[0], "refs/remotes/*/registro", *named})
    return own_git(repo, "for-each-ref", "--format=%(refname)", *patterns).split()


def not_grown(root: Path, repo: Path) -> str | None:
    """Busca una foto local del registro de la que la cadena de `root` no sale solo añadiendo.

    Lo de `freeze.not_grown` con `trials.jsonl`, para `incubation.jsonl`: que empiece, byte a
    byte, por la de cada foto que la lleve (`snapshots`: la rama `registro` y las de los
    remotos). Recortada o restaurada de una copia vieja, le faltan una banda, un `start` o un
    veredicto que la foto sí tiene, y lo que se apuntara después (otra banda, otra semilla para
    las ventanas repetidas) sería elegir (revisor del 4b, m-3). Una foto sin la cadena, o con ella
    vacía, no ata nada. Lo pesimista: si git no dice qué fotos hay, o no las lee, tampoco pasa. La
    misma comparación hacen scripts/snapshot-registry.sh con la foto anterior y
    `timestamp.not_in_snapshot` con la de GitHub. La usan `incubate` (`Ours.read`), `band.append`
    en el registro común y `freeze`, al mirar los intentos anteriores de una prueba (Inc-10).

    :param root: el directorio del registro, con su `incubation.jsonl`.
    :param repo: el checkout en cuyo git están las fotos.
    :returns: el motivo para negarse, con qué hacer, o None si sale de todas.
    """
    log = root / LOG
    try:
        now = log.read_bytes()  # solo crece: leerla sin candado vale
    except FileNotFoundError:
        now = b""
    path = f"{SNAPSHOT_DIR}/{LOG}"
    try:
        found = snapshots(repo, own_git(repo, "remote").split())
    except (OSError, subprocess.CalledProcessError) as exc:
        return (
            f"git cannot say which snapshots of the registry there are in {repo} "
            f"({type(exc).__name__}: {exc}), so {log} cannot be checked against them. Fix git first"
        )
    for ref in found:
        listed = git_bytes(repo, "ls-tree", "--name-only", ref, "--", path)
        saved = git_bytes(repo, "cat-file", "blob", f"{ref}:{path}") if listed else b""
        if listed is None or saved is None:
            return f"git failed reading {path} in the snapshot {ref} of the registry: try again"
        if not now.startswith(saved):
            return (
                f"{log} does not start with its snapshot {ref}: it was truncated, edited or "
                "restored from an older copy, so a band, a start or a verdict may be missing. "
                f'Restore it whole (docs/backtest.md, "Restaurar desde la foto"): `git show '
                f"{ref}:{path}`, and after it the lines of this one that are not in it"
            )
    return None


def not_in_a_snapshot(root: Path, repo: Path, line_sha256: str) -> str | None:
    """Dice por qué ninguna foto local del registro lleva una línea de la cadena, si no la lleva.

    En su posición y con su sha256. Lo que una foto ya lleva no se puede quitar de la cadena sin
    que `not_grown` lo vea; lo que aún no lleva ninguna, sí. Por eso el veredicto `void` que abre
    un reintento tiene que estar ya en una (Inc-10).

    :param line_sha256: el de la línea, como lo calcula `read`.
    :returns: el motivo, con qué hacer, o None si alguna la lleva.
    """
    log = root / LOG
    try:
        ours = [hashlib.sha256(raw).hexdigest() for raw in log.read_bytes().splitlines()]
    except FileNotFoundError:
        ours = []
    if line_sha256 not in ours:
        return f"the line {line_sha256[:12]} is not in {log}"
    k = ours.index(line_sha256)
    path = f"{SNAPSHOT_DIR}/{LOG}"
    try:
        found = snapshots(repo, own_git(repo, "remote").split())
    except (OSError, subprocess.CalledProcessError) as exc:
        return (
            f"git cannot say which snapshots of the registry there are in {repo} "
            f"({type(exc).__name__}: {exc}). Fix git first"
        )
    for ref in found:
        saved = git_bytes(repo, "cat-file", "blob", f"{ref}:{path}") or b""
        theirs = saved.splitlines()[k : k + 1]
        if theirs and hashlib.sha256(theirs[0]).hexdigest() == line_sha256:
            return None
    return (
        f"line {k + 1} of {log} is in no snapshot of the registry yet: take a snapshot "
        "(scripts/snapshot-registry.sh)"
    )


@dataclass(frozen=True)
class Line:
    """Un evento de la cadena y el sha256 de su línea."""

    event: dict
    sha256: str


@dataclass(frozen=True)
class Recorded:
    """Lo apuntado de una congelada en la cadena, cada cosa en su orden."""

    headers: tuple[Line, ...]  # las cabeceras de su banda
    bands: tuple[Line, ...]  # sus bandas: una, si todo va bien
    incubation: tuple[Line, ...]  # lo de `incubate`: su `start`, sus `check` y su `verdict`
    refusals: tuple[Line, ...] = ()  # sus negativas apuntadas (`REFUSAL`), en orden
    lines: tuple[Line, ...] = ()  # todas sus líneas, de cualquier evento, en orden

    @property
    def kinds(self) -> list[str]:
        """Qué es cada evento de `incubation`, en orden."""
        return [line.event["event"] for line in self.incubation]

    @property
    def start(self) -> Line | None:
        """Su `start`, si arrancó (el primero, si hubiera más: `misshapen` lo dice)."""
        return next((line for line in self.incubation if line.event["event"] == START), None)

    @property
    def checks(self) -> tuple[Line, ...]:
        """Sus `check`, en orden."""
        return tuple(line for line in self.incubation if line.event["event"] == CHECK)

    @property
    def verdict(self) -> Line | None:
        """Su `verdict`, si lo tiene (el último, si hubiera más: `misshapen` lo dice)."""
        found = [line for line in self.incubation if line.event["event"] == VERDICT]
        return found[-1] if found else None

    @property
    def retired(self) -> Line | None:
        """Su `retired`, si la retiraron: con su `reason` y su `at` (el último, si hubiera más)."""
        found = [line for line in self.lines if line.event.get("event") == RETIRED]
        return found[-1] if found else None

    @property
    def misplaced(self) -> bool:
        """Si su `retired` no es lo que escribe `incubate --retire`: uno solo, y su última línea."""
        at = [n for n, line in enumerate(self.lines) if line.event.get("event") == RETIRED]
        return bool(at) and (len(at) > 1 or at[0] != len(self.lines) - 1)


def of(frozen_id: str, chain: Chain) -> Recorded:
    """Reúne lo apuntado de la congelada `frozen_id` en una cadena ya leída y sin problemas.

    :raises ValueError: si la cadena tiene problemas: sus eventos y sus hashes no irían a la par.
    """
    if chain.problems:
        raise ValueError(f"the chain does not hold: {'; '.join(chain.problems)}")
    ours = [
        Line(e, h)
        for e, h in zip(chain.events, chain.hashes, strict=True)
        if e.get("frozen_id") == frozen_id
    ]

    def kind(*names: str) -> tuple[Line, ...]:
        return tuple(line for line in ours if line.event.get("event") in names)

    return Recorded(kind(HEADER), kind(BAND), kind(*INCUBATION), kind(REFUSAL), tuple(ours))


def misshapen(kinds: list[str]) -> bool:
    """Dice si lo de `incubate` de una congelada no tiene la forma de lo que escribe `incubate`.

    Un `start` primero, como mucho un `verdict`, y nada después de él. Sin nada, vale: no arrancó.
    Un `retired` (Inc-12) no es de `INCUBATION`: solo vale como su última línea, y eso lo dice
    `Recorded.misplaced`, que los lectores miran junto a esto.

    :param kinds: qué es cada evento suyo de `INCUBATION`, en orden.
    """
    return bool(kinds) and (
        kinds[0] != START
        or kinds.count(START) > 1
        or kinds.count(VERDICT) > 1
        or (VERDICT in kinds and kinds[-1] != VERDICT)
    )


@dataclass(frozen=True)
class BandState:
    """Cómo va la banda de una congelada: sin empezar, comprometida, a medias o apuntada."""

    recorded: bool  # su banda ya está en la cadena
    pledged_at: str | None  # el `at` de la cabecera que cuenta (ISO UTC); None sin ninguna
    planned: int | None  # cuántas ventanas tiene esa cabecera
    done: int  # cuántas lleva: las de su borrador, si es el de esa cabecera; todas, ya apuntada
    # Hasta cuándo podía comprometerse (ISO UTC): el que se pasa o el de su primera cabecera.
    deadline: str | None
    on_time: bool | None  # si se comprometió a tiempo; None sin cabecera o sin `deadline`


def band_state(
    frozen_id: str, root: Path, chain: Chain, deadline: pd.Timestamp | None = None
) -> BandState:
    """Dice cómo va la banda de la congelada `frozen_id`: ventanas hechas, de cuántas, y su plazo.

    La cabecera que cuenta es la última apuntada antes de su banda o, sin banda, la última: la
    que `incubate` reanuda si el catálogo y el código no cambiaron (`incubate.the_band`). Las
    hechas de una banda a medias salen de su borrador (`DRAFTS`), solo si es el de esa cabecera;
    si no, 0: la siguiente llamada lo empezaría de nuevo. Se lee sin candado: una línea a medio
    escribir, y las que la sigan, no cuentan.

    El plazo de Inc-8 es `start` + `timestamp.BAND_LATE`, medido sobre el `at` de la cabecera, no
    sobre el final de la banda. `start` sale de los sellos (`timestamp.first_bar`), que aquí no se
    leen: la cabecera lleva su `start` y su `deadline` (A2b), y sin `deadline` se lee de la
    primera que lo lleva, como `incubate.deadline_of` (revisor de la tanda A, s-2). Antes de la
    primera cabecera no hay plazo que leer: quien llama lo pasa, o no se sabe.

    :param chain: la cadena ya leída (`read`), sin problemas.
    :param deadline: `start` + `timestamp.BAND_LATE`; sin él, el de su primera cabecera, y sin
        ninguno, no se dice si llegó a tiempo.
    :raises ValueError: si la cadena tiene problemas (`of`), o más de una banda de ella (solo a
        mano: `incubate` se niega igual, en `band.find`).
    """
    ours = of(frozen_id, chain)
    if len(ours.bands) > 1:
        raise ValueError(f"{frozen_id} has {len(ours.bands)} bands: it must have one")
    position = {h: n for n, h in enumerate(chain.hashes)}
    band = ours.bands[0] if ours.bands else None
    before = position[band.sha256] if band else len(chain.hashes)
    headers = [line.event for line in ours.headers if position[line.sha256] < before]
    header = headers[-1] if headers else None
    pledged_at = header.get("at") if header else None
    said = [h.event["deadline"] for h in ours.headers if isinstance(h.event.get("deadline"), str)]
    if deadline is None and said:
        deadline = pd.Timestamp(said[0])  # lo dicho antes es lo que vale, como `incubate`
    on_time = None
    if deadline is not None and isinstance(pledged_at, str):
        on_time = pd.Timestamp(pledged_at) <= deadline
    planned = len(header["windows"]) if header and isinstance(header.get("windows"), list) else None
    if band is not None:
        done = len(band.event.get("skipped") or []) + len(band.event.get("windows") or [])
    else:
        done = drafted(root / DRAFTS / f"{frozen_id}.jsonl", header) if header else 0
    return BandState(
        recorded=band is not None,
        pledged_at=pledged_at if isinstance(pledged_at, str) else None,
        planned=planned,
        done=done,
        deadline=None if deadline is None else deadline.isoformat(),
        on_time=on_time,
    )


def drafted(draft: Path, header: dict) -> int:
    """Cuenta las ventanas hechas del borrador `draft`, si es el de la cabecera apuntada `header`.

    El borrador empieza por la cabecera con que se planeó (`band.resumed`) y sigue con una línea
    por ventana, numeradas. Es el de `header` si cada campo suyo es el de ella (`band.unlike`).
    """
    try:
        lines = draft.read_bytes().splitlines()
    except FileNotFoundError:
        return 0
    done = 0
    try:
        first = json.loads(lines[0]) if lines else None
        planned = first.get("header") if isinstance(first, dict) else None
        if not isinstance(planned, dict) or not planned:
            return 0
        if any(header.get(k) != v for k, v in planned.items()):
            return 0
        for k, raw in enumerate(lines[1:]):
            row = json.loads(raw)
            if not isinstance(row, dict) or row.get("k") != k:
                break
            done += 1
    except ValueError:  # la línea a medias (o bytes que no son texto): de ahí en adelante, no
        pass
    return done


def band_days(frozen_id: str, root: Path) -> dict | None:
    """Lee el camino diario de la banda de `frozen_id` y lo coteja con su línea (§3 del run 41).

    El archivo `<root>/band-days/<frozen_id>.json` (lo escribe `band.write_days` antes que la
    línea): `frozen_id`, `days` y `windows`, en el orden de las de la banda, cada una con su
    `index` (la posición 0 es la primera de `windows` de la línea), su `start` y las listas
    `total_return` y `max_drawdown`, cuya posición 0 es el día 1 y la última, la cifra final de la
    ventana. Para el abanico de la página (p5/p50/p95 de cada día, con `percentile_method`).

    :returns: lo leído, o None si su banda aún no está apuntada.
    :raises ValueError: si la cadena tiene problemas (`of`), si tiene más de una banda, o si el
        archivo falta, su sha256 no es el `days_sha256` de la línea o no casa con sus ventanas.
    """
    bands = list(of(frozen_id, read(root)).bands)
    if not bands:
        return None
    if len(bands) > 1:
        raise ValueError(f"{frozen_id} has {len(bands)} bands: it must have one")
    line = bands[0].event
    path = root / BAND_DAYS / f"{frozen_id}.json"
    restore = (
        f"restore it from the snapshot of the registry: `git show registro:{SNAPSHOT_DIR}/"
        f"{BAND_DAYS}/{frozen_id}.json > {path}`"
    )
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        raise ValueError(f"no {path}, the daily paths of its band: {restore}") from None
    if hashlib.sha256(data).hexdigest() != line.get("days_sha256"):
        raise ValueError(f"{path} is not the one its band records (another sha256): {restore}")
    days = json.loads(data)
    starts = [w.get("start") for w in line.get("windows") or []]
    if (
        days.get("frozen_id") != frozen_id
        or [w.get("start") for w in days.get("windows") or []] != starts
        or [w.get("index") for w in days["windows"]] != list(range(len(starts)))
    ):
        raise ValueError(f"{path} does not match the windows of its band")
    return days


def stale(
    last: pd.Timestamp | None, now: pd.Timestamp, end: pd.Timestamp | None = None
) -> str | None:
    """Avisa si la última vela de 1m de Hyperliquid tiene más de `STALE` (Mejora Continua, run 37).

    Con el 1m ya en `end`, calla: lo que falta de la incubación ya está en el catálogo (revisor
    del paso 4, m-5). Así lo llama `incubate`; el panel, igual, o avisaría en una incubación ya
    acabada (revisor de Inc-10, m-5).

    :param last: el cierre de la última vela de 1m del catálogo; None si no hay ninguna.
    :param now: la hora con que se compara.
    :param end: el final de la incubación; sin él, avisa aunque ya haya llegado.
    :returns: el aviso, con las horas que quedan para que la API deje de darlas, o None.
    """
    if last is None:
        return "no 1m bar of Hyperliquid in the catalog: --pull"
    if end is not None and last >= end:
        return None
    age = now - last
    if age <= STALE:
        return None
    left = pd.Timedelta(minutes=API_MINUTES) - age
    when = (
        f"within {hours(left)} h, or the minutes after it can no longer come from its API (its "
        f"last {API_MINUTES})"
        if left > pd.Timedelta(0)
        else "now: the minutes after it no longer come from its API, only from what the server "
        "recorded"
    )
    return (
        f"the last 1m bar of Hyperliquid in the catalog closes at {last}, {hours(age)} h ago: "
        f"--pull {when}"
    )


def hours(delta: pd.Timedelta) -> str:
    """Un lapso en horas, con un decimal."""
    return f"{delta / pd.Timedelta(hours=1):.1f}"
