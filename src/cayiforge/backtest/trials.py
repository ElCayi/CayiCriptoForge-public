"""Registro de pruebas: cada backtest lanzado y su resultado, en un archivo que solo crece.

    trials/
        trials.jsonl               una línea por evento: launch, result, sweep, sweep_end, freeze
                                   (y `created`, la primera de uno creado a mano)
        returns/<run_id>.parquet   rentabilidades diarias de cada run, para N^, para recalcular
                                   y para reconocer la copia de una demo (`freeze.elsewhere`)

Es lo que permite juzgar una configuración elegida sin engañarse: el DSR (selection.py) sube el
listón según cuántas se probaron, así que todas tienen que quedar apuntadas, también las que
salieron mal. Lo apunta `runner.run`, así que cuenta cualquier backtest, se lance como se lance.

Vive en el worktree principal, común a todos los worktrees, junto a runs/. Los tests lo dirigen a
un directorio temporal con CAYIFORGE_TRIALS, que fuera de ellos no se acepta (`location`). El común
nunca se empieza solo: si falta o está vacío, nada se apunta (`not_lost`), y crearlo es un paso a
mano (`create`). Varios procesos pueden apuntar a la vez: cada línea se escribe entera, con un
candado. Cada una lleva en `prev` el sha256 de la anterior: una cadena que destapa una línea
editada o borrada en medio. Que falte la cola no lo ve: lo destapan las rentabilidades sin
lanzamiento (`orphan_returns`), al lanzar otro run o un barrido y al congelar, y la foto del
registro y las congeladas al congelar (`freeze`). Reglas y formato, en docs/backtest.md.
"""

import ast
import collections
import dataclasses
import fcntl
import fnmatch
import functools
import hashlib
import importlib.util
import json
import math
import os
import re
import secrets
import subprocess
import sys
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

import pandas as pd

from cayiforge.backtest import hl_rules, metrics, selection, store
from cayiforge.backtest.config import Data, RunConfig, Venue, from_dict
from cayiforge.backtest.simulator import is_simulator
from cayiforge.data.bars import INTERVALS

if TYPE_CHECKING:  # el runner importa este módulo
    from cayiforge.backtest.runner import Result

ENV = "CAYIFORGE_TRIALS"
VERSION = 1
LOG = "trials.jsonl"
# Los estados de un resultado que cuentan como prueba: la liquidada también es un resultado real.
# `error` y `aborted` no dieron un Sharpe con el que elegir.
COUNTED = ("ok", "liquidated")
# Las familias de demostración: runs reales para ver en el panel algo
# concreto (una liquidación, un stop), con parámetros elegidos mirando los datos. Cuentan como
# pruebas, pero `freeze` no las congela y `clone_of` no las cuenta (docs/backtest.md).
DEMO_FAMILIES = ("panel-demo",)
# Lo único que se lanza en una familia de demostración (Cayi, 2026-11-26, Pd-5 = "a'"): las
# configs de configs/demo/, por el sha256 de su archivo. Sin barridos ni archivos sin commitear;
# repetir una sí se puede. Si no, se podría explorar una estrategia en la demo y llevarse la mejor
# a una familia de verdad, con M = 1 y sin aviso de copia. Un test fija la lista
# (test_trials.py): cambiar una config, o añadir otra, es editarla aquí y allí, a la vista.
DEMO_CONFIGS = {
    "panel_demo_backstop.toml": "4c409f20efe0568a6173bf35d1d207980993f4e29024ae42b93940322c35795f",
    "panel_demo_market.toml": "ce967fe823d19b0994f2bd56d740752dd0d1eef472beca2a9ab22d8cd086867e",
    "panel_demo_stop.toml": "1e937859abe8aeaabff73d0254b42ec72771346b0128312f75a77cfffdcc8819",
}
# Las métricas en que una estrategia dice por qué se paró antes de acabar los datos (su
# `report_metrics`): Hold y SmaCross en la primera, el grid en la segunda. Un test
# (test_freeze.py) falla si un módulo de strategies/ con alguna clase no nombra exactamente una.
STOP_REASON_METRICS = ("strategy_stop_reason", "grid_stop_reason")
# Un nombre de familia: `grid` y `grid ` (con un espacio) o `Grid` serían
# familias distintas, cada una con su contador de pruebas. Se valida al lanzar (`check_family`).
FAMILY = re.compile(r"[a-z0-9][a-z0-9._-]*")
# Las fotos del registro (scripts/snapshot-registry.sh): la rama local y, en un clon nuevo, la del
# remoto. Con las dos, el registro tiene que salir de ambas (`freeze.not_grown`).
SNAPSHOTS = ("refs/heads/registro", "refs/remotes/origin/registro")
FROZEN = Path("configs") / "frozen"  # las congeladas, en git (freeze.py)
# Un id de `new_id` (un run, un barrido o una congelada): se pega en un shell sin entrecomillar.
ID = re.compile(r"[0-9]{8}-[0-9]{6}-[A-Za-z0-9._-]+")
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")  # un commit de git, sha-1 o sha-256
# Lo que hay que escribir para crear un registro desde cero (`create`): que Cayi lo ha dicho. Va
# aquí y en docs/backtest.md ("Crear el registro"), junto al porqué, y en ningún mensaje de error.
CREATE_CONFIRM = "Cayi confirmed that no machine has a trials registry to restore"
# Las únicas variables GIT_* que `own_git` deja pasar: dicen dónde está la config de git de quien
# lo lanza (su `safe.directory`), no en qué repo mirar.
GIT_CONFIG_FILES = ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM")


def location(repo: Path = store.REPO) -> Path:
    """Devuelve el directorio del registro: `trials/` del worktree principal o, en un test, ENV.

    ENV es CAYIFORGE_TRIALS, y fuera de los tests no se acepta: si se quedara exportada en una
    terminal, las pruebas reales irían a otro registro y la M de su familia saldría corta sin
    avisar. El panel enseña otro registro con su `--trials`, que no se hereda.

    :raises RuntimeError: si ENV está puesta fuera de un test.
    """
    env = os.environ.get(ENV)
    if env and not in_a_test():
        raise RuntimeError(
            f"{ENV}={env} is set, and only the tests may divert the trials registry: unset it "
            "(the panel shows another registry with --trials)"
        )
    return Path(env) if env else store.main_worktree(repo) / "trials"


def in_a_test() -> bool:
    """Dice si corre dentro de un test de pytest, o en un proceso lanzado por uno."""
    return "PYTEST_CURRENT_TEST" in os.environ


def not_from_a_test() -> None:
    """Falla si un test va a escribir sin CAYIFORGE_TRIALS: lo haría en el registro real.

    Una segunda red, por si faltara la de tests/conftest.py (con `pytest --noconftest`, p. ej.).

    :raises RuntimeError: si es así.
    """
    if in_a_test() and ENV not in os.environ:
        raise RuntimeError(
            f"a test is writing the trials registry without {ENV} (tests/conftest.py)"
        )


def new_id(name: str, started: pd.Timestamp, suffix: str | None = None) -> str:
    """Crea el id de un run, un barrido o una congelada: hora, nombre y un sufijo al azar.

    La hora, la de inicio o la de congelar, en UTC. `suffix` va delante del azar: en un barrido,
    el número de la combinación.
    """
    tail = secrets.token_hex(2)
    return f"{started:%Y%m%d-%H%M%S}-{name}-{f'{suffix}-' if suffix else ''}{tail}"


def append(event: dict, root: Path | None = None) -> dict:
    """Añade un evento al registro, con versión, hora y el hash de la línea anterior.

    Nunca empieza el registro común, ni continúa uno perdido (`not_lost`).

    :returns: la línea escrita.
    :raises RuntimeError: si el registro falta o está vacío y es el común, o quedan rastros de uno.
    """
    not_from_a_test()
    root = root or location()
    if not (root / LOG).exists():
        not_lost(root)  # antes de crearlo: si no, quedaría uno vacío
    return write(event, root, first=False)


def write(event: dict, root: Path, *, first: bool) -> dict:
    """Escribe una línea al final del registro de `root`, encadenada a la anterior.

    :param first: si puede ser la primera (`create`); si no, y no hay ningún evento, `not_lost`.
    :returns: la línea escrita.
    :raises RuntimeError: si hay eventos y la última línea no es uno (cortada al escribir, o
        basura) o no acaba en salto de línea: la nueva se le pegaría detrás y se perdería con ella
        ("line N is not JSON"). Como `band.append`; sin escribir nada.
    """
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root / LOG, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
    with os.fdopen(fd, "r+b") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # otro proceso no escribe entre leer la última y añadir
        prev = last_line(f)
        problem = tail_problem(f, prev)
        # Vacío (también vaciado a 0 bytes), o sin ninguna línea que valga: solo saltos de línea
        # o basura. Lo mismo que frena `read_checked`, para quien llama a `append` sin pasar por él.
        if not first and (prev is None or problem):
            if has_events(f):
                raise RuntimeError(
                    f"the last line of {root / LOG} {problem} (cut while writing?): nothing "
                    'appended. Repair it by hand (docs/backtest.md, "Lo que no cubre")'
                )
            not_lost(root)
        if prev is not None and first:
            raise RuntimeError(f"{root / LOG} already has trials: nothing to create")
        line = {
            "v": VERSION,
            "at": pd.Timestamp.now(tz="UTC").isoformat(),
            **event,
            "prev": hashlib.sha256(prev).hexdigest() if prev else None,
        }
        f.write((json.dumps(line, ensure_ascii=False, default=str) + "\n").encode())
        f.flush()
        os.fsync(f.fileno())
    return line


def is_common(root: Path, repo: Path | None = None) -> bool:
    """Dice si `root` es el registro común: `trials/` del worktree principal de este checkout.

    O el del propio checkout, aunque sea un worktree enlazado: ahí lo sitúa `location` si git
    falla al buscar el principal (`store.main_worktree` devuelve entonces el checkout). Sin
    contarlo, un fallo pasajero de git al situarlo dejaría empezar un registro en el `trials/`
    de un carril.
    """
    repo = repo or store.REPO
    return root.resolve() in {(c / "trials").resolve() for c in (store.main_worktree(repo), repo)}


def not_lost(root: Path) -> None:
    """Falla si el registro de `root` falta o no tiene eventos y es el común, o quedan rastros.

    Sin eventos: vacío, o con solo saltos de línea o líneas que no son JSON.

    El común nunca se empieza solo: en un clon nuevo, o en otra
    máquina, pondría la M de cada familia a cero sin avisar. Se restaura desde su foto, y solo en
    la única máquina de investigación: dos registros que crecen por separado son dos cadenas que
    no se juntan. Uno nuevo de verdad se crea a mano (`create`). Se mira el archivo, no si hay
    foto: un clon de una sola rama no la trae.

    Los demás (los de los tests, el de ejemplo de scripts/trials_demo.py) sí empiezan solos, salvo
    con rastros de uno perdido: sus rentabilidades (`returns/`) o runs en el `runs/` de al lado,
    donde viven los del principal.

    :raises RuntimeError: si es así.
    """
    if is_common(root):
        raise RuntimeError(
            f"no trials registry in {root} ({LOG} is missing or has no valid line), and the "
            "common one is never started from zero: M would restart for every family. Restore "
            'it from its snapshot (docs/backtest.md, "Restaurar desde la foto"), and only if this '
            "is the one research machine: two registries that grow apart cannot be merged, so on "
            "any other clone no backtest is launched. If you think there is nothing to restore, "
            "ask Cayi before anything else: a brand-new registry is hers to decide, and it is "
            'created by hand (docs/backtest.md, "Crear el registro")'
        )
    traces = lost_traces(root)
    if traces:
        raise RuntimeError(
            f"{LOG} in {root} is missing or empty, but {' and '.join(map(str, traces))} have "
            "results: the registry was lost; restore it from its copy instead of starting from zero"
        )


def lost_traces(root: Path) -> list[Path]:
    """Busca rastros de un registro en `root`: sus `returns/`, o runs en el `runs/` de al lado."""
    returns, runs = root / "returns", root.parent / "runs"
    traces = []
    if returns.is_dir() and any(returns.glob("*.parquet")):
        traces.append(returns)
    if runs.is_dir() and any(d.is_dir() and not d.name.startswith(".") for d in runs.iterdir()):
        traces.append(runs)  # los directorios de run, no un index.parquet suelto
    return traces


def create(root: Path | None = None, repo: Path | None = None, *, confirm: str = "") -> dict:
    """Crea el registro desde cero, con su primera línea: el paso a mano que `append` nunca da.

    Solo para un registro nuevo de verdad (un proyecto que empieza, sin foto de la que restaurar
    en ninguna máquina). Nada lo llama: se lanza a mano, tras consultarlo con Cayi, y se niega si
    hay algo que restaurar o si no se puede saber (`to_restore`): un segundo registro, en otra
    máquina o en otro clon, sería otra cadena, con la M de cada familia a cero.

    :param repo: el checkout en cuyo git se buscan las fotos y las congeladas; por defecto, este.
    :param confirm: CREATE_CONFIRM, escrito a mano: que Cayi ha dicho que no hay nada que
        restaurar. Lo que este clon no puede ver (otra máquina que nunca subió su foto) solo lo
        sabe ella.
    :returns: la línea escrita.
    :raises RuntimeError: si ya hay registro, quedan rastros de uno (`lost_traces`), hay algo que
        restaurar o no se sabe (`to_restore`), o falta la confirmación.
    """
    not_from_a_test()
    root = root or location()
    traces = lost_traces(root)
    if traces:
        raise RuntimeError(
            f"{' and '.join(map(str, traces))} have results: the registry of {root} was lost, "
            "restore it from its copy instead of creating one"
        )
    reason = to_restore(repo or store.REPO)
    if reason:
        raise RuntimeError(reason)
    if confirm != CREATE_CONFIRM:
        raise RuntimeError(
            "a registry is created only when no machine has one to restore, and this clone "
            "cannot see the others: ask Cayi first. With her yes, pass as `confirm` the "
            'sentence of docs/backtest.md, "Crear el registro"'
        )
    return write(
        {"event": "created", "checkout": str(store.REPO), "git": store.git_state()},
        root,
        first=True,
    )


def to_restore(repo: Path) -> str | None:
    """Dice por qué no se crea un registro en el checkout `repo`: hay uno que restaurar, o quizá.

    Hay uno si el repo tiene una foto (`snapshots`: la rama `registro`, o la de cualquier remoto)
    o alguna congelada en git (FROZEN, aquí o en el worktree principal): se congeló con un
    registro. Y no se sabe si git no contesta (sin git, fuera de un repo, "dubious ownership"…),
    o si el clon puede no haber traído la foto de alguno de sus remotos, se llame como se llame:
    uno superficial, o uno que no trae la rama `registro` (`git clone --single-branch`). Ante la
    duda, no (revisor del paso del registro, M-1).

    Todo se le pregunta al git de `repo`, y solo a él (`own_git`).

    :returns: el motivo para negarse, o None si no hay nada que restaurar.
    """
    restore = '(docs/backtest.md, "Restaurar desde la foto") instead of creating one'
    try:
        remotes = own_git(repo, "remote").split()
        found = snapshots(repo, remotes)
        shallow = own_git(repo, "rev-parse", "--is-shallow-repository") == "true"
        fetched = {name: git_config(repo, f"remote.{name}.fetch") for name in remotes}
        # La primera entrada es siempre el worktree principal (como en `store.main_worktree`).
        listed = own_git(repo, "worktree", "list", "--porcelain").splitlines()
        main = Path(listed[0].removeprefix("worktree "))
    except (OSError, subprocess.CalledProcessError) as exc:
        return (
            f"git cannot say whether {repo} has a snapshot of the registry "
            f"({type(exc).__name__}: {exc}): without knowing it, none is created. Fix git first"
        )
    if found:
        return f"there is a snapshot of the registry ({', '.join(found)}): restore it {restore}"
    frozen = sorted(
        str(path)
        for checkout in {repo.resolve(), main.resolve()}
        for path in (checkout / FROZEN).glob("*.json")
    )
    if frozen:
        more = f" and {len(frozen) - 1} more" if len(frozen) > 1 else ""
        return (
            f"{frozen[0]}{more} was frozen with a registry, so one exists: find its snapshot "
            f"(the branch registro of the remote, or the research machine) and restore it {restore}"
        )

    def bring(name: str) -> str:
        return (
            f"bring that branch first (git fetch {name} registro:refs/remotes/{name}/registro) "
            f"and, if the remote has it, restore it {restore}"
        )

    if shallow:
        return (
            f"{repo} is a shallow clone, which may not have brought the snapshot of the "
            f"registry (the branch registro): {bring(next(iter(remotes), 'origin'))}. If the "
            "remote has none, make the clone complete (git fetch --unshallow) before creating one"
        )
    for name, refspecs in fetched.items():
        if not covers(refspecs, SNAPSHOTS[0]):
            return (
                f"{repo} does not fetch the branch registro from its remote {name} "
                f"(remote.{name}.fetch = {' '.join(refspecs) or 'nothing'}), so it may lack the "
                f"snapshot of the registry: {bring(name)}. If the remote has none, fetch every "
                f"branch (git remote set-branches {name} '*' && git fetch {name}) before "
                "creating one"
            )
    return None


def snapshots(repo: Path, remotes: Iterable[str] = ()) -> list[str]:
    """Lista las fotos del registro que tiene el git de `repo`: la rama local y las de sus remotos.

    Las de cualquier remoto, no solo `origin` (revisor-b del paso del registro, m-2): un clon
    hecho con `git clone --origin upstream` trae la suya en `refs/remotes/upstream/registro`. El
    `*` del patrón no cruza una `/`, así que las de `remotes` se piden además por su nombre, por
    si alguno la lleva. Ninguna no es un fallo: git sale con 0 y sin líneas. Un fallo de verdad
    (sin git, fuera de un repo, "dubious ownership"…) no dice nada, y se propaga.

    :param remotes: los nombres de los remotos de `repo` (`git remote`).
    :raises OSError: si no se puede lanzar git.
    :raises subprocess.CalledProcessError: si git falla sin contestar.
    """
    named = {f"refs/remotes/{name}/registro" for name in remotes}
    patterns = sorted({SNAPSHOTS[0], "refs/remotes/*/registro", *named})
    return own_git(repo, "for-each-ref", "--format=%(refname)", *patterns).split()


def git_config(repo: Path, key: str) -> list[str]:
    """Lee los valores de `key` en la config de git de `repo`; ninguno si no está puesta.

    :raises OSError: si no se puede lanzar git.
    :raises subprocess.CalledProcessError: si git falla (su salida 1 es "no está puesta").
    """
    try:
        return own_git(repo, "config", "--get-all", key).split()
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:
            raise
        return []


def own_git(repo: Path, *args: str) -> str:
    """Ejecuta git en `repo` sin las variables GIT_* heredadas, y devuelve su salida.

    Con un GIT_DIR heredado (git se lo exporta a un hook, y a todo lo que el hook lance), git
    contesta por ese otro repo aunque corra en `repo`: `create` miraría las fotos y los remotos
    de otro (revisor-b del paso del registro, m-7). Como `trials_demo.snapshot`, salvo que aquí
    pasan GIT_CONFIG_FILES: git solo lee, y con la config de quien lo lanza.

    :raises OSError: si no se puede lanzar git.
    :raises subprocess.CalledProcessError: si git falla.
    """
    run = subprocess.run(
        ["git", *args], cwd=repo, env=own_env(), capture_output=True, text=True, check=True
    )
    return run.stdout.strip()


def own_env() -> dict[str, str]:
    """Devuelve el entorno de `own_git`: el de quien lo lanza, sin GIT_* salvo GIT_CONFIG_FILES.

    Y sin los reemplazos de `git replace` (GIT_NO_REPLACE_OBJECTS): con uno, git enseña otro
    contenido en lugar de un commit, y `timestamp.require` tomaría por el de `freeze` uno
    fabricado, aunque el de verdad estuviera en GitHub (revisor del paso 1, M-3). Y sin
    `.git/info/grafts` (GIT_GRAFT_FILE), que git sigue leyendo con lo anterior: un graft le da
    a un commit otros padres, y metería en la historia de HEAD uno que no está (diseño de Inc-2).
    Ni el commit-graph (`core.commitGraph`), una caché de padres que git podría creer antes que
    a los commits.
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
        # Con GIT_GRAFT_FILE puesta, git avisa en stderr de que los grafts están obsoletos, y el
        # aviso se colaría en los mensajes que citan a git.
        "GIT_CONFIG_KEY_1": "advice.graftFileDeprecated",
        "GIT_CONFIG_VALUE_1": "false",
    }


def covers(refspecs: list[str], ref: str) -> bool:
    """Dice si unos refspecs de fetch traen `ref` del remoto: alguno lo cubre y ninguno lo excluye.

    `+refs/heads/*:refs/remotes/origin/*` (un clon normal) cubre toda rama; el de un clon de una
    sola rama, solo la suya. Uno que empieza por `^` excluye.
    """
    sources = [spec.removeprefix("+").split(":")[0] for spec in refspecs]
    excluded = any(fnmatch.fnmatchcase(ref, s[1:]) for s in sources if s.startswith("^"))
    return not excluded and any(
        fnmatch.fnmatchcase(ref, s) for s in sources if not s.startswith("^")
    )


def is_event(line: bytes | None) -> bool:
    """Dice si una línea del registro es un evento: un objeto JSON."""
    if not line:
        return False
    try:
        return isinstance(json.loads(line), dict)
    except ValueError:
        return False


def has_events(f: BinaryIO) -> bool:
    """Dice si un registro abierto en binario tiene algún evento; lo lee entero.

    Solo se llama cuando no se puede escribir detrás de su última línea (`write`), que con un
    registro sano no pasa.
    """
    f.seek(0)
    return any(is_event(line) for line in f.read().splitlines())


def tail_problem(f: BinaryIO, prev: bytes | None) -> str | None:
    """Dice por qué no se puede escribir detrás de la última línea `prev` de `f`, o None.

    Una que no es un evento (a medias, o basura), o una entera sin su salto de línea (un corte
    justo antes, o una reparación a mano que se lo comió; revisor del corrector del paso 4, m-2):
    en los dos casos la nueva se le pegaría detrás. Un archivo vacío vale.
    """
    if prev is None:
        return None
    if not is_event(prev):
        return "is not an event"
    f.seek(-1, os.SEEK_END)
    return None if f.read(1) == b"\n" else "does not end with a line break"


def last_line(f: BinaryIO) -> bytes | None:
    """Lee la última línea completa de un archivo abierto en binario, sin el salto final."""
    end = f.seek(0, os.SEEK_END)
    if end == 0:
        return None
    chunk, data = 4096, b""
    pos = end
    while pos > 0:
        pos = max(0, pos - chunk)
        f.seek(pos)
        data = f.read(end - pos)
        if data.count(b"\n") >= 2 or pos == 0:
            break
    return data.rstrip(b"\n").rsplit(b"\n", 1)[-1]


@dataclass
class Registry:
    """Los eventos del registro, en orden, lo que no cuadra en la cadena, su cabeza y returns/."""

    events: list[dict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    hashes: list[str] = field(default_factory=list)  # el sha256 de cada línea, en orden
    # Los run_id con rentabilidades en returns/, listados antes de leer el log: un run que apunta
    # entre medias tiene su `launch` escrito antes que ellas, así que no parece huérfano.
    returns: set[str] = field(default_factory=set)

    @property
    def head(self) -> str | None:
        """El sha256 de la última línea: lo que la siguiente pondrá en `prev`."""
        return self.hashes[-1] if self.hashes else None


def read(root: Path | None = None, log: str = LOG) -> Registry:
    """Lee el registro y comprueba la cadena de hashes línea a línea.

    :param log: el archivo, dentro de `root`; otro que `trials.jsonl` con la misma cadena: el de
        las bandas de la incubación (`band.LOG`).
    """
    root = root or location()
    path = root / log
    registry = Registry(returns={p.stem for p in (root / "returns").glob("*.parquet")})
    if not path.exists():
        return registry
    with open(path, "rb") as f:
        fcntl.flock(f, fcntl.LOCK_SH)  # una línea a medio escribir daría un falso "is not JSON"
        lines = f.read().splitlines()
    for n, raw in enumerate(lines, start=1):
        expected = registry.hashes[-1] if registry.hashes else None
        registry.hashes.append(hashlib.sha256(raw).hexdigest())
        try:
            event = json.loads(raw)
        except ValueError:  # también UnicodeDecodeError: bytes que no son texto
            registry.problems.append(f"line {n} is not JSON")
            continue
        if not isinstance(event, dict):  # JSON que no es un objeto, como en `is_event`
            registry.problems.append(f"line {n} is not an event")
            continue
        if event.get("prev") != expected:
            registry.problems.append(f"line {n} does not follow the previous one")
        registry.events.append(event)
    return registry


def canonical(obj: object) -> str:
    """Escribe `obj` como JSON canónico: claves ordenadas, sin espacios, 3.0 como 3."""
    return json.dumps(integral(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def integral(obj: object) -> object:
    """Cambia los float enteros por int, en todo `obj`, para que 3 y 3.0 den el mismo hash."""
    if isinstance(obj, float) and obj.is_integer():
        return int(obj)
    if isinstance(obj, dict):
        return {k: integral(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [integral(v) for v in obj]
    return obj


def digest(obj: object) -> str:
    """Calcula el sha256 del JSON canónico de `obj`."""
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


def assumptions(config: dict) -> dict:
    """Extrae de una config (`RunConfig.to_dict`) los supuestos del simulador, por su ruta.

    Son lo que no decide la estrategia sino cómo se la simula: los supuestos del modelo del
    exchange (`venue.*`) y la fidelidad de la ejecución (`data.execution_bar`,
    `data.max_unwatched_share`). No entran en la `trial_key`, y solo se congela con los de por
    defecto. Las reglas oficiales de Hyperliquid (`rules`) tampoco entran en
    ella, pero no son un supuesto: se comparan con las que rigen hoy (`rule_changes`).
    """
    data = config["data"]
    return {
        **{f"venue.{k}": v for k, v in config["venue"].items()},
        **{f"data.{k}": data[k] for k in ("execution_bar", "max_unwatched_share")},
    }


DEFAULT_ASSUMPTIONS = assumptions(
    {"venue": dataclasses.asdict(Venue()), "data": dataclasses.asdict(Data(instrument="", bar=""))}
)


def assumption_changes(config: dict) -> list[str]:
    """Dice qué supuestos del simulador de una config no son los de por defecto."""
    found = assumptions(config)
    return [
        f"{route} = {found.get(route)!r} (default {default!r})"
        for route, default in DEFAULT_ASSUMPTIONS.items()
        if found.get(route) != default
    ]


def config_rules(config: dict) -> dict:
    """Extrae de una config guardada (`RunConfig.to_dict`) sus reglas de Hyperliquid.

    De `rules` o, en una de antes de la tabla con fecha (los lanzamientos viejos del registro),
    de donde vivían entonces: dentro de `venue`. Las que no traiga, faltan.
    """
    venue = config.get("venue") or {}
    return {k: venue[k] for k in hl_rules.VALUES if k in venue} | (config.get("rules") or {})


def rules_of(result: dict, launch: dict) -> dict:
    """Devuelve las reglas de Hyperliquid con que se simuló un resultado: sus valores.

    De la fila que apuntó (`rules`) o, en uno de antes de la tabla con fecha, de la config de su
    lanzamiento (`config_rules`). Las que no consten, faltan, y al compararlas con las de hoy
    salen más baratas (`hl_rules.compare`): lo pesimista.
    """
    row = result.get("rules")
    if isinstance(row, dict):
        return {k: row[k] for k in hl_rules.VALUES if k in row}
    return config_rules(launch.get("config") or {})


def rule_changes(config: dict, today: dict | None = None) -> list[str]:
    """Dice en qué se apartan las reglas de Hyperliquid de una config de las que rigen hoy.

    :param today: la fila en vigor (`hl_rules.current`), si ya se leyó; si no, se lee.
    """
    return told_rules(config_rules(config), hl_rules.current() if today is None else today)


def told_rules(found: dict, today: dict) -> list[str]:
    """Escribe en qué se apartan unas reglas de Hyperliquid (`found`) de las de hoy (`today`)."""
    return [
        f"rules.{c['field']} = {c['from']!r} (today {c['to']!r})"
        for c in hl_rules.changes(found, today)
    ]


def requested_sha256(config: dict) -> str:
    """Calcula el hash de una config pedida (`RunConfig.to_dict`), sin sus reglas de Hyperliquid.

    Reconoce la misma config en dos lanzamientos (`judge.in_progress`, el `planned` de un
    barrido). Sin `rules`: no se piden, son las que rigen el día de cada lanzamiento, y con ellas
    dentro, tras una fila nueva en la tabla, un barrido a medias o un lanzamiento sin resultado no
    se reconocerían al relanzarlos y contarían en M para siempre.
    """
    return digest({k: v for k, v in config.items() if k != "rules"})


def trial_key(cfg: RunConfig, strategy_hash: str) -> str:
    """Identifica una prueba: lo que decide la estrategia sobre qué datos, con la config resuelta.

    Entran la estrategia (ruta, parámetros resueltos y el hash de su código), los datos
    (instrumento, intervalo y rango resuelto) y la cuenta. Quedan fuera el nombre, la familia y el
    catálogo (cosméticos o de ubicación), y los supuestos del simulador (`venue`, barras de
    ejecución): si no, cambiar un valor por defecto del simulador duplicaría las pruebas. Y las
    reglas de Hyperliquid (`rules`): repetir una prueba con las de hoy tiene que sustituirla, no
    sumar otra.
    """
    return digest(trial_fields(cfg) | {"strategy_sha256": strategy_hash})


def codeless_key(cfg: RunConfig, defaults: dict) -> str:
    """Identifica una prueba sin el código de su estrategia: la `trial_key` sin `strategy_sha256`.

    Con lo resuelto (parámetros, rango y cuenta) y, debajo de los parámetros, los valores por
    defecto de la clase de config de la estrategia (`config_defaults`; Cayi, 2026-11-30, Dk = a).
    Así dos configs que piden lo mismo escrito de otra forma dan la misma, también con la
    estrategia editada entre una y otra: `budget` igual al capital, el `leverage` de la cuenta en
    `params`, un `start` dentro de la misma primera barra, o un valor por defecto quitado o escrito
    a mano (el `stop_k` del grid). Con ella `freeze.elsewhere` reconoce la copia de una demo
    (revisor-b del paso del registro, M-1).

    :param defaults: los del código que corrió (`codeless_key_now`) o, en un resultado apuntado
        sin la clave, los del de entonces (`derived_codeless_key`).
    """
    return codeless_digest(trial_fields(cfg), defaults)


def codeless_digest(fields: dict, defaults: dict) -> str:
    """Calcula la clave sin el código de los campos de una prueba (`trial_fields`) y sus defaults.

    Los parámetros pedidos o resueltos mandan sobre los valores por defecto.
    """
    strategy = fields["strategy"]
    params = defaults | strategy["params"]
    return digest(fields | {"strategy": {"path": strategy["path"], "params": params}})


def codeless_key_now(cfg: RunConfig, strategy_hash: str | None) -> str:
    """Calcula la clave sin el código de un run que acaba de correr, del código que corrió.

    Los valores por defecto se leen del módulo de su estrategia en disco, y solo si es el que
    corrió: su hash es el del lanzamiento (`strategy_hash`). Con el mismo lector que la clave de
    una prueba vieja (`derived_codeless_key`), para que las dos den la misma con el mismo código.

    :raises ValueError: si el código en disco no es el que corrió o no se leen sus valores por
        defecto, con por qué.
    """
    path = cfg.strategy.path
    try:
        source = strategy_file(path).read_text()
    except (ModuleNotFoundError, OSError) as exc:
        raise ValueError(f"its strategy module cannot be read ({type(exc).__name__})") from exc
    if strategy_hash is None or source_sha256(source) != strategy_hash:
        raise ValueError("the strategy code on disk is not the code it ran")
    return codeless_key(cfg, config_defaults(source, path))


def derived_codeless_key(result: dict, launch: dict, runs: Path, repo: Path) -> str:
    """Deriva la clave sin el código de un resultado apuntado antes de ella.

    De `runs/<run_id>/config.json`, comprobando que sus campos y el `strategy_sha256` del
    lanzamiento dan la `trial_key` apuntada en el registro encadenado. Los valores por defecto,
    del código **de entonces**, nunca del de hoy (no sería exacto): el módulo de la estrategia en
    el commit de su `run.json` (`git show`), si su hash es el apuntado, y leídos de su árbol
    sintáctico sin importarlo (`config_defaults`).

    :param runs: el directorio de los runs.
    :param repo: un checkout del repo, donde buscar el commit.
    :raises ValueError: si no se puede, con por qué: falta el run o el commit, el árbol estaba
        sucio, la config no da su `trial_key`, el código no da su hash o un valor por defecto no
        es un literal.
    """
    run_dir = runs / result["run_id"]
    try:
        saved = json.loads((run_dir / "config.json").read_text())
        state = json.loads((run_dir / "run.json").read_text()).get("git") or {}
    except FileNotFoundError as exc:
        raise ValueError(f"its run is not in {runs}") from exc
    except (OSError, json.JSONDecodeError, AttributeError) as exc:
        raise ValueError(f"its run cannot be read ({type(exc).__name__})") from exc
    commit, code = state.get("commit"), launch.get("strategy_sha256")
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        raise ValueError("its run.json does not say its git commit")
    if state.get("dirty") is True:
        raise ValueError(f"it was run on {commit[:12]} with changes in the tree (dirty)")
    if state.get("dirty") is not False:
        raise ValueError("its run.json does not say whether the tree had changes")
    try:
        strategy, data = saved["strategy"], saved["data"]
        fields = {
            "strategy": {"path": strategy["path"], "params": strategy.get("params") or {}},
            "data": {k: data.get(k) for k in ("instrument", "bar", "start", "end")},
            "account": saved["account"],
        }
    except (KeyError, TypeError) as exc:
        raise ValueError("its config.json lacks the strategy, data or account") from exc
    if not code or digest(fields | {"strategy_sha256": code}) != result.get("trial_key"):
        raise ValueError(
            "its config.json and the strategy_sha256 of its launch do not give the trial_key in "
            "the registry"
        )
    path = fields["strategy"]["path"]
    source = source_at(repo, commit, path)
    if source_sha256(source) != code:
        raise ValueError(f"the strategy at {commit[:12]} is not the code it ran (another sha256)")
    return codeless_digest(fields, config_defaults(source, path))


def source_at(repo: Path, commit: str, path: str) -> str:
    """Saca de git el código del módulo de la estrategia `path` ("módulo:Clase") en `commit`.

    En `src/`, como los paquetes del repo: el módulo `a.b`, `src/a/b.py` o `src/a/b/__init__.py`.

    :raises ValueError: si el commit no está en `repo` o no tiene el módulo.
    """
    module = path.split(":")[0].replace(".", "/")
    if git_text(repo, "cat-file", "-e", f"{commit}^{{commit}}") is None:
        raise ValueError(f"the commit {commit[:12]} of its run is not in {repo}")
    for file in (f"src/{module}.py", f"src/{module}/__init__.py"):
        source = git_text(repo, "show", f"{commit}:{file}")
        if source is not None:
            return source
    raise ValueError(f"the commit {commit[:12]} has no src/{module}.py")


def git_text(repo: Path, *args: str) -> str | None:
    """Ejecuta git en `repo`, sin lo heredado (`own_git`), y devuelve su salida; None si falla."""
    try:
        return own_git(repo, *args)
    except (OSError, subprocess.CalledProcessError):
        return None


def git_bytes(repo: Path, *args: str) -> bytes | None:
    """Ejecuta git en `repo`, sin lo heredado (`own_git`): su salida tal cual, o None si falla.

    También si no se puede lanzar (sin git, o `repo` no existe).
    """
    try:
        run = subprocess.run(["git", *args], cwd=repo, env=own_env(), capture_output=True)
    except OSError:
        return None
    return run.stdout if run.returncode == 0 else None


def config_defaults(source: str, path: str) -> dict:
    """Lee del código de un módulo de estrategia los valores por defecto de su clase de config.

    Del árbol sintáctico, sin importarlo: el código de una prueba vieja sale de git y no se
    ejecuta. La clase es la que instancia el runner, `<Clase>Config`
    de `path` ("módulo:Clase"), y sus campos, los anotados en ella con un valor: un literal, o el
    nombre de una constante del módulo asignada una sola vez a un literal (`RANGE_DAYS = 30`).
    Tiene que heredar solo de `StrategyConfig`: sus campos son de Nautilus, no de la estrategia,
    y otra clase base podría traer valores que no están en este módulo. Un test compara lo leído
    con la clase importada, en cada estrategia del repo.

    :raises ValueError: si la clase no está una sola vez, hereda de otra o un valor no se lee como
        literal, con por qué.
    """
    name = path.split(":")[-1] + "Config"
    tree = ast.parse(source)
    found = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name]
    if len(found) != 1:
        raise ValueError(f"{name} is not defined once at the top of its module")
    (cls,) = found
    bases = [ast.unparse(b) for b in cls.bases]
    if len(bases) != 1 or bases[0].split(".")[-1] != "StrategyConfig":
        raise ValueError(
            f"{name} inherits from {', '.join(bases) or 'nothing'}, not only from StrategyConfig: "
            "its defaults may not all be in its module"
        )
    constants = module_constants(tree)
    defaults = {}
    for node in cls.body:
        if not isinstance(node, ast.AnnAssign) or not isinstance(node.target, ast.Name):
            continue
        if node.value is None or "ClassVar" in ast.unparse(node.annotation):
            continue  # sin valor por defecto, o no es un campo
        value = constants.get(node.value.id) if isinstance(node.value, ast.Name) else node.value
        try:
            if value is None:
                raise ValueError(node.value.id if isinstance(node.value, ast.Name) else "")
            defaults[node.target.id] = plain(ast.literal_eval(value))
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f"the default of {name}.{node.target.id} ({ast.unparse(node.value)}) is not a "
                "literal, nor a constant of its module assigned once to one"
            ) from exc
    return defaults


def module_constants(tree: ast.Module) -> dict[str, ast.expr]:
    """Da el valor de cada nombre del módulo `tree` que se asigna una sola vez, en lo alto.

    Un nombre que se vuelve a asignar, se importa, se declara `global` en una función o se asigna
    de otra forma (desempaquetando, en un `for`) queda fuera: su valor al crear la clase de
    config no se sabría sin ejecutar el módulo.
    """
    bound: collections.Counter[str] = collections.Counter()
    values: dict[str, ast.expr] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            if isinstance(stmt.targets[0], ast.Name):
                values[stmt.targets[0].id] = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if stmt.value is not None:
                values[stmt.target.id] = stmt.value
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            bound[stmt.name] += 1
        elif isinstance(stmt, ast.Import | ast.ImportFrom):
            bound.update((a.asname or a.name).split(".")[0] for a in stmt.names)
        else:
            bound.update(
                n.id
                for n in ast.walk(stmt)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
            )
    for node in ast.walk(tree):
        if isinstance(node, ast.Global | ast.Nonlocal):
            bound.update(node.names)
    return {k: v for k, v in values.items() if bound[k] == 1}


def plain(value: object) -> object:
    """Devuelve `value` tal como va en JSON (una tupla, como lista), si es de los tipos de JSON.

    :raises ValueError: si no (un `set`, `bytes`, un complejo): no tendría clave canónica.
    """
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, list | tuple):
        return [plain(v) for v in value]
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return {k: plain(v) for k, v in value.items()}
    raise ValueError(f"{type(value).__name__} is not a JSON value")


def trial_fields(cfg: RunConfig) -> dict:
    """Reúne lo que identifica una prueba salvo el código de su estrategia (`trial_key`)."""
    data = cfg.data
    return {
        "strategy": {"path": cfg.strategy.path, "params": cfg.strategy.params},
        "data": {"instrument": data.instrument, "bar": data.bar, "start": data.start,
                 "end": data.end},
        "account": dataclasses.asdict(cfg.account),
    }  # fmt: skip


def strategy_sha256(path: str) -> str:
    """Calcula el hash del código del módulo de una estrategia ("módulo:Clase").

    Sobre su árbol sintáctico sin docstrings: no cambia con comentarios ni con el formato, sí con
    la lógica (también con un valor por defecto de su config, que vive en el módulo).
    """
    return code_sha256(strategy_file(path))


def strategy_file(path: str) -> Path:
    """Devuelve el archivo del módulo de una estrategia ("módulo:Clase").

    :raises ModuleNotFoundError: si no lo encuentra.
    """
    spec = importlib.util.find_spec(path.split(":")[0])
    if spec is None or spec.origin is None:
        raise ModuleNotFoundError(f"no module for strategy {path!r}")
    return Path(spec.origin)


def code_sha256(path: Path) -> str:
    """Calcula el hash del árbol sintáctico de un módulo de Python, sin docstrings.

    Sobre el código que se regenera del árbol (`ast.unparse`), que no cambia entre versiones de
    Python como `ast.dump` (la 3.13 omite los campos vacíos): si no, otra versión daría otras
    `trial_key` al mismo código y duplicaría las pruebas. Un test fija el hash de un fragmento.
    """
    return source_sha256(path.read_text())


def source_sha256(source: str) -> str:
    """Calcula el hash del código de un módulo de Python, sin docstrings (`code_sha256`)."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    node.body = body[1:] or [ast.Pass()]
    return hashlib.sha256(ast.unparse(tree).encode()).hexdigest()


def simulator_sha256(repo: Path = store.REPO) -> str:
    """Calcula el hash del simulador, tal como está en disco: los archivos que mueven el resultado.

    Son los de `simulator.SIMULATOR`, cada uno con `file_sha256`.
    """
    files = sorted(
        p
        for p in [*(repo / "src" / "cayiforge").rglob("*"), repo / "uv.lock"]
        if p.is_file() and "__pycache__" not in p.parts
        and is_simulator(p.relative_to(repo).as_posix())
    )  # fmt: skip
    hashes = {p.relative_to(repo).as_posix(): file_sha256(p) for p in files}
    return digest(hashes)


def file_sha256(path: Path) -> str:
    """Calcula el hash de un archivo del simulador (`simulator_sha256`).

    Python, por su árbol sintáctico sin docstrings; uv.lock, por las versiones de las
    dependencias de ejecución (`runtime_lock`); lo demás, por sus bytes.
    """
    if path.suffix == ".py":
        return code_sha256(path)
    if path.name == "uv.lock":
        return digest(runtime_lock(path))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def runtime_lock(path: Path) -> list[str]:
    """Lista, como `nombre==versión @ origen` y en orden, las dependencias de ejecución de uv.lock.

    Las que arrastran las dependencias del proyecto, sin sus grupos (panel, desarrollo), con
    marcadores de plataforma o sin ellos: lo mismo que `uv export --no-default-groups`. Las del
    panel o de los linters no mueven un backtest, y parchearlas no debe cambiar el simulador. El
    origen (`registry=https://pypi.org/simple`, p. ej.) va porque la misma versión de un fork o de
    git puede ser otro código.

    :raises ValueError: si el lock no tiene exactamente un proyecto editable (el nuestro).
    """
    lock = tomllib.loads(path.read_text())
    packages = {p["name"]: p for p in lock["package"]}
    editable = [p for p in lock["package"] if "editable" in p.get("source", {})]
    if len(editable) != 1:
        names = [p["name"] for p in editable]
        raise ValueError(f"{path}: expected exactly one editable project, found {names}")
    (project,) = editable
    found: set[str] = set()
    pending = list(project.get("dependencies", []))
    while pending:
        dep = pending.pop()
        package = packages[dep["name"]]
        for extra in dep.get("extra", []):  # `paquete[extra]`: trae también sus opcionales
            pending += package.get("optional-dependencies", {}).get(extra, [])
        if dep["name"] not in found:
            found.add(dep["name"])
            pending += package.get("dependencies", [])
    return sorted(
        f"{name}=={packages[name]['version']} @ {origin(packages[name])}" for name in found
    )


def origin(package: dict) -> str:
    """Escribe de dónde sale un paquete de uv.lock (su `source`), como `clave=valor`."""
    return " ".join(f"{k}={v}" for k, v in sorted(package.get("source", {}).items()))


# Los hashes del código que este proceso cargó, tomados la primera vez que se piden: el del
# simulador, al importar el runner, y el de una estrategia, justo antes de importarla. Un proceso
# que lanza varios runs (un barrido) no vuelve a importar lo ya importado: releer el disco en cada
# run atribuiría a un código editado lo que salió del cargado.
@functools.cache
def loaded_simulator_sha256() -> str:
    """Devuelve el hash del simulador que cargó este proceso (`simulator_sha256`)."""
    return simulator_sha256()


LOADED_STRATEGIES: dict[str, str] = {}  # módulo de estrategia: el hash de su código al importarlo


def loaded_strategy_sha256(path: str) -> str | None:
    """Devuelve el hash de la estrategia `path` que cargó este proceso (`strategy_sha256`).

    None si otro código ya importó su módulo sin pedirlo antes (otra estrategia que hereda de
    ella, p. ej.): el disco puede haber cambiado desde entonces, y no se sabe qué código corre.
    """
    module = path.split(":")[0]
    if module not in LOADED_STRATEGIES:
        if module in sys.modules:
            return None
        LOADED_STRATEGIES[module] = strategy_sha256(path)
    return LOADED_STRATEGIES[module]


def code_changed(path: str, strategy_hash: str | None) -> str | None:
    """Dice qué código cambió en disco desde que este proceso lo cargó; None si ninguno.

    :param strategy_hash: el de la estrategia `path` al lanzar el run.
    """
    changed = []
    if strategy_sha256(path) != strategy_hash:
        changed.append("strategy")
    if simulator_sha256() != loaded_simulator_sha256():
        changed.append("simulator")
    return " and ".join(changed) or None


def write_returns(run_id: str, daily: pd.Series, root: Path | None = None) -> str:
    """Guarda las rentabilidades diarias de un run en el registro, de forma atómica.

    :returns: su ruta, relativa al registro.
    """
    not_from_a_test()
    root = root or location()
    rel = Path("returns") / f"{run_id}.parquet"
    (root / rel.parent).mkdir(parents=True, exist_ok=True)
    tmp = root / rel.parent / f".{run_id}.parquet.tmp"
    daily.rename("return").rename_axis("date").to_frame().to_parquet(tmp)
    tmp.rename(root / rel)
    return rel.as_posix()


def record_launch(
    cfg: RunConfig,
    run_id: str,
    sweep_id: str | None = None,
    source: Path | None = None,
    *,
    paper: dict | None = None,
) -> dict:
    """Apunta que se lanza un run, con la config tal como se pidió (antes de resolverla).

    Si es el primero de una familia nueva y su estrategia es idéntica a la de otra, avisa. Y si
    su catálogo no es el de verdad, sus supuestos no son los de por defecto o sus reglas de
    Hyperliquid no son las que rigen hoy, de lo que eso costará al congelar
    (`other_catalog_warning`, `other_assumptions_warning`, `other_rules_warning`).

    :param source: el archivo del que salió la config, si lo hay: `freeze` no acepta el
        config.json de un run, que ya trae los parámetros resueltos.
    :param paper: la marca de un papel (backtest/paper.py), que va tal cual en el evento como
        `paper`; sin ella, el evento no lleva esa clave.
    :raises RuntimeError: si el registro se perdió o le falta la cola (`read_checked`).
    :raises ValueError: si el nombre de la familia no vale (`check_family`), en una familia de
        demostración no es una de sus configs fijadas (`check_demo_launch`) o la tabla de reglas
        de Hyperliquid no vale (`hl_rules.current`); no apunta nada.
    """
    check_family(cfg.family)
    if cfg.family in DEMO_FAMILIES:
        check_demo_launch(cfg, sweep_id, source)
    root = location()
    registry = read_checked(root)
    # Antes de apuntar nada (revisor de la tanda B, m-1): con una tabla de reglas que no vale
    # ningún run arranca, tampoco el de una config guardada, que trae sus cinco valores y no la
    # necesita para simular. Leída después de apuntar, dejaba un lanzamiento sin resultado ni
    # error, que contaba como prueba en curso hasta repetirlo.
    table = hl_rules.rows()
    today = hl_rules.current(table=table)
    try:
        strategy_hash = loaded_strategy_sha256(cfg.strategy.path)
    except (ModuleNotFoundError, ValueError):
        strategy_hash = None  # el run fallará al cargarla y quedará el error
    requested = cfg.to_dict()
    # La config guarda el texto, relativo al directorio de trabajo.
    catalog = str(Path(cfg.data.catalog).resolve())
    line = append(
        {
            "event": "launch",
            "run_id": run_id,
            "family": cfg.family,
            "name": cfg.name,
            "requested_sha256": requested_sha256(requested),
            "config": requested,
            "strategy_sha256": strategy_hash,
            "sweep_id": sweep_id,
            "source": str(source) if source else None,
            "catalog_path": catalog,
            "git": store.git_state(),
            "checkout": str(store.REPO),
            **({"paper": paper} if paper is not None else {}),
        },
        root,
    )
    # La lectura de antes de apuntar, más esta línea: una sola lectura del registro por run.
    launches = [*(e for e in registry.events if e["event"] == "launch"), line]
    changes = assumption_changes(requested)
    # En un barrido, una vez: todas sus combinaciones llevan el mismo catálogo y los mismos
    # supuestos. Y en una familia de demostración no hay nada que congelar.
    swept = sweep_id is not None and any(e["sweep_id"] == sweep_id for e in launches[:-1])
    if cfg.family not in DEMO_FAMILIES and not swept:
        real = real_catalog()
        if catalog != real:
            print(other_catalog_warning(cfg, catalog, real), file=sys.stderr)
        if changes:
            print(other_assumptions_warning(cfg, changes), file=sys.stderr)
        found = config_rules(requested)
        if said := told_rules(found, today):
            standing = hl_rules.standing(found, today, table)
            print(other_rules_warning(cfg, said, standing), file=sys.stderr)
    if next(e for e in launches if e["family"] == cfg.family)["run_id"] == run_id:
        clone = clone_of(cfg.family, launches)
        if clone:
            print(
                f"warning: new family {cfg.family!r} starts with the same strategy code as "
                f"family {clone!r}: its trials count from zero",
                file=sys.stderr,
            )
    return line


def other_assumptions_warning(cfg: RunConfig, changes: list[str]) -> str:
    """Escribe el aviso de un lanzamiento con otros supuestos que los de por defecto.

    Mientras su resultado sea el que cuenta de su prueba, `freeze` no congela nada en su familia
    (`family_assumptions`), y repetirlo con los de por defecto solo lo sustituye si sale la misma
    prueba. Decirlo al lanzar da tiempo a fijar `start` y `end`: con el rango abierto y el
    catálogo crecido, la repetición sería otra prueba y esta seguiría contando.

    :param changes: los supuestos que no son los de por defecto (`assumption_changes`).
    """
    return (
        f"warning: other assumptions than the defaults ({'; '.join(changes)}): while this result "
        f"counts, family {cfg.family!r} cannot be frozen. It is cleared by running it again with "
        "the defaults as the same trial: the same days, strategy code and resolved parameters."
        f"{open_window_advice(cfg)}"
    )


def other_rules_warning(cfg: RunConfig, changes: list[str], standing: str) -> str:
    """Escribe el aviso de un lanzamiento con otras reglas de Hyperliquid que las de hoy.

    Un `[rules]` escrito a mano, o el config.json de un run de antes de un cambio. Ese resultado
    no se congela (la candidata, siempre con las de hoy; Cayi, Cand-1 = a). Y a su familia le
    cuesta según cómo sean (Fam-1 = b): más baratas que las de hoy o de ninguna fila de la tabla,
    no congela nada mientras cuente; iguales o más duras, y de una fila, cuenta para el listón.

    :param changes: en qué se apartan de las de hoy (`told_rules`).
    :param standing: cómo cuentan frente a las de hoy (`hl_rules.standing`).
    """
    if standing in (hl_rules.CHEAPER, hl_rules.UNLISTED):
        how = (
            "they are cheaper than today's"
            if standing == hl_rules.CHEAPER
            else "they are no row of hl_rules.toml (written by hand?)"
        )
        cost = (
            f"{how}, so while this result counts, family {cfg.family!r} cannot be frozen. It is "
            "cleared by running it again with today's rules"
        )
    else:
        cost = (
            f"they are harder than today's, so this result can set the bar of family "
            f"{cfg.family!r}, but it cannot be frozen itself. To freeze it, run it again with "
            "today's rules"
        )
    return (
        f"warning: other Hyperliquid rules than today's ({'; '.join(changes)}): {cost} as the "
        "same trial: the same days, strategy code and resolved parameters."
        f"{open_window_advice(cfg)}"
    )


def other_catalog_warning(cfg: RunConfig, used: str, real: str) -> str:
    """Escribe el aviso de un lanzamiento sobre un catálogo que no es el de verdad.

    Mientras su resultado sea el que cuenta de su prueba, `freeze` no congela nada en su familia
    (`freeze.family_catalog`), y repetirlo sobre el de verdad solo lo sustituye si sale la misma
    prueba: con otro código o, en un grid, con otro rango resuelto (sale de los días previos a
    `start`, que en este catálogo pueden no ser los del de verdad), este resultado cuenta para
    siempre. Decirlo al lanzar casi siempre evita llegar a ese bloqueo.

    :param used: la ruta resuelta del catálogo del lanzamiento (su `catalog_path`).
    :param real: la del catálogo de verdad (`real_catalog`).
    """
    return (
        f"warning: this run is on the catalog {used!r}, not on the real one ({real!r}): while "
        f"this result counts, family {cfg.family!r} cannot be frozen. It is cleared by running "
        "it again on the real catalog as the same trial: the same days, strategy code and "
        "resolved parameters (a grid resolves its range from the days before data.start, so "
        "those must be the same in both catalogs). Otherwise this result counts for good."
        f"{open_window_advice(cfg)}"
    )


def open_window_advice(cfg: RunConfig) -> str:
    """Dice qué fijar al repetir un run cuya config deja `start` o `end` abiertos, o nada.

    Con el rango abierto y el catálogo crecido, la repetición correría otros días: sería otra
    prueba y el resultado que se quería sustituir seguiría contando.
    """
    if cfg.data.start is not None and cfg.data.end is not None:
        return ""
    return (
        " This config leaves data.start or data.end open: in that rerun, set data.end to where "
        "this run ends (the window of its result), and data.start if it is open, or a catalog "
        "that has grown makes it a new trial and this result keeps counting."
    )


def check_family(name: str) -> None:
    """Comprueba que `name` vale como nombre de familia: minúsculas, cifras, '.', '_' y '-'.

    Un nombre casi igual a otro (una mayúscula, un espacio al final) abriría sin querer una
    familia nueva, con su M a cero, o pasaría por una de demostración sin serlo (FAMILY).

    :raises ValueError: si no.
    """
    if not FAMILY.fullmatch(name):
        raise ValueError(
            f"family {name!r}: a family name is lowercase letters, digits, '.', '_' and '-', "
            "starting with a letter or a digit (a look-alike name would start another family, "
            "with its own count of trials)"
        )


def check_demo_launch(cfg: RunConfig, sweep_id: str | None, source: Path | None) -> None:
    """Comprueba que lo que se lanza en una familia de demostración es una de sus configs fijadas.

    El archivo de `source`, byte a byte, tiene que ser uno de DEMO_CONFIGS, y `cfg`, la config que
    ese archivo da: ni un barrido, ni un archivo retocado o sin commitear, ni una config cambiada
    en memoria. Repetir una de la lista sí se puede.

    :raises ValueError: si no.
    """
    rule = (
        f"in the demonstration family {cfg.family!r} only the configs of configs/demo/ are "
        "launched, as they are in git (trials.DEMO_CONFIGS)"
    )
    if sweep_id is not None:
        raise ValueError(f"{rule}: no sweeps")
    if source is None:
        raise ValueError(f"{rule}: launch one of them from its file")
    try:
        content = Path(source).read_bytes()
    except OSError as exc:
        raise ValueError(f"{rule}: {source} cannot be read ({type(exc).__name__})") from exc
    if hashlib.sha256(content).hexdigest() not in DEMO_CONFIGS.values():
        raise ValueError(f"{rule}: {source} is not one of them, or it was edited")
    if from_dict(tomllib.loads(content.decode())).to_dict() != cfg.to_dict():
        raise ValueError(f"{rule}: what is launched is not the config of {source}")


def read_checked(root: Path) -> Registry:
    """Lee el registro antes de apuntar en él un run o un barrido, y falla si no está entero.

    Uno vacío con rastros de pruebas se perdió (`not_lost`); uno con rentabilidades sin su
    lanzamiento perdió la cola (`orphan_returns`).

    :raises RuntimeError: si es así.
    """
    registry = read(root)
    if not registry.events:
        not_lost(root)
    reason = orphan_returns(registry, root)
    if reason:
        raise RuntimeError(reason)
    return registry


def orphan_returns(registry: Registry, root: Path) -> str | None:
    """Busca rentabilidades de un run que el registro no lanzó: le falta la cola.

    Un registro truncado, o restaurado de una copia vieja, pierde las líneas de sus últimas
    pruebas, pero sus `returns/` siguen ahí. Basta mirar el lanzamiento: se apunta antes de
    correr el run, y sus rentabilidades después, así que un corte a mitad (las rentabilidades
    escritas y el resultado no) no lo dispara. Perder solo el resultado no baja M: una prueba
    lanzada sin resultado suma al congelar.

    :param root: el directorio del registro, para el mensaje.
    :returns: el motivo para negarse, o None si cada una tiene su lanzamiento.
    """
    launched = {e["run_id"] for e in registry.events if e["event"] == "launch"}
    orphans = sorted(registry.returns - launched)
    if not orphans:
        return None
    more = f" and {len(orphans) - 1} more" if len(orphans) > 1 else ""
    return (
        f"{root / 'returns' / orphans[0]}.parquet{more} has no launch in {root / LOG}: the "
        "registry lost its tail (truncated or restored from an older copy). Those are trials it "
        'lost: add their lines back from the copy set aside (docs/backtest.md, "Restaurar desde '
        'la foto", step 1). Only if they are lost for good, ask Cayi before moving those returns '
        "aside, because M drops"
    )


def missing_returns(registry: Registry, root: Path) -> str | None:
    """Busca rentabilidades que el juicio lee y no están en `returns/`.

    Las del último resultado `ok` o `liquidated` de cada prueba (N^, y la candidata de `freeze`)
    y todas las de las familias de demostración, también las de resultados ya sustituidos: con
    ellas reconoce `freeze.elsewhere` la copia de una demo por sus rentabilidades. Sin una, esa
    copia se congelaría: se niega (Dk-3, decidido por Cayi el 2026-12-04). No mira las de
    resultados sustituidos fuera de las demos: nada las lee, y nada se anula, así que perder una
    bloquearía para siempre.

    :param root: el directorio del registro, para el mensaje.
    :returns: el motivo para negarse, o None si están todas.
    """
    launches = {e["run_id"]: e["family"] for e in registry.events if e["event"] == "launch"}
    latest: dict[tuple[str, str], dict] = {}
    demos = []
    for e in registry.events:
        if e["event"] != "result" or e["run_id"] not in launches or e["status"] not in COUNTED:
            continue
        latest[(launches[e["run_id"]], e["trial_key"])] = e
        if launches[e["run_id"]] in DEMO_FAMILIES:
            demos.append(e)
    missing = sorted(
        {
            e["run_id"]
            for e in [*latest.values(), *demos]
            if not e.get("returns") or e["run_id"] not in registry.returns
        }
    )
    if not missing:
        return None
    more = f" and {len(missing) - 1} more" if len(missing) > 1 else ""
    return (
        f"{root / 'returns' / missing[0]}.parquet{more} is missing, and the judgement reads it "
        "(N^, and the daily returns of a demo, to recognise a copy of it): "
        "restore it from the last snapshot, whose `registro` branch keeps returns/ "
        '(docs/backtest.md, "Restaurar desde la foto"), or, if no snapshot has it, run that '
        "trial again. If it is a demo's, ask Cayi first"
    )


def clone_of(family: str, launches: list[dict]) -> str | None:
    """Dice de qué familia anterior es copia `family`, si arrancó con la misma estrategia.

    Mira el código de su primer lanzamiento (`strategy_sha256`): copiar una estrategia a una
    familia nueva pondría a cero su contador de pruebas. Las de demostración (`DEMO_FAMILIES`) no
    cuentan, ni como copia ni como origen: no se congelan, y la primera familia de verdad que
    lanzara una estrategia tras una demo parecería copia suya.

    :param launches: los lanzamientos del registro, en orden.
    """
    if family in DEMO_FAMILIES:
        return None
    first = next((i for i, e in enumerate(launches) if e["family"] == family), None)
    if first is None or launches[first]["strategy_sha256"] is None:
        return None
    code = launches[first]["strategy_sha256"]
    return next(
        (
            e["family"]
            for e in launches[:first]
            if e["strategy_sha256"] == code and e["family"] not in DEMO_FAMILIES
        ),
        None,
    )


# Las fases en que puede fallar un run (runner.run). Solo un fallo al preparar (la config o los
# datos) no esconde un resultado; uno sin fase, de antes de apuntarla, cuenta como de simulación.
PREPARE = "prepare"


def window(data: Data) -> dict[str, str | None]:
    """Devuelve la ventana real de un run: `start` y `end` de sus datos ya resueltos.

    Los fija el runner al preparar, con las barras que hay (la primera, y la última más su
    intervalo), pida lo que pida la config: son los días que corrió de verdad.
    """
    return {"start": data.start, "end": data.end}


def record_failure(
    run_id: str,
    status: str,
    exc: BaseException,
    phase: str,
    key: str | None = None,
    ran: Data | None = None,
) -> dict:
    """Apunta un run que no dio resultado: `error` o `aborted`, con el tipo y el mensaje.

    :param phase: dónde falló: `prepare` (config o datos), `simulate` o `save`
        (`record_result` apunta los suyos con `record`).
    :param key: la `trial_key` del run, si se llegó a saber (desde `simulate`): con ella, freeze
        sabe si el fallo se repitió con resultado.
    :param ran: sus datos con el rango ya fijado (`Prepared.used`), si llegó a prepararse: los
        días que corrió (`window`; Cayi, Err-w1).
    """
    error = f"{type(exc).__name__}: {exc}"
    return append(
        {
            "event": "result",
            "run_id": run_id,
            "status": status,
            "error": error,
            "phase": phase,
            "trial_key": key,
            "window": window(ran) if ran else None,
        }
    )


def unrepeated_failures(registry: Registry, catalog: Path | None = None) -> dict[str, list[str]]:
    """Busca, por familia, los runs que fallaron sin ser de preparación y no quedaron repetidos.

    Un error al simular (o al guardar, o sin fase, de antes de apuntarla) no da resultado, y no
    cuenta en M: si fuera el peor run de la familia, el listón saldría más bajo.
    Queda repetido con un resultado posterior de la misma familia (la del lanzamiento de cada uno:
    M se cuenta por familia) que lo repita (`repeats`): sobre el catálogo del fallo o el de
    verdad, la misma prueba, o la misma config pedida sobre los mismos días con el código de la
    estrategia que sea. Así, arreglar un bug de la estrategia y relanzar la config desbloquea, y
    la arreglada cuenta en M como prueba nueva.

    :param catalog: el catálogo de verdad; por defecto, el del worktree principal
        (`real_catalog`; los tests dan otro).
    :returns: los run_id de esos fallos, por la familia de su lanzamiento.
    """
    launches = {e["run_id"]: e for e in registry.events if e["event"] == "launch"}
    found: dict[str, list[str]] = {}
    results = [e for e in registry.events if e["event"] == "result" and e["run_id"] in launches]
    real = None
    for i, e in enumerate(results):
        if e["status"] != "error" or e.get("phase") == PREPARE:
            continue
        if real is None:  # solo si hay algún fallo que mirar: preguntarlo es llamar a git
            real = str(catalog.resolve()) if catalog else real_catalog()
        launch = launches[e["run_id"]]
        # Un segundo resultado del mismo run no es un relanzamiento: no se repite a sí mismo.
        later = [
            (r, launches[r["run_id"]])
            for r in results[i + 1 :]
            if r["run_id"] != e["run_id"] and launches[r["run_id"]]["family"] == launch["family"]
        ]
        if not any(repeats(e, launch, r, again, real) for r, again in later):
            found.setdefault(launch["family"], []).append(e["run_id"])
    return found


def real_catalog(repo: Path = store.REPO) -> str:
    """Devuelve la ruta resuelta del catálogo de verdad: `data/catalog` del worktree principal.

    El mismo que `freeze` exige a la prueba que congela.
    """
    return str((store.main_worktree(repo) / Data.catalog).resolve())


def repeats(failure: dict, launch: dict, later: dict, again: dict, real: str) -> bool:
    """Dice si un resultado posterior de la misma familia repite un fallo.

    Antes de nada, los datos: el catálogo del posterior (`catalog_path`, la ruta
    resuelta) tiene que ser el del fallo o el de verdad. Si no, un resultado sobre datos de prueba
    daría por repetido un fallo sobre los de verdad. Es la ruta, no el contenido: una reingesta en
    el sitio no lo impide. Después, una de tres vías:
    - un resultado de la misma prueba (`trial_key`);
    - un resultado de la misma config pedida sobre los mismos días (`same_request`), con el
      código de la estrategia y los parámetros resueltos que sean (Err-x-a, Err-w1);
    - solo para un fallo sin fase, de antes de apuntarla: que esa config vuelva a fallar al
      preparar con el mismo error. Era de preparación.

    :param launch: el lanzamiento del fallo.
    :param again: el del resultado posterior.
    :param real: la ruta resuelta del catálogo de verdad (`real_catalog`).
    """
    used = again.get("catalog_path")
    if used is None or used not in (launch.get("catalog_path"), real):
        return False
    key = failure.get("trial_key")
    if later["status"] in COUNTED:
        return (key is not None and later.get("trial_key") == key) or same_request(
            failure, launch, later, again
        )
    # Sin fase ni trial_key, de antes de Err-2: si hoy falla al preparar igual, ya era de ahí. Con
    # otro texto podría ser otra causa de hoy (sin catálogo, datos movidos), no la de entonces. Un
    # Ctrl-C al preparar no prueba nada, y sin texto no hay con qué comparar.
    return (
        "phase" not in failure
        and later["status"] == "error"
        and later.get("phase") == PREPARE
        and bool(failure.get("error"))
        and later.get("error") == failure.get("error")
        and same_request(failure, launch, later, again)
    )


def same_request(failure: dict, launch: dict, later: dict, again: dict) -> bool:
    """Dice si un resultado posterior es de la misma config pedida y los mismos días que un fallo.

    Los días son los que corrió cada uno (`window`), no los pedidos: el runner ajusta la ventana a
    las barras que hay, así que la misma config pedida corre más días si el catálogo creció. Por
    eso `start` y `end` pedidos no se miran (Cayi, Err-w1, c con c2): una config abierta que
    falló se repite pidiéndole los días del fallo.

    Un fallo sin su ventana apuntada (los que apuntó un checkout anterior a Err-w1, también un
    worktree sin rebasar) sigue con la regla de entonces: la misma config pedida, `start` y `end`
    incluidos, y los dos pedidos. Sin uno, la ventana sale de lo que haya en el catálogo al
    lanzar, y no hay con qué saber que es la misma. Y un resultado sin la suya no repite por
    aquí un fallo que sí la trae.
    """
    ran = failure.get("window")
    if ran is None:
        data = (launch.get("config") or {}).get("data") or {}
        return (
            data.get("start") is not None
            and data.get("end") is not None
            and same_config(launch, again, window=True)
        )
    return later.get("window") == ran and same_config(launch, again, window=False)


def same_config(launch: dict, again: dict, *, window: bool) -> bool:
    """Dice si dos lanzamientos piden la misma config, con `start` y `end` o sin mirarlos.

    Compara las dos pasadas por `config.from_dict`, que pone a los campos que falten su valor por
    defecto: con el `requested_sha256` apuntado, un campo nuevo en config.py dejaría sin poder
    repetirse todos los fallos anteriores a él (Mejora Continua, run 30). Si alguna no se puede
    leer así (una clave que ya no existe, un valor que hoy no vale), vale la comparación de
    antes: el mismo `requested_sha256`, que lleva `start`, `end` y el texto de `data.catalog`.

    El texto de `data.catalog` no se mira nunca: es dónde están los datos, no qué se pide, y
    `repeats` ya compara el catálogo por su ruta resuelta (`catalog_path`). Si contara, un fallo
    sobre un catálogo de juguete con ruta absoluta no podría repetirse sobre el de verdad. Las
    reglas de Hyperliquid (`rules`) tampoco: son las del día de cada lanzamiento, y un fallo de
    antes de una fila nueva no podría repetirse después. Un resultado con reglas más baratas que
    las de hoy ya deja sin congelar a su familia él solo (`freeze`).

    :param window: si `start` y `end` pedidos cuentan.
    """
    try:
        asked = [from_dict(e["config"]).to_dict() for e in (launch, again)]
    except (KeyError, TypeError, ValueError, AttributeError):
        requested = launch.get("requested_sha256")
        return requested is not None and again.get("requested_sha256") == requested
    ignored = {"catalog"} if window else {"catalog", "start", "end"}
    for config in asked:
        config["data"] = {k: v for k, v in config["data"].items() if k not in ignored}
        del config["rules"]
    return canonical(asked[0]) == canonical(asked[1])


def tried(config: dict, *, account: bool = True) -> str:
    """Escribe qué prueba una config pedida, sin el código de la estrategia, en JSON canónico.

    Lo que entra en la `trial_key`, pero tal como se pidió: la estrategia (ruta y parámetros sin
    resolver), el instrumento, el intervalo, `start` y `end` y la cuenta. Sin el hash del código,
    sin el nombre ni la familia, y sin los supuestos ni el catálogo. Así se reconoce la misma
    config en dos lanzamientos aunque la estrategia se haya editado entre uno y otro, que es
    cuando sus `trial_key` dejan de coincidir (`freeze.elsewhere`).

    Pasada por `config.from_dict`, como en `same_config`, para que un campo nuevo de config.py no
    haga distintas dos configs iguales. `start` y `end`, como instantes (`instant`).

    Si ya no se lee así (una clave que dejó de existir sin apuntarse en `config.RETIRED`, un
    valor que hoy no vale), con lo que traiga y sin la cuenta: la de entonces puede no tener los
    campos de la de hoy, y con ella la copia de una demo dejaría de reconocerse sin aviso. Sin
    ella se reconoce de más, lo pesimista (revisor-b del paso del registro, m-5).

    :param config: la config de un lanzamiento del registro (`RunConfig.to_dict`).
    :param account: si entra la cuenta. Sin ella, para comparar con lo que da una config que ya
        no se lee (`freeze.elsewhere`).
    """
    try:
        asked = from_dict(config).to_dict()
    except (KeyError, TypeError, ValueError, AttributeError):
        asked, account = config, False
    strategy, data = asked.get("strategy") or {}, asked.get("data") or {}
    return canonical(
        {
            "strategy": {"path": strategy.get("path"), "params": strategy.get("params") or {}},
            "data": {"instrument": data.get("instrument"), "bar": data.get("bar"),
                     "start": instant(data.get("start")), "end": instant(data.get("end"))},
            "account": (asked.get("account") or {}) if account else None,
        }
    )  # fmt: skip


def instant(date: str | None) -> str | None:
    """Escribe una fecha de una config como instante UTC, igual que la lee el runner.

    "2024-11-01" y "2024-11-01T00:00:00+00:00" piden lo mismo. Si no se lee como fecha, tal cual.
    """
    if date is None:
        return None
    try:
        t = pd.Timestamp(date)
        return (t.tz_localize("UTC") if t.tz is None else t.tz_convert("UTC")).isoformat()
    except (TypeError, ValueError):
        return str(date)


def record_result(result: "Result", strategy_hash: str | None) -> dict:
    """Apunta el resultado de un run y guarda sus rentabilidades diarias.

    `ok` o `liquidated`; las rentabilidades son las de todo el rango (`metrics.trial_returns`). Si
    la estrategia o el simulador cambiaron en disco desde que el proceso los cargó, o no se sabe
    qué estrategia cargó, `error`: el resultado no sería de ningún código que se pueda congelar.

    :param strategy_hash: el de la estrategia al lanzar el run (el del evento `launch`).
    """
    cfg = result.config
    if strategy_hash is None:  # otro código la importó antes (loaded_strategy_sha256)
        error = "the strategy was imported before its hash was taken: run it in a new process"
    else:
        changed = code_changed(cfg.strategy.path, strategy_hash)
        error = f"code changed during the run: {changed}; run it again" if changed else None
    try:
        codeless = codeless_key_now(cfg, strategy_hash)
    except ValueError as exc:
        # Sin ella, `freeze.elsewhere` intenta derivarla, y si no puede, se niega (lo pesimista).
        print(f"warning: {result.run_id}: no key without the strategy code: {exc}", file=sys.stderr)
        codeless = None
    if error:
        print(f"warning: {result.run_id}: {error}", file=sys.stderr)
        # Simuló, pero el resultado no es de un código conocido: no es un fallo al preparar.
        key = trial_key(cfg, strategy_hash) if strategy_hash is not None else None
        return append(
            {"event": "result", "run_id": result.run_id, "status": "error", "error": error,
             "phase": "record", "trial_key": key, "codeless_key": codeless,
             "window": window(cfg.data)}
        )  # fmt: skip
    curve = result.equity.set_index(pd.to_datetime(result.equity.ts, utc=True)).equity
    assert cfg.data.end is not None  # el runner lo fija a las barras usadas
    last_bar = pd.Timestamp(cfg.data.end) - INTERVALS[cfg.data.bar].delta
    daily = metrics.trial_returns(curve, cfg.account.capital, last_bar)
    m = selection.daily_moments(daily)
    assert strategy_hash is not None  # si no, se habría apuntado el error
    return append(
        {
            "event": "result",
            "run_id": result.run_id,
            "status": "liquidated" if result.liquidation else "ok",
            "error": None,
            "trial_key": trial_key(cfg, strategy_hash),
            # La misma sin el código: reconoce la copia de una demo (`freeze.elsewhere`).
            "codeless_key": codeless,
            "window": window(cfg.data),  # los días que corrió: el rango ya resuelto
            "strategy_sha256": strategy_hash,
            "resolved_sha256": digest(cfg.to_dict()),
            "data_read_sha256": result.data_read_sha256,
            "assumptions_sha256": digest(assumptions(cfg.to_dict())),
            # La fila entera de la tabla con cuyas reglas se simuló, o sus valores sin fecha.
            "rules": rules_row(cfg, result.started),
            "simulator_sha256": loaded_simulator_sha256(),
            "sr": m.sr if m else None,
            "sharpe": m.sr * math.sqrt(metrics.DAYS_PER_YEAR) if m else None,
            "t": len(daily),
            "skew": m.skew if m else None,
            "kurtosis": m.kurtosis if m else None,
            "psr": selection.psr(m.sr, m.t, m.skew, m.kurtosis) if m else None,
            "total_return": float(curve.iloc[-1]) / cfg.account.capital - 1,
            "max_drawdown": metrics.max_drawdown(curve, cfg.account.capital),
            # Las límites atravesadas sin llenar: con alguna, o sin la cifra, no se congela.
            "limits_skipped": result.extra_metrics.get("limits_skipped"),
            # Las veces que se le rechazaron órdenes por margen: lo mismo (M19-5).
            "orders_margin_rejected": result.extra_metrics.get("orders_margin_rejected"),
            # Las límites canceladas por margen al llenarse: lo mismo.
            "orders_margin_canceled": result.extra_metrics.get("orders_margin_canceled"),
            # Los stops que envió, y cuántos al ver un fill de dentro de una vela: con alguno, o sin
            # la cifra, tampoco. Un run sin stops no lleva ninguna de las dos.
            **stops_sent(result),
            # Las vueltas en isolated de un solo fill y lo que les cambiaría la otra regla: `freeze`
            # avisa (`turns_warnings`). Un run sin ninguna no lleva nada.
            **{k: v for k, v in result.extra_metrics.items() if k.startswith("isolated_turns")},
            # Por qué se paró la estrategia, si se paró: por un problema, tampoco (freeze.stopped).
            "stop_reason": stop_reason(result.extra_metrics),
            "returns": write_returns(result.run_id, daily),
        }
    )


def rules_row(cfg: RunConfig, started: pd.Timestamp) -> dict:
    """Devuelve la fila de la tabla con cuyas reglas se simuló un run, para su resultado.

    La que regía el día en que se lanzó con los valores de su config (`hl_rules.described`), con
    su `since`, su `source` y su `measured`; si no son los de ninguna fila, o la tabla ya no se
    lee, los valores con esos tres a None.
    """
    found = dataclasses.asdict(cfg.rules)
    try:
        return hl_rules.described(found, started.tz_convert("UTC").date())
    except ValueError as exc:
        print(f"warning: the Hyperliquid rules table cannot be read: {exc}", file=sys.stderr)
        return {"since": None, "source": None, "measured": None, **found}


def stops_sent(result: "Result") -> dict:
    """Devuelve los stops que envió un run, para su resultado; nada, si no envió ninguno.

    `stops_sent` sale de sus órdenes y `stops_sent_on_fills`, del simulador (`stops.Tally`), None si
    no la da: por separado, un run con stops no pasa por uno sin ellos si le falta la cifra
    (`freeze.stops_on_fills`). Y si hay alguno, por qué cuenta el primero
    (`first_stop_sent_on_fill`). Con las posiciones que acabaron sin el stop que no se les aceptó,
    igual (`freeze.positions_without_stop`).
    """
    orders = result.tables.get("orders")
    sent = 0 if orders is None or orders.empty else int(orders.type.str.contains("STOP").sum())
    measured = result.extra_metrics
    answered = measured.get("stops_sent_on_fills")
    if not sent and answered is None:
        return {}
    firsts = ("first_stop_sent_on_fill", "first_position_without_its_stop")
    return {
        "stops_sent": sent,
        "stops_sent_on_fills": answered,
        "positions_without_their_stop": measured.get("positions_without_their_stop"),
        **{k: measured[k] for k in firsts if k in measured},
    }


def stop_reason(extra: dict) -> str | None:
    """Devuelve por qué se paró la estrategia de un run, de sus métricas; None si no se paró.

    El código del motivo y, tras ": ", su detalle (`metric_help.STOP_REASONS`), tal como lo da la
    estrategia en una de STOP_REASON_METRICS.
    """
    return next((extra[k] for k in STOP_REASON_METRICS if extra.get(k)), None)
