"""El bot de papel: una config del repo "en directo", con dinero ficticio y nuestro simulador.

    python -m cayiforge.backtest paper start <toml> [--days N]
    python -m cayiforge.backtest paper <id>      # una pasada: lo vuelve a simular desde start
    python -m cayiforge.backtest paper --all     # una pasada de cada papel vivo, una detrás de otra
    python -m cayiforge.backtest paper stop <id> --reason "<motivo>"

Cayi, P-1 = a: su estrategia sobre los precios reales de Hyperliquid según llegan al catálogo, con
el simulador de los backtests (sin el sandbox de Nautilus ni ningún simulador paralelo). Un papel
es una prueba apuntada: un `launch` en el registro de pruebas con la marca `paper`, de la familia
de su config, con `start` en el cierre de la primera barra que abre después de lanzarlo (nunca mira
al pasado) y `end` a `days` días (Pap-3 = a). Cuenta en la M de su familia y de todo BTC perp desde
que se lanza, aunque no llegue a ninguna pasada, y nunca en V ni en N^ (Cayi, Pap-2 = b;
`judge.Family.papers`); nunca se congela, y no tiene ningún `result` (Pf-2 = a). Se para a mano
(`stop`) o acaba solo en su `end`.

Cada pasada (`update`) lo vuelve a simular desde `start` hasta la última barra que haya en el
catálogo, en el modo de incubación y sin apuntar ninguna prueba, y lo guarda en una carpeta nueva
que no se vuelve a tocar. No guarda estado propio: si se borra `paper/`, la siguiente pasada lo
rehace con lo que hay en el catálogo.

No es evidencia de rendimiento: eso es la incubación. Lo dicen la línea de comandos y
`status.json` (`NOT_EVIDENCE`).

Vive en `paper/<id>/`, junto al registro de pruebas (en el worktree principal, fuera de git):

- `status.json`: cómo va, ya derivado para el panel (su forma, en docs/backtest.md, "Papel");
- `passes/<pasada>/`: la vista de un run (`store.save`) de cada pasada, con el nombre del cierre
  de su última barra; se guardan las `KEPT` últimas;
- `passes.jsonl`: una línea por pasada, con lo que comprueba la siguiente (`against`);
- `reads/<pasada>.parquet`: la huella de cada vela y pago que pudo leer (`digests`), para contar
  las revisadas;
- `moved/<pasada>/`: la pasada que movió el pasado, si la hubo.

"El pasado no se mueve" (Mejora Continua, run 48, §4): cada pasada apunta dos sha256, el de lo que
pudo leer del catálogo hasta su corte (`data_sha256`) y el de sus fills y su curva antes de su
última barra (`result_sha256`), y la siguiente los rehace sobre ese corte. Con el mismo código, los
mismos datos y otro pasado, es un fallo del motor (un look-ahead): el papel muere (`past_moved`).
La siguiente compara además la foto del motor en el corte (Cayi, Pap-6 = b; `photo_of`,
`photo_at`): caza un look-ahead de una barra solo si su efecto cae en la barra de un corte; si cae
en otra, las dos pasadas lo llevan igual y no se ve, y llenar con el cierre de la misma barra no lo
ve ninguna comparación entre pasadas (docs/backtest.md, "Lo que no cubre"). Con otros datos, lo
avisa (`data revised: N candles`); con otro código, no compara y lo dice.

Fuera del hash del simulador (simulator.SIMULATOR): relanza la config con el runner, que sí está
dentro, y no mueve el resultado de ningún backtest.
"""

import contextlib
import dataclasses
import fcntl
import hashlib
import io
import json
import math
import multiprocessing
import os
import platform
import shutil
import sys
import traceback
import warnings
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from cayiforge.backtest import (
    band,
    chain,
    config,
    freeze,
    grid_pnl,
    hl_rules,
    incubate,
    margin,
    metrics,
    runner,
    store,
    trials,
)
from cayiforge.backtest.config import RunConfig
from cayiforge.data.bars import INTERVALS, bar_type

NOT_EVIDENCE = "PAPER · fictitious money · not evidence: the incubation is"
NOW = "CAYIFORGE_PAPER_NOW"  # solo en los tests: la hora que lee `clock`, también en los hijos
# Solo en los tests: los MiB disponibles que lee `memory_rooms`, también en los hijos.
MEMORY = "CAYIFORGE_PAPER_AVAILABLE_MIB"
FOLDER = "paper"  # junto al registro de pruebas: en el común, en el worktree principal
STATUS = "status.json"
INSTRUMENT = "BTC-USD-PERP.HYPERLIQUID"  # el papel corre siempre sobre lo grabado de Hyperliquid
EXECUTION_BAR = "1m"
# Pap-3 = a: `days` fijo al lanzar. Tope por la CPU de cada pasada, que vuelve a simular
# desde `start` (medida en docs/backtest.md, "Papel").
DEFAULT_DAYS, MAX_DAYS = 30, 182
# Estados de un papel (`status.json`).
WAITING, RUNNING, STOPPED, FINISHED, DEAD = "waiting", "running", "stopped", "finished", "dead"
STOP = "paper_stop"  # el evento con que se para, en el registro de pruebas
# Los motivos de un `paper_stop`: a mano, o porque el papel murió (sin más pasadas).
BY_HAND, STRATEGY_CHANGED, PAST_MOVED = "by_hand", "strategy_changed", "past_moved"
DEAD_REASONS = (STRATEGY_CHANGED, PAST_MOVED)
PASSES = "passes"  # una carpeta por pasada, con la vista de un run (`store.save`)
PASSES_LOG = "passes.jsonl"  # una línea por pasada escrita
# Con lo que `append_pass` cierra una última línea cortada (un corte de luz) antes de escribir
# detrás: ninguna línea JSON acaba así.
CUT = b" (cut)\n"
PASS_NAME = "%Y%m%d-%H%M%S"  # el nombre de una pasada: el cierre de su última barra, en UTC
# Las cantidades y los precios de las órdenes de la foto (BTC en 5 decimales, precios en 1): la
# foto reconstruida resta fills en coma flotante (`photo_at`).
PHOTO_DECIMALS = 8
READS = "reads"  # por pasada, la huella de cada fila que pudo leer (`digests`)
MOVED = "moved"  # la pasada que movió el pasado, aparte (no se rota)
# FNV-1a de 64 bits sobre palabras de 8 bytes, con la mezcla final de splitmix64: la huella de
# una fila. No es criptográfica, ni hace falta: cuenta las velas revisadas, y una revisada que
# diera la misma huella tiene una probabilidad de 2⁻⁶⁴. El sha256 que compara la guarda va sobre
# ellas (`data_sha256`).
SEED, PRIME = np.uint64(0xCBF29CE484222325), np.uint64(0x100000001B3)
BATCH_ROWS = 50_000  # como mucho, las filas que `series_digests` tiene en memoria a la vez
LOCK = ".lock"
FINAL = "final"  # en `passes.jsonl`, la línea que marca final una pasada ya escrita (`mark`)
# La memoria mínima para empezar una pasada (Añadido 2 del coordinador), en MiB. Medido el
# 2026-12-26 con la peor (182 días en 1m con 800 más de historia, datos revisados, otra guardada y
# 17.500 líneas en `passes.jsonl`; docs/backtest.md, "Papel"): su proceso llega a 1191, y ya lleva
# 369 cuando se mira.
# En la máquina (`MemAvailable`): lo que le falta, ~820, y ~580 para el resto (las alarmas en vivo
# y sshd).
MIN_AVAILABLE_MIB = 1400
# Bajo un techo de su cgroup: lo que le falta (1191 - 369, 822) y 100 de margen. El de su unidad es
# solo para ella; el de un padre (un slice) lo comparte con otras, y este mínimo no les guarda nada.
MIN_CGROUP_MIB = 930
# En `passes.jsonl`, la línea de una llamada que se negó por un cambio de la estrategia (Pap-7 = b)
# y la de la primera que la encontró otra vez como en el lanzamiento.
STRATEGY_REFUSED, STRATEGY_RESTORED = "strategy_refused", "strategy_restored"
# Cuántas pasadas se guardan: con el bucle cada 15 min, una vista abierta aguanta unos 45 min
# antes de que su pasada se borre (perfil, 12-17).
KEPT = 3
# Con el bucle vivo, una pasada llega cada 15 min y los datos van 15-30 min por detrás
# (`crosscheck.SETTLE`); más viejos, se avisa (perfil: en ámbar).
OLD = pd.Timedelta(minutes=30)
# Lo que no forma parte de lo que un papel prueba: dos lanzamientos que solo difieren en esto
# son la misma config (`same_config`). La ventana la fija cada lanzamiento, y las reglas, el día.
NOT_THE_CONFIG = ("name", "family", "rules")


class Refused(ValueError):
    """Un papel se niega: dice por qué y, si lo hay, qué hacer."""


@dataclass(frozen=True)
class Started:
    """Lo que apuntó `start`: el id del papel, su evento `launch` y lo que dice."""

    paper_id: str
    launch: dict
    lines: list[str]


def clock() -> pd.Timestamp:
    """Devuelve la hora de ahora, en UTC: la de toda llamada que no la recibe.

    Un solo punto, que los tests fijan: la línea de comandos no pasa ninguna hora, y un papel de
    juguete lanzado a una hora fija caducaría con la del reloj. En este proceso, con un parche;
    en los hijos de `paper --all`, que leen cada uno la suya, con `NOW` en el entorno, que fuera
    de un test no se acepta (como `trials.ENV`).

    :raises RuntimeError: si `NOW` está puesta fuera de un test.
    """
    fixed = os.environ.get(NOW)
    if not fixed:
        return pd.Timestamp.now(tz="UTC")
    if not trials.in_a_test():
        raise RuntimeError(f"{NOW}={fixed} is set, and only the tests may fix the clock: unset it")
    return pd.Timestamp(fixed)


def location(root: Path | None = None) -> Path:
    """Devuelve dónde viven los papeles: `paper/`, junto al registro `root`.

    En el común, el del worktree principal; en un test, junto al registro desviado.
    """
    return (root or trials.location()).parent / FOLDER


def start_command(toml: Path, days: int) -> str:
    """El subcomando `paper start`: lo que dice, o `SystemExit` con el motivo si se niega."""
    try:
        return "\n".join(start(toml, days).lines)
    except Refused as exc:
        raise SystemExit(f"paper start refused: {exc}") from None


def start(
    toml: Path, days: int = DEFAULT_DAYS, now: pd.Timestamp | None = None, repo: Path | None = None
) -> Started:
    """Lanza un papel de la config `toml`: lo apunta en el registro y deja su `status.json`.

    Valida como `freeze`: una estrategia de `freeze.STRATEGIES` en git en este checkout, lanzada
    desde su TOML, el catálogo de verdad, los supuestos por defecto, las reglas de Hyperliquid de
    hoy y una familia que no es de demostración. Una config congelada no va a papel: su papel es
    su incubación. Fuerza el instrumento de Hyperliquid y la ejecución en 1m, y fija `start` (el
    cierre de la primera barra que abre después de `now`, como `timestamp.first_bar`) y `end`
    (`start` más `days`). Las reglas de Hyperliquid, las de hoy, quedan escritas en su config:
    son las de toda su vida. Se niega si la misma config ya corre en papel.

    Su estrategia se resuelve dos veces: con su `start`, donde al rango de un grid le falta la
    última barra previa (cierra después de lanzarlo), y con la ventana corrida a la última barra
    del catálogo, donde no le falta nada: si ni así se puede, se niega antes de apuntar nada
    (revisor del papel, M-3: si no, sumaría para siempre en la M de su familia). También si el
    catálogo ya tiene la barra que cierra en `start` (el reloj del PC, mal).

    :param now: la hora del lanzamiento (los tests la fijan); por defecto, la de ahora.
    :param repo: el checkout que lo lanza; por defecto, este. Solo el worktree principal.
    :raises Refused: si no se puede lanzar, sin apuntar nada.
    """
    repo = repo or store.REPO
    now = now or clock()
    only_main(repo)
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_DAYS:
        raise Refused(f"--days {days!r}: a whole number of days from 1 to {MAX_DAYS}")
    if toml.suffix != ".toml":
        raise Refused(
            f"{toml} is not a TOML: a paper is launched from its config, not from the config.json "
            "of a run (with its parameters already resolved)"
        )
    try:
        asked = config.load(toml)
    except (OSError, TypeError, ValueError) as exc:
        raise Refused(f"{toml} cannot be read as a config: {type(exc).__name__}: {exc}") from exc
    begin = first_close(now, asked.data.bar)
    cfg = forced(asked, begin, begin + pd.Timedelta(days=days))
    refuse(checks(cfg, repo))
    # Antes de importarla (`runner.validate`): si no, el hash de la estrategia que corre no se
    # sabría (`trials.loaded_strategy_sha256`).
    if trials.loaded_strategy_sha256(cfg.strategy.path) is None:
        raise Refused(
            f"the strategy {cfg.strategy.path} was imported before its hash was taken: launch it "
            "in a new process"
        )
    # Con el catálogo resuelto: el de la config es relativo al directorio de trabajo, y
    # `ParquetDataCatalog` es en Nautilus 1.231 un singleton por los argumentos de su constructor:
    # el primero con un texto relativo fija su ruta con el directorio de ese momento, y los
    # siguientes con el mismo texto lo reciben aunque el directorio haya cambiado (revisor del
    # cierre, m-c1). Lo que el registro apunta es `catalog_path`.
    here = dataclasses.replace(
        cfg, data=dataclasses.replace(cfg.data, catalog=str(Path(cfg.data.catalog).resolve()))
    )
    shifted = latest_start(here)
    told = validated(here, shifted)
    if frozen := frozen_twin(here, repo, shifted):
        raise Refused(
            f"it is the config of the frozen {frozen}: the paper of a frozen config is its "
            "incubation (python -m cayiforge.backtest incubate)"
        )
    paper_id = trials.new_id(cfg.name, now)
    if not trials.ID.fullmatch(paper_id):
        # Revisor del papel, m-3: el id es el nombre de su carpeta; con una barra, saldría de
        # `paper/`.
        raise Refused(
            f"name {cfg.name!r} makes the id {paper_id!r}, which is not one: letters, digits, "
            "'.', '_' and '-'"
        )
    root = trials.location()
    registry = trials.read(root)
    if registry.problems:
        raise Refused(f"{root / trials.LOG}: {'; '.join(registry.problems)}")
    if twin := running_twin(registry, here, now, shifted):
        raise Refused(f"the same config already runs in paper as {twin}: stop it first")
    mark = {"days": days, "simulator_sha256": trials.loaded_simulator_sha256()}
    try:
        launch = trials.record_launch(cfg, paper_id, None, toml, paper=mark)
    except (RuntimeError, ValueError) as exc:
        raise Refused(f"the trials registry refused the launch: {exc}") from exc
    folder = location(root) / paper_id
    folder.mkdir(parents=True)
    write_status(folder, waiting_status(launch, now))
    lines = said_at_start(launch, registry)
    return Started(paper_id, launch, [*lines, *(f"warning: {w}" for w in told)])


def only_main(repo: Path) -> None:
    """Se niega fuera del worktree principal: el papel sigue el código de ese checkout.

    Una pasada desde el worktree de un carril, con otra estrategia en disco, lo mataría
    (`strategy_changed`); una lanzada desde él, apuntaría un código que el principal no corre.

    :raises Refused: si `repo` no es el worktree principal.
    """
    main = store.main_worktree(repo)
    if main.resolve() != repo.resolve():
        raise Refused(f"papers run only in the main worktree ({main}), not in {repo}")


def first_close(now: pd.Timestamp, bar: str) -> pd.Timestamp:
    """Devuelve el cierre de la primera barra `bar` que abre después de `now`.

    Como `timestamp.first_bar` con un sello a `now`: la barra en curso abrió antes, y no entra.

    :raises Refused: si `bar` no es un intervalo conocido.
    """
    if bar not in INTERVALS:
        raise Refused(f"data.bar {bar!r} is not an interval of the catalog")
    delta = INTERVALS[bar].delta
    return now.tz_convert("UTC").floor(delta) + 2 * delta


def forced(cfg: RunConfig, begin: pd.Timestamp, end: pd.Timestamp) -> RunConfig:
    """Devuelve la config del papel: `cfg` sobre Hyperliquid, en 1m, de `begin` a `end`."""
    data = dataclasses.replace(
        cfg.data,
        instrument=INSTRUMENT,
        execution_bar=EXECUTION_BAR,
        start=begin.isoformat(),
        end=end.isoformat(),
    )
    return dataclasses.replace(cfg, data=data)


def checks(cfg: RunConfig, repo: Path) -> list[str]:
    """Comprueba lo que `freeze` exige a una prueba antes de lanzarla en papel; dice lo que falla.

    La familia (que valga y no sea de demostración), la estrategia (`freeze.strategy_now`), el
    catálogo de verdad, los supuestos del simulador por defecto y las reglas de Hyperliquid de
    hoy. Que no sea una config congelada se mira después, con la estrategia ya cargada
    (`frozen_twin`).
    """
    problems = []
    try:
        trials.check_family(cfg.family)
    except ValueError as exc:
        problems.append(str(exc))
    if cfg.family in trials.DEMO_FAMILIES:
        problems.append(
            f"family {cfg.family!r} is a demonstration family: its parameters were chosen by "
            "looking at the data, and a paper counts in its family"
        )
    if why := freeze.strategy_now(cfg.strategy.path).not_in_git:
        problems.append(why)
    used, real = str(Path(cfg.data.catalog).resolve()), trials.real_catalog(repo)
    if used != real:
        problems.append(f"the catalog {used!r} is not the real one ({real!r})")
    asked = cfg.to_dict()
    if changes := trials.assumption_changes(asked):
        problems.append(f"other assumptions than the defaults: {'; '.join(changes)}")
    if changes := trials.rule_changes(asked):
        problems.append(f"other Hyperliquid rules than today's: {'; '.join(changes)}")
    return problems


def refuse(problems: list[str]) -> None:
    """Se niega con todo lo que falla a la vez, si algo falla.

    :raises Refused: si `problems` no está vacía.
    """
    if problems:
        raise Refused("; ".join(problems))


def frozen_twin(cfg: RunConfig, repo: Path, shifted: pd.Timestamp) -> str | None:
    """Devuelve el id de la congelada de `repo` con la misma estrategia, intervalo y cuenta.

    La config pedida de una congelada (la de su TOML) frente a la del papel, las dos como las
    compara `normalized` (sobre Hyperliquid, desde `shifted`): si coinciden, es ella. None si
    ninguna.
    """
    ours = twin_fields(normalized(cfg.to_dict(), shifted, cfg.data.catalog))
    for path, frozen in freeze.frozen_files(repo):
        asked = (frozen or {}).get("config")
        if (
            not isinstance(asked, dict)
            or asked.get("strategy", {}).get("path") != cfg.strategy.path
        ):
            continue
        if twin_fields(normalized(asked, shifted, cfg.data.catalog)) == ours:
            return path.stem
    return None


def twin_fields(asked: dict) -> dict:
    """Lo que hace igual a una config congelada y a una en papel: estrategia, intervalo y cuenta."""
    data = asked.get("data") or {}
    return {
        "strategy": asked.get("strategy"),
        "bar": data.get("bar"),
        "account": asked.get("account"),
    }


def latest_start(cfg: RunConfig) -> pd.Timestamp:
    """Devuelve el `start` de la ventana corrida a la última barra de la estrategia del catálogo.

    La barra siguiente a esa: con él, al rango de un grid no le falta nada que ya pueda estar.

    :raises Refused: si el catálogo no tiene ninguna barra de la estrategia, o ya tiene la que
        cierra en el `start` del papel, que aún no puede haber cerrado: el reloj del PC va mal.
    """
    last = incubate.last_close(Path(cfg.data.catalog), cfg.data.instrument, cfg.data.bar)
    if last is None:
        raise Refused(
            f"no {cfg.data.bar} bar of {cfg.data.instrument} in the catalog: ingest it first "
            "(scripts/record-hyperliquid.sh)"
        )
    if last >= pd.Timestamp(str(cfg.data.start)):
        raise Refused(
            f"the catalog already has the {cfg.data.bar} bar that closes at its start, "
            f"{cfg.data.start} (its last closes at {last}): is the clock of this PC right?"
        )
    return last + INTERVALS[cfg.data.bar].delta


def validated(cfg: RunConfig, shifted: pd.Timestamp) -> list[str]:
    """Comprueba que la estrategia acepta sus parámetros (`runner.validate`), sin avisos de más.

    Con su `start`, lo que le falte de antes (la última barra previa de un grid, que cierra
    después de lanzarlo) no es un fallo; con la ventana corrida a `shifted`, sí: ahí ya no le
    falta nada que pueda llegar, y es donde la estrategia valida lo que depende de su rango (el
    mínimo de orden de un grid, sus niveles, su `stop_k`).

    :returns: lo que avisa la estrategia con la ventana corrida (la liquidación con un lado de la
        rejilla lleno antes de su stop), para decirlo al lanzar.
    :raises Refused: si la estrategia los rechaza o no puede arrancar.
    """
    later = dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, start=shifted.isoformat()))
    told: list[str] = []
    for asked, forgiven in ((cfg, True), (later, False)):
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                runner.validate(asked)
            told = [str(w.message) for w in caught]
        except runner.MissingData as exc:
            if not (forgiven and exc.before_start):
                raise Refused(f"the strategy cannot start: {exc}") from exc
        except ValueError as exc:
            raise Refused(
                f"the strategy rejects its parameters: {type(exc).__name__}: {exc}"
            ) from exc
    return told


def normalized(asked: dict, shifted: pd.Timestamp, catalog: str) -> dict:
    """Devuelve una config pedida tal como se compara con otra en papel (revisor del papel, m-2).

    Sobre Hyperliquid, con el catálogo resuelto (`catalog`), desde `shifted`, con los parámetros
    que resuelve la estrategia (`runner.resolve_strategy`: el `budget` que falta es el capital) y,
    debajo, los valores por defecto de su clase de config (`trials.config_defaults`): así dos
    configs que piden lo mismo escrito de otra forma son la misma. Si no se resuelve, tal cual.
    """
    try:
        cfg = config.from_dict(asked)
    except (KeyError, TypeError, ValueError):
        return asked
    data = dataclasses.replace(
        cfg.data,
        instrument=INSTRUMENT,
        execution_bar=EXECUTION_BAR,
        catalog=str(Path(catalog).resolve()),
        start=shifted.isoformat(),
        end=None,
    )
    cfg = dataclasses.replace(cfg, data=data)
    with contextlib.suppress(ValueError):
        cfg = runner.resolve_strategy(cfg, ParquetDataCatalog(cfg.data.catalog))
    out = cfg.to_dict()
    path = cfg.strategy.path
    with contextlib.suppress(OSError, ModuleNotFoundError, ValueError, SyntaxError):
        defaults = trials.config_defaults(trials.strategy_file(path).read_text(), path)
        out["strategy"]["params"] = defaults | out["strategy"]["params"]
    return out


def same_config(a: dict, b: dict, shifted: pd.Timestamp, catalog: str) -> bool:
    """Dice si dos configs pedidas son la misma en papel: salvo `NOT_THE_CONFIG` y la ventana.

    Comparadas como las deja `normalized`.
    """

    def key(c: dict) -> dict:
        c = normalized(c, shifted, catalog)
        data = {k: v for k, v in (c.get("data") or {}).items() if k not in ("start", "end")}
        return {k: v for k, v in c.items() if k not in NOT_THE_CONFIG} | {"data": data}

    return trials.digest(key(a)) == trials.digest(key(b))


def papers(registry: trials.Registry) -> list[dict]:
    """Devuelve los lanzamientos de papel del registro, en orden."""
    return [e for e in registry.events if e.get("event") == "launch" and "paper" in e]


def stops(registry: trials.Registry) -> dict[str, dict]:
    """Devuelve el evento `paper_stop` de cada papel parado, por su id."""
    return {e["run_id"]: e for e in registry.events if e.get("event") == STOP}


def window_end(launch: dict) -> pd.Timestamp:
    """Devuelve el `end` con que se lanzó un papel."""
    return pd.Timestamp(launch["config"]["data"]["end"])


def running_twin(
    registry: trials.Registry, cfg: RunConfig, now: pd.Timestamp, shifted: pd.Timestamp
) -> str | None:
    """Devuelve el id del papel que ya corre con la misma config que `cfg`; None si ninguno.

    Corre el que no se paró y no ha llegado a su `end`. Solo los de su misma estrategia: resolver
    otra la importaría sin tomar su hash.
    """
    stopped = stops(registry)
    asked = cfg.to_dict()
    for launch in papers(registry):
        if launch["run_id"] in stopped or now >= window_end(launch):
            continue
        if launch["config"].get("strategy", {}).get("path") != cfg.strategy.path:
            continue
        if same_config(launch["config"], asked, shifted, cfg.data.catalog):
            return launch["run_id"]
    return None


def research_families(registry: trials.Registry, path: str) -> Counter[str]:
    """Cuenta los lanzamientos de investigación de la estrategia `path` por familia.

    Sin papeles ni familias de demostración.
    """
    return Counter(
        e["family"]
        for e in registry.events
        if e.get("event") == "launch"
        and "paper" not in e
        and e["family"] not in trials.DEMO_FAMILIES
        and (e.get("config") or {}).get("strategy", {}).get("path") == path
    )


def said_at_start(launch: dict, registry: trials.Registry) -> list[str]:
    """Lo que dice `start`: en grande, en qué familia cuenta; y que no es evidencia.

    Si la estrategia ya se investiga en otra familia, recomienda la de su investigación: un papel
    que se mira para decidir qué congelar es una prueba de esa familia (Mejora Continua, run 48).
    """
    family, path = launch["family"], launch["config"]["strategy"]["path"]
    data = launch["config"]["data"]
    research = research_families(registry, path)
    rule = "=" * 72
    lines = [
        rule,
        NOT_EVIDENCE,
        f"IT COUNTS IN FAMILY {family!r}: a paper in its M from now on (never in its V), and it "
        "stays there (nothing is undone)",
        rule,
        f"paper {launch['run_id']}: {launch['name']} on {INSTRUMENT}, from {data['start']} to "
        f"{data['end']} ({launch['paper']['days']} days)",
    ]
    if research and family not in research:
        best, n = research.most_common(1)[0]
        lines.append(
            f"warning: {path} is researched in family {best!r} ({n} launches), not in "
            f"{family!r}: a paper looked at to choose what to freeze belongs to the family of "
            "that research. To move it, stop this one and launch it again there"
        )
    lines.append(
        f"it waits for its first bar, which closes at {data['start']}; then each pass: "
        f"python -m cayiforge.backtest paper {launch['run_id']} (or --all)"
    )
    return lines


def header(launch: dict, now: pd.Timestamp, stop: dict | None = None) -> dict:
    """La parte de `status.json` que sale de su lanzamiento: quién es, su ventana y su código.

    `end`, el de su `paper_stop` si se paró (`stop`); `planned_end`, el de su lanzamiento.
    """
    cfg = launch["config"]
    return {
        "paper": NOT_EVIDENCE,
        "id": launch["run_id"],
        "name": launch["name"],
        "family": launch["family"],
        "strategy": cfg["strategy"]["path"],
        "bar": cfg["data"]["bar"],
        "launched_at": launch["at"],
        "start": cfg["data"]["start"],
        "end": stop["end"] if stop is not None else cfg["data"]["end"],
        "planned_end": cfg["data"]["end"],
        "days": launch["paper"]["days"],
        "rules": cfg.get("rules"),
        "updated_at": now.isoformat(),
        "strategy_sha256": launch["strategy_sha256"],
        "simulator_sha256": launch["paper"]["simulator_sha256"],
    }


def waiting_status(launch: dict, now: pd.Timestamp) -> dict:
    """El `status.json` de un papel recién lanzado: esperando su primera barra, sin pasada."""
    start = launch["config"]["data"]["start"]
    return header(launch, now) | {
        "state": WAITING,
        "reason": f"waiting for its first bar, which closes at {start}",
        "reach": None,
        "pass": None,
        "passes": [],
        "simulator_changes": 0,
        "warnings": [],
    }


def write_status(folder: Path, status: dict) -> None:
    """Escribe el `status.json` de un papel de golpe: quien lo lea ve el de antes o el nuevo.

    Con `fsync` antes de cambiarlo: tras un corte de luz, el de antes o el nuevo, entero.
    """
    tmp = folder / f".{STATUS}.tmp"
    with open(tmp, "w") as f:
        f.write(json.dumps(status, indent=2, ensure_ascii=False, default=str) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, folder / STATUS)


@dataclass(frozen=True)
class Outcome:
    """Lo que hizo una llamada sobre un papel: su estado, si escribió una pasada y qué dice."""

    paper_id: str
    state: str
    wrote: bool
    lines: list[str]


@dataclass
class Log:
    """Lo que una llamada necesita de `passes.jsonl`, sacado en una sola lectura (`read_log`).

    No las líneas: a 182 días son 17.472 (26 MiB), y cada lectura entera en memoria sumaba ~136
    MiB al pico de la pasada (revisor de la parte 2, m-7). `kept`, los nombres de las pasadas
    guardadas; `simulators`, los simuladores con que se calcularon; `finals`, las marcadas como
    final (`FINAL`); `refused`, si la última línea es la de una negativa por cambio de la
    estrategia (`STRATEGY_REFUSED`): si sigue cambiada, el papel muere; si no, se apunta
    (`strategy_restored`). `last`, la línea de la última guardada, y `other`, la última de una
    pasada distinta de esa. `cut`, cuántas líneas se saltó por rotas (`entries`).
    """

    kept: set[str] = field(default_factory=set)
    simulators: set[str] = field(default_factory=set)
    finals: set[str] = field(default_factory=set)
    refused: bool = False
    last: dict | None = None
    other: dict | None = None
    cut: int = 0

    def before(self, name: str) -> dict | None:
        """Devuelve la línea de la última pasada guardada que no es `name`; None si no la hay."""
        return self.other if self.last is not None and self.last["pass"] == name else self.last


def command(paper_id: str) -> str:
    """El subcomando `paper <id>`: lo que dice, o `SystemExit` con el motivo si se niega."""
    try:
        return "\n".join(update(paper_id).lines)
    except Refused as exc:
        raise SystemExit(f"paper {paper_id} refused: {exc}") from None


def all_command() -> str:
    """El subcomando `paper --all`: una pasada de cada papel vivo, una detrás de otra.

    Con `nice`. Las pasadas periódicas serán de north, no de un bucle en el PC (Pf-6 = a). Lo de
    cada uno, según llega; si alguno se negó o falló, `SystemExit` al final, con cuáles.
    """
    os.nice(10)
    try:
        # Sin hora: cada hijo lee la suya de `clock` al empezar (revisor del cierre, m-c5); con
        # 20 papeles de 40 s, una para todos llegaría al último con 13 min de retraso.
        went = update_all(say=print)
    except Refused as exc:
        raise SystemExit(f"paper --all refused: {exc}") from None
    failed = [f"{paper_id}: {said}" for paper_id, said in went if said is not None]
    if failed:
        raise SystemExit("\n".join(["some papers did not pass:", *failed]))
    return f"{len(went)} papers passed"


def update_all(
    now: pd.Timestamp | None = None,
    repo: Path | None = None,
    say: Callable[[str], None] | None = None,
    fresh: bool = True,
) -> list[tuple[str, str | None]]:
    """Pasa, uno a uno y en el orden en que se lanzaron, los papeles vivos.

    Vivos: los que no han muerto ni tienen ya la pasada que llega a su `end`, ni se pararon antes
    de su primera barra (nunca tendrán ninguna: revisor del papel, m-6). Uno que se niega, falla
    o muere de golpe no para a los demás.

    :param say: a quién se le dice lo de cada uno según llega (la línea de comandos, `print`).
    :param fresh: cada papel en un proceso nuevo (`spawn`), como con `paper <id>`. Medido
        (docs/backtest.md, "Papel"): una pasada de 182 días en 1m llega a 1,1 GiB, y en un
        mismo proceso la segunda sube un escalón (un 17-27 %, que luego se queda: no es una
        fuga); con uno nuevo por papel, el pico es el de una pasada, sean cuantos sean. Y cada
        uno carga el código de ese momento, y uno que muere (sin memoria) no se lleva a los
        demás. Sin él (los tests), en este proceso.
    :returns: por papel, None si pasó, o lo que dijo al negarse o fallar.
    :raises Refused: si el registro de pruebas no cuadra.
    """
    root = trials.location()
    registry = trials.read(root)
    if registry.problems:
        raise Refused(f"{root / trials.LOG}: {'; '.join(registry.problems)}")
    stopped = stops(registry)
    live = []
    for launch in papers(registry):
        stop = stopped.get(launch["run_id"])
        # Parado a mano antes de su primera barra: nunca tendrá ninguna. Uno muerto ahí, sí se
        # lista hasta que su `status.json` lo diga (revisor del cierre, m-c4).
        if (
            stop is not None
            and stop["reason"] == BY_HAND
            and stop["end"] <= launch["config"]["data"]["start"]
        ):
            continue
        status = read_status(location(root) / launch["run_id"])
        final = status is not None and (status.get("pass") or {}).get("final")
        if status is None or (status["state"] != DEAD and not final):
            live.append(launch["run_id"])
    out: list[tuple[str, str | None]] = []
    for paper_id in live:
        failure, lines = in_new_process(paper_id, now, repo) if fresh else one(paper_id, now, repo)
        out.append((paper_id, failure))
        if say is not None:
            say("\n".join([f"== {paper_id}", *lines, ""]))
    return out


def in_new_process(
    paper_id: str, now: pd.Timestamp | None, repo: Path | None
) -> tuple[str | None, list[str]]:
    """Hace `one` en un proceso nuevo (`spawn`), uno por papel.

    Uno que muere sin avisar (sin memoria, un `kill`) rompe su pool (`BrokenProcessPool`, revisor
    del papel, m-5): se cuenta como fallo de ese papel, y el siguiente tiene el suyo.
    """
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(1, mp_context=context) as pool:
        try:
            return pool.submit(one, paper_id, now, repo).result()
        except BrokenProcessPool as exc:
            failure = f"crashed: its process died without a word (out of memory?): {exc}"
            return failure, [failure]


def one(paper_id: str, now: pd.Timestamp | None, repo: Path | None) -> tuple[str | None, list[str]]:
    """Una pasada de `update_all`: si se negó o reventó, por qué (None si no), y lo que dijo.

    Nunca lanza: uno que revienta no tapa a los de después.
    """
    try:
        return None, update(paper_id, now, repo).lines
    except Refused as exc:
        failure = f"refused: {exc}"
        return failure, [failure]
    except Exception as exc:  # cualquiera: del programa o de la estrategia, con su traza
        failure = f"{incubate.CRASHED}: {type(exc).__name__}: {exc}"
        return failure, [failure, *traceback.format_exception(exc)]


def update(paper_id: str, now: pd.Timestamp | None = None, repo: Path | None = None) -> Outcome:
    """Una pasada del papel `paper_id`: lo vuelve a simular desde `start` con lo que haya llegado.

    En el modo de incubación (`runner.prepare(..., incubation=True)`), sin apuntar ninguna prueba,
    con el catálogo reservado para leer (`incubate.reading`) y guardando la foto del motor a su
    última barra (`runner.simulate(..., snapshot=True)`). Escribe la vista de la pasada en una
    carpeta nueva de `passes/`, su línea en `passes.jsonl` y `status.json`, y borra las pasadas de
    más de `KEPT`.

    - Sin ninguna vela de 1m nueva desde la pasada anterior, no hace nada.
    - Sin una barra nueva de la estrategia, o esperando la primera, solo `status.json`.
    - Si la estrategia no es la del lanzamiento (en disco o la cargada), la primera llamada se
      niega y lo apunta; si en la siguiente sigue cambiada, el papel muere (un `paper_stop` con
      `strategy_changed`) y conserva su última pasada (`strategy_changed`, Pap-7 = b).
    - Si solo cambió el simulador, recalcula entera con el de ahora y lo avisa
      (`simulator_changed`, Pap-5 = b).

    :param now: la hora de la pasada (los tests la fijan); por defecto, la de ahora.
    :param repo: el checkout que pasa; por defecto, este. Solo el worktree principal.
    :raises Refused: si se niega, sin escribir ninguna pasada.
    """
    repo = repo or store.REPO
    now = now or clock()
    only_main(repo)
    root = trials.location()
    registry = trials.read(root)
    if registry.problems:
        raise Refused(f"{root / trials.LOG}: {'; '.join(registry.problems)}")
    launch = found(registry, paper_id, root)
    folder = location(root) / paper_id
    folder.mkdir(parents=True, exist_ok=True)
    with locked(folder):
        try:
            return passing(launch, stops(registry).get(paper_id), folder, now)
        except (band.Refused, incubate.Refused) as exc:
            # El catálogo ocupado o a medio escribir: una negativa, no un fallo del programa
            # (revisor del papel, m-1).
            raise Refused(f"paper {paper_id} did not pass, nothing written: {exc}") from exc


def found(registry: trials.Registry, paper_id: str, root: Path) -> dict:
    """Devuelve el lanzamiento del papel `paper_id`.

    :raises Refused: si el registro no lo tiene.
    """
    launch = next((e for e in papers(registry) if e["run_id"] == paper_id), None)
    if launch is None:
        raise Refused(f"no paper {paper_id} in {root / trials.LOG}")
    return launch


@contextmanager
def locked(folder: Path) -> Iterator[None]:
    """Reserva el papel de `folder` para esta llamada; una segunda se niega en vez de esperar.

    El candado (un archivo vacío) se queda, como los de `incubate.locked`.
    """
    trials.not_from_a_test()
    with open(folder / LOCK, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused(f"another call on paper {folder.name} is running") from None
        yield


def passing(launch: dict, stop: dict | None, folder: Path, now: pd.Timestamp) -> Outcome:
    """`update`, ya con el papel reservado."""
    paper_id = launch["run_id"]
    before = read_status(folder) or waiting_status(launch, now)
    if stop is not None and stop["reason"] in DEAD_REASONS:
        if before["state"] != DEAD:
            # Murió sin llegar a escribirlo (revisor del papel, m-4): el registro manda.
            write_status(folder, before | header(launch, now, stop) | dead_fields(stop))
        return Outcome(paper_id, DEAD, False, [f"dead: {stop['text']}: nothing more to do"])
    end = pd.Timestamp(stop["end"]) if stop is not None else window_end(launch)
    last = (before.get("pass") or {}).get("upto")
    delta = INTERVALS[launch["config"]["data"]["bar"]].delta
    if last is not None and pd.Timestamp(last) + delta >= end:
        # La pasada vigente ya llega a su `end`; también la de antes de una parada que lo acercó
        # (revisor del papel, M-1): volver a simularla daría el mismo corte, ya guardado.
        was = bool(before["pass"].get("final"))
        before["pass"]["final"] = True
        before["warnings"] = without_refusal(before)  # con ella no hay otra llamada que la mate
        status = refreshed(before, launch, stop, now, None, None)
        # Solo la que una parada deja final, no la que nació final (revisor del papel, n-1).
        if not was and before["pass"]["name"] not in read_log(folder).finals:
            # Su línea dice `final: false` y no se reescribe: una línea más lo dice (revisor del
            # cierre, m-c6).
            mark = {"pass": before["pass"]["name"], "now": now.isoformat(), "upto": last}
            append_pass(folder, mark | {"mark": FINAL, "final": True, "end": end.isoformat()})
        write_status(folder, status)
        return Outcome(
            paper_id, status["state"], False, [f"its last pass reaches its end ({last}): done"]
        )
    cfg = config.from_dict(launch["config"])
    path, sha256 = cfg.strategy.path, launch["strategy_sha256"]
    loaded = trials.loaded_strategy_sha256(path)
    if loaded is None:
        raise Refused(
            f"the strategy {path} was imported before its hash was taken: run it in a new process"
        )
    disk = trials.strategy_sha256(path)
    log = read_log(folder)
    if loaded != sha256 or disk != sha256:
        now_sha256 = disk if disk != sha256 else loaded
        return strategy_changed(launch, stop, folder, now, before, now_sha256, log)
    if log.refused:
        before = strategy_restored(launch, stop, folder, now, before)
    if end <= pd.Timestamp(launch["config"]["data"]["start"]):
        state = state_of(stop, None)
        return Outcome(
            paper_id, state, False, ["it stopped before its first bar: nothing to simulate"]
        )
    # El catálogo resuelto al lanzarlo: el de la config es relativo al directorio de trabajo
    # (revisor del papel, m-7).
    catalog = Path(launch.get("catalog_path") or cfg.data.catalog)
    asked = dataclasses.replace(
        cfg, data=dataclasses.replace(cfg.data, end=end.isoformat(), catalog=str(catalog))
    )
    with incubate.reading(catalog, incubate.read_dirs(catalog, asked)):
        reached = incubate.reach(catalog, asked, end)
        minute, bars = reached["1m"].last, reached[cfg.data.bar].last
        seen = ((before.get("reach") or {}).get("1m") or {}).get("last")
        if minute is not None and seen == minute.isoformat():
            return Outcome(paper_id, before["state"], False, [f"no new 1m candle since {seen}"])
        if last is not None and (bars is None or bars <= pd.Timestamp(last)):
            write_status(folder, refreshed(before, launch, stop, now, reached, None, log))
            return Outcome(
                paper_id, before["state"], False, [f"no new {cfg.data.bar} bar since {last}"]
            )
        if short := [r for r in memory_rooms() if r.free < r.needed]:
            # Añadido 2 del coordinador: sin memoria para una pasada, se niega antes de leer las
            # barras, sin escribir nada; no es un fallo. Dice el límite que más corto se queda.
            least = min(short, key=lambda r: r.free - r.needed)
            raise Refused(
                f"only {least.free} MiB of memory {least.limit}, and a pass needs {least.needed}: "
                "nothing written; run it again when there is more"
            )
        try:
            prepared = runner.prepare(asked, incubation=True)
        except runner.MissingData as exc:
            begin = pd.Timestamp(launch["config"]["data"]["start"])
            waiting = incubate.not_yet(exc, bars, begin, minute, cfg.data.bar)
            said = waiting[1] if waiting else f"it cannot start: {exc}"
            status = refreshed(before, launch, stop, now, reached, said, log)
            write_status(folder, status)
            return Outcome(paper_id, status["state"], False, [said])
        except ValueError as exc:
            said = f"its run cannot be prepared: {type(exc).__name__}: {exc}"
            # El motivo de verdad, también en `status.json` (revisor del papel, M-3).
            write_status(
                folder,
                refreshed(before, launch, stop, now, reached, said, log) | {"reason": said},
            )
            raise Refused(said) from exc
        cut = pd.Timestamp(prepared.bars[-1].ts_init, tz="UTC")
        result = runner.simulate(prepared, cut.strftime(PASS_NAME), now, snapshot=True)
        reads = digests(catalog, asked, cut.value)
        instrument = described(prepared.data_instrument)
        del prepared  # sus barras: lo que sigue no las necesita
    if changed := trials.code_changed(path, sha256):
        raise Refused(f"the {changed} changed during the pass: nothing written")
    code = pass_code(sha256)
    line = {
        "pass": cut.strftime(PASS_NAME),
        "now": now.isoformat(),
        "upto": cut.isoformat(),
        "code": code,
        "data_sha256": data_sha256(reads, instrument, cut.value),
        "instrument_sha256": trials.digest(instrument),
        "result_sha256": result_sha256(result, cut.value),
        # La foto del motor a su última barra: la siguiente la reconstruye.
        "photo": photo_of(snapshot_of(result)),
    }
    # Nunca contra ella misma, si es una pasada ya guardada que se reutiliza (revisor del cierre,
    # m-c3): contra la de antes, como cuando se escribió.
    previous = log.before(line["pass"])
    past = against(previous, line, reads, instrument, result, folder)
    if previous is None and log.cut:
        # La de antes pudo ser la línea rota: que no pase por la primera (revisor 2d, m-1).
        past["why"] = f"no earlier pass can be read in {PASSES_LOG}"
    measured = metrics.compute(
        result.equity,
        result.trades,
        result.funding,
        cfg.account.capital,
        cfg.account.leverage,
        result.liquidation,
    )
    if past.get("moved"):
        # Guardada aparte, para compararla con la anterior (revisor del papel, m-10): del rojo
        # quedaba solo una cuenta de fills.
        moved = folder / MOVED
        shutil.rmtree(moved / f".{line['pass']}.partial", ignore_errors=True)
        if not (moved / line["pass"]).exists():
            store.save(moved, result, measured | result.extra_metrics, index=False)
        saved = f"{MOVED}/{line['pass']}"
        append_pass(folder, line | {"past": past, "kept": False, "saved": saved})
        return died(launch, stop, folder, now, PAST_MOVED, f"{past['said']} (this pass: {saved})")
    run_dir = folder / PASSES / line["pass"]
    if not kept(log, run_dir, result):
        run_dir = store.save(folder / PASSES, result, measured | result.extra_metrics, index=False)
    if not (folder / READS / f"{run_dir.name}.parquet").exists():
        (folder / READS).mkdir(exist_ok=True)
        reads.to_parquet(folder / READS / f"{run_dir.name}.parquet", index=False)
    summary = pass_summary(result, measured, run_dir, end, past, behind(reached, cut))
    if run_dir.name not in log.kept:
        append_pass(folder, line | pass_line(summary) | {"past": past, "kept": True})
    status = refreshed(before | {"pass": summary}, launch, stop, now, reached, None, log)
    status["passes"] = rotate(folder)
    write_status(folder, status)
    return Outcome(paper_id, status["state"], True, said_of(status))


def kept(log: Log, run_dir: Path, result: runner.Result) -> bool:
    """Dice si la pasada de `run_dir` ya está guardada; si no, limpia lo que dejó.

    Una pasada cortada a medias (un Ctrl-C, una caída) deja su `.partial` o su carpeta sin su
    línea en `passes.jsonl`, y `store.save` chocaría con ellas en cada llamada (revisor del papel,
    M-5): con el papel reservado, se borran. Una guardada y apuntada no se toca (nunca se
    reescribe): es la de este mismo corte, cortada antes de `status.json`. Una guardada entera
    (con su `run.json`) y sin su línea legible se adopta si es la misma pasada que `result`
    (`same_pass`; revisor del cierre, m-c2): borrarla sería reescribir una ya publicada.
    """
    shutil.rmtree(run_dir.parent / f".{run_dir.name}.partial", ignore_errors=True)
    if not run_dir.is_dir():
        return False
    if run_dir.name in log.kept or same_pass(run_dir, result):
        return True
    shutil.rmtree(run_dir, ignore_errors=True)
    return False


def same_pass(run_dir: Path, result: runner.Result) -> bool:
    """Dice si la carpeta `run_dir`, entera, guarda la misma pasada que `result`.

    Su config, la huella de lo que leyó y, valor a valor, cada una de sus tablas: los fills y la
    curva, y también los trades, el funding, las órdenes y las de la estrategia (revisor del
    papel, n-2), las mismas y ninguna de más. Lo que no se lee, no lo es.
    """
    every = pd.Timestamp.max.value
    tables = {"trades": result.trades, "funding": result.funding, **result.tables}
    try:
        run = json.loads((run_dir / "run.json").read_text())
        saved = json.loads((run_dir / "config.json").read_text())
        fills = pd.read_parquet(run_dir / "fills.parquet")
        equity = pd.read_parquet(run_dir / "equity.parquet")
        stored = {
            f.stem: pd.read_parquet(f)
            for f in run_dir.glob("*.parquet")
            if f.stem not in ("fills", "equity")
        }
    except (OSError, ValueError):
        return False
    return (
        run.get("data_read_sha256") == result.data_read_sha256
        and saved == json.loads(json.dumps(result.config.to_dict(), default=str))
        and fill_lines(fills, every) == fill_lines(result.fills, every)
        and equity.to_csv(index=False) == result.equity.to_csv(index=False)
        and set(stored) == set(tables)
        and all(stored[n].to_csv(index=False) == as_saved(t) for n, t in tables.items())
    )


def as_saved(table: pd.DataFrame) -> str:
    """Escribe `table` como la deja `store.save` al leerla de vuelta: por un parquet en memoria.

    Los tipos que cambia el parquet (las fechas, los nulos) no hacen distintas dos tablas iguales.
    """
    buffer = io.BytesIO()
    table.to_parquet(buffer, index=False)
    buffer.seek(0)
    return pd.read_parquet(buffer).to_csv(index=False)


@dataclass(frozen=True)
class Room:
    """Lo que deja un límite de memoria a este proceso, y lo que una pasada pide bajo él, en MiB.

    `limit`, cuál es, como lo dice la negativa.
    """

    limit: str
    free: int
    needed: int


def memory_rooms(proc: Path = Path("/proc"), cgroups: Path = Path("/sys/fs/cgroup")) -> list[Room]:
    """Lee la memoria que le queda a este proceso bajo cada límite: la máquina y su cgroup.

    La máquina, por `MemAvailable` de /proc/meminfo, que dentro de una unidad de systemd sigue
    diciendo la de la máquina entera; el techo de la unidad, que es lo que frenaría o mataría la
    pasada, por su cgroup (`cgroup_rooms`). Cada uno con su mínimo: el de la máquina guarda algo
    para los demás.

    Sin ninguno que se lea (otro sistema), la pasada no se niega por memoria.

    Los tests la fijan con `MEMORY` en el entorno, que heredan los hijos de `paper --all`: la
    memoria de la máquina no decide un test. Fuera de un test no se acepta, como `NOW` (`clock`).

    :param proc: el /proc de donde leer, y `cgroups`, la raíz de cgroup v2 (los tests, los suyos).
    :raises RuntimeError: si `MEMORY` está puesta fuera de un test.
    """
    machine = "available in this machine (MemAvailable)"
    if fixed := os.environ.get(MEMORY):
        if not trials.in_a_test():
            raise RuntimeError(
                f"{MEMORY}={fixed} is set, and only the tests may fix the memory: unset it"
            )
        return [Room(machine, int(fixed), MIN_AVAILABLE_MIB)]
    rooms = cgroup_rooms(proc, cgroups)
    try:
        for line in (proc / "meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                rooms.append(Room(machine, int(line.split()[1]) // 1024, MIN_AVAILABLE_MIB))
    except (OSError, ValueError, IndexError):
        pass
    return rooms


def cgroup_rooms(proc: Path, cgroups: Path) -> list[Room]:
    """Lee lo que le queda a este proceso bajo cada techo de memoria de su cgroup y de sus padres.

    Uno por nivel con techo, del suyo a la raíz (cgroup v2): el techo (`cgroup_ceiling`) menos lo
    que ocupa sin la caché de archivos que se puede soltar (`memory.current` menos el
    `inactive_file` de `memory.stat`): contándola, la guarda se negaría sin motivo tras leer el
    catálogo. La caché activa sí cuenta, aunque también se suelta: peca de pesimista. Un nivel sin
    techo o que no se lee (cgroup v1, sin permiso, una ruta de fuera de su espacio de nombres) no
    cuenta.
    """
    try:
        lines = (proc / "self" / "cgroup").read_text().splitlines()
    except (OSError, ValueError):
        return []
    path = next((x.removeprefix("0::/") for x in lines if x.startswith("0::/")), None)
    if path is None or ".." in Path(path).parts:
        return []
    out = []
    own = cgroups / path
    for level in [own, *(p for p in own.parents if p.is_relative_to(cgroups))]:
        found = cgroup_ceiling(level)
        if found is None:
            continue
        top, file = found
        try:
            used = int((level / "memory.current").read_text())
            stat = dict(x.split() for x in (level / "memory.stat").read_text().splitlines())
            free = max(top - (used - int(stat["inactive_file"])), 0)
        except (OSError, ValueError, KeyError):
            continue
        name = f"/{level.relative_to(cgroups)}" if level != cgroups else "/"
        limit = f"left under the {file} ({top // 2**20} MiB) of its cgroup {name}"
        out.append(Room(limit, free // 2**20, MIN_CGROUP_MIB))
    return out


def cgroup_ceiling(level: Path) -> tuple[int, str] | None:
    """Devuelve el techo de memoria de un cgroup, en bytes, y el archivo que lo pone.

    El menor entre `memory.max`, que mata, y `memory.high`, que frena: sin swap no hay
    de dónde soltar, y una pasada por encima de él apenas avanzaría. None si no tiene ninguno
    (`max`).
    """
    tops = []
    for file in ("memory.max", "memory.high"):
        with contextlib.suppress(OSError, ValueError):
            tops.append((int((level / file).read_text()), file))  # `max` no es un número
    return min(tops, key=lambda t: t[0], default=None)


def simulator_changed(launch: dict, log: Log) -> tuple[int, str | None]:
    """Dice cuántas veces cambió el simulador desde el lanzamiento, y el aviso.

    El único punto donde se decide qué le pasa a un papel cuando cambia el simulador: nada. La
    pasada recalcula entera con el de ahora y lo apunta (su `code` en `passes.jsonl`); la guarda
    no compara a través del cambio (`against`: "another code") y lo dice. Las veces, los
    simuladores distintos del del lanzamiento: los de las pasadas guardadas y el cargado ahora.

    :returns: las veces (0 si es el mismo) y el aviso de `status.json`, o None.
    """
    sealed = launch["paper"]["simulator_sha256"]
    times = len((log.simulators | {trials.loaded_simulator_sha256()}) - {sealed})
    if not times:
        return 0, None
    return times, f"simulator changed since launch ({times} times): each pass runs with today's"


def strategy_changed(
    launch: dict,
    stop: dict | None,
    folder: Path,
    now: pd.Timestamp,
    before: dict,
    sha256: str | None,
    log: Log,
) -> Outcome:
    """Lo que pasa cuando la estrategia ya no es la del lanzamiento.

    La primera llamada con el cambio se niega y lo apunta en `passes.jsonl` (`mark:
    "strategy_refused"`) y en `status.json`; si en la siguiente sigue cambiada, el papel muere
    (`paper_stop` con `strategy_changed`); si se revirtió, la siguiente lo apunta
    (`strategy_restored`) y pasa como si nada. Así una edición de un momento en main (un checkout,
    un merge a medias) no lo mata, ni otra más tarde.

    :param stop: su `paper_stop`, si se paró a mano y aún no llegó a su `end`.
    :param sha256: el hash de la estrategia de ahora (el del disco o el cargado, el que cambió).
    :param log: su `passes.jsonl`, ya leído: si la última línea es la de una negativa, muere.
    :raises Refused: la primera vez.
    """
    path = launch["config"]["strategy"]["path"]
    was = launch["strategy_sha256"]
    said = f"the code of {path} changed since its launch ({was} then, {sha256} now)"
    if log.refused:
        text = f"{said}, and it was still so after its refusal"
        return died(launch, stop, folder, now, STRATEGY_CHANGED, text)
    append_pass(
        folder,
        {"pass": None, "now": now.isoformat(), "mark": STRATEGY_REFUSED, "strategy_sha256": sha256},
    )
    told = f"{said}: this pass is refused; at the next one it dies if it is still so (revert it)"
    warnings = [*without_refusal(before), told]
    write_status(folder, before | header(launch, now, stop) | {"warnings": warnings})
    raise Refused(told)


def strategy_restored(
    launch: dict, stop: dict | None, folder: Path, now: pd.Timestamp, before: dict
) -> dict:
    """Apunta que la estrategia vuelve a ser la del lanzamiento tras una negativa (Pap-7 = b).

    Aunque la llamada no llegue a escribir ninguna pasada (sin vela o barra nueva, sin memoria):
    si no, la negativa seguiría siendo la última línea, y otra edición de un momento, días después,
    mataría el papel a la primera (revisor de la parte 2, M-1).

    :returns: el `status.json` que deja, sin el aviso de la negativa.
    """
    status = before | header(launch, now, stop) | {"warnings": without_refusal(before)}
    # Antes que la línea: cortada entre las dos, la llamada siguiente repite ambas.
    write_status(folder, status)
    sha256 = launch["strategy_sha256"]
    mark = {"pass": None, "now": now.isoformat(), "mark": STRATEGY_RESTORED}
    append_pass(folder, mark | {"strategy_sha256": sha256})
    return status


def without_refusal(status: dict) -> list[str]:
    """Los avisos de `status.json` sin el de una negativa por cambio de la estrategia."""
    return [w for w in status.get("warnings") or [] if not w.startswith("the code of ")]


def died(
    launch: dict, stopped: dict | None, folder: Path, now: pd.Timestamp, reason: str, text: str
) -> Outcome:
    """Mata el papel: apunta su `paper_stop` con `reason` y lo dice en `status.json`.

    Conserva su última pasada. Su `end`, como al pararlo a mano (`stop_end`); si ya lo estaba
    (`stopped`), el de esa parada.
    """
    end = stop_end(launch, now).isoformat() if stopped is None else stopped["end"]
    stop = trials.append(
        {
            "event": STOP,
            "run_id": launch["run_id"],
            "reason": reason,
            "text": text,
            "end": end,
        }
    )
    before = read_status(folder) or waiting_status(launch, now)
    write_status(folder, before | header(launch, now, stop) | dead_fields(stop))
    return Outcome(launch["run_id"], DEAD, False, [f"dead: {text}; its last pass is kept"])


def dead_fields(stop: dict) -> dict:
    """Lo que `status.json` dice de un papel muerto: su estado y su motivo."""
    return {"state": DEAD, "reason": stop["text"]}


def stop_end(launch: dict, now: pd.Timestamp) -> pd.Timestamp:
    """Devuelve el `end` de un papel parado en `now`: entran las barras que cerraron hasta entonces.

    Excluido, como el `end` de una config: el cierre de la barra en curso en `now` (si `now` cae
    justo en un cierre, la que cierra en él entra). Nunca antes de `start` ni después del `end`
    con que se lanzó.
    """
    data = launch["config"]["data"]
    delta = INTERVALS[data["bar"]].delta
    end = now.tz_convert("UTC").floor(delta) + delta
    return min(max(end, pd.Timestamp(data["start"])), window_end(launch))


def read_status(folder: Path) -> dict | None:
    """Lee el `status.json` de un papel; None si no lo hay o no se lee.

    Uno roto (un corte de luz con otro sistema de archivos) no deja el papel reventando: es una
    función de los datos, y la pasada siguiente lo rehace.
    """
    try:
        status = json.loads((folder / STATUS).read_text())
    except (FileNotFoundError, ValueError):
        return None
    return status if isinstance(status, dict) else None


def state_of(stop: dict | None, run: dict | None) -> str:
    """Dice en qué estado está un papel: por su `paper_stop` y por su pasada vigente (`run`).

    No por el reloj (revisor del papel, M-2): `finished`, solo cuando su pasada vigente llega a su
    `end`, que en 1h o 4h es antes de que el reloj pase de él; con el reloj pasado y sin los datos,
    sigue `running`, con el motivo.
    """
    if stop is not None:
        return DEAD if stop["reason"] in DEAD_REASONS else STOPPED
    if run is None:
        return WAITING
    return FINISHED if run.get("final") else RUNNING


def refreshed(
    before: dict,
    launch: dict,
    stop: dict | None,
    now: pd.Timestamp,
    reached: dict[str, incubate.Reach] | None,
    waiting: str | None,
    log: Log | None = None,
) -> dict:
    """El `status.json` de ahora: lo de `before` con su pasada, y la hora, el estado y los avisos.

    :param reached: hasta dónde llega cada serie; None si no se miró (se quedan los de antes).
    :param waiting: por qué espera, si aún no tiene ninguna pasada.
    :param log: su `passes.jsonl`, para contar los cambios del simulador (`simulator_changed`) y
        sus líneas rotas (`cut_warnings`); sin él, se quedan los avisos de antes.
    """
    run = before.get("pass")
    state = state_of(stop, run)
    end = window_end(launch)
    if stop is not None:
        reason = stop["text"]
    elif state == FINISHED:
        reason = f"its last pass reaches the end of its window, {end}"
    elif state == WAITING:
        reason = waiting or before.get("reason")
    elif now >= end:
        reason = (
            f"its window ended at {end}, and its last pass reaches {(run or {}).get('upto')}: "
            "waiting for the data up to its end"
        )
    else:
        reason = None
    seen: dict = {}
    if reached is not None:
        seen = {
            "reach": {name: r.to_dict() for name, r in reached.items()},
            "warnings": current_warnings(launch, reached, now),
        }
    if log is not None:
        times, told = simulator_changed(launch, log)
        seen["simulator_changes"] = times
        more = [*([] if told is None else [told]), *cut_warnings(log)]
        if more:
            seen["warnings"] = [*seen.get("warnings", before.get("warnings") or []), *more]
    return before | header(launch, now, stop) | {"state": state, "reason": reason} | seen


def current_warnings(
    launch: dict, reached: dict[str, incubate.Reach], now: pd.Timestamp
) -> list[str]:
    """Los avisos de ahora: datos viejos y reglas de Hyperliquid distintas de las del lanzamiento.

    Un cambio de reglas no para nada (como en la incubación, N-7 = a): el papel sigue con las de
    su lanzamiento.
    """
    out = []
    minute, end = reached["1m"].last, window_end(launch)
    if minute is not None and minute < end and now - minute > OLD:
        out.append(f"data {int((now - minute) / pd.Timedelta(minutes=1))} min old")
    if pull := chain.stale(minute, now, end):
        out.append(pull)
    sealed = trials.config_rules(launch["config"])
    try:
        today = hl_rules.current(now.tz_convert("UTC").date())
    except ValueError as exc:
        return [*out, f"the Hyperliquid rules table cannot be read: {exc}"]
    if told := hl_rules.changes(sealed, today):
        changes = ", ".join(f"{c['field']} {c['from']!r} -> {c['to']!r}" for c in told)
        out.append(
            f"the Hyperliquid rules changed since its launch ({changes}): it goes on with those "
            "of its launch"
        )
    return out


def cut_warnings(log: Log) -> list[str]:
    """Avisa de las líneas de `passes.jsonl` que se saltan por rotas (revisor 2d, m-1).

    Un corte de luz deja una; pero cerrada con la marca, una estropeada por otra cosa se ve igual.
    """
    if not log.cut:
        return []
    n = "1 line" if log.cut == 1 else f"{log.cut} lines"
    return [f"{n} of {PASSES_LOG} cannot be read (a power cut, or a damaged file): skipped"]


def pass_summary(
    result: runner.Result,
    measured: dict,
    run_dir: Path,
    end: pd.Timestamp,
    past: dict,
    told: list[str],
) -> dict:
    """Lo que `status.json` dice de una pasada, de su foto del motor y de su vista.

    La posición y las órdenes abiertas son las de la foto (`Result.snapshot`), a la última barra
    y antes de que la estrategia se pare: en papel, el cierre del fin de datos no ha ocurrido. La
    vista (sus tablas, `figures`) sí lo lleva, como un backtest: los lotes que cerró van aparte
    (`end_of_data`), para enseñarlos abiertos. `past`, lo que vio la guarda (`against`), y
    `told`, avisos de más de la pasada.
    """
    snap = result.snapshot
    assert snap is not None  # se pidió (`simulate(..., snapshot=True)`)
    cfg = result.config
    stops = grid_stops(cfg)
    buy, sell = projected(cfg, snap, "BUY"), projected(cfg, snap, "SELL")
    warnings = [w["text"] for w in result.warnings]
    if result.liquidation:
        warnings.append(f"liquidated at {snap.ts}: nothing is open after it")
    if why := trials.stop_reason(result.extra_metrics):
        warnings.append(f"the strategy stopped: {why}")
    if stops is not None:
        for side, liq, stop in (("buy", buy, stops["buy"]), ("sell", sell, stops["sell"])):
            if liq is not None and (liq >= stop if side == "buy" else liq <= stop):
                warnings.append(
                    f"with every open {side} filled it would be liquidated at about {liq:,.0f}, "
                    f"before its stop at {stop:,.0f}"
                )
    upto = band.ns(cfg.data.end) - INTERVALS[cfg.data.bar].delta.value
    return {
        "name": run_dir.name,
        "upto": pd.Timestamp(upto, tz="UTC").isoformat(),
        "final": band.ns(cfg.data.end) == end.value,
        "ts": snap.ts.isoformat(),
        "price": snap.price,
        "equity": snap.equity,
        "balance": snap.balance,
        "total_return": snap.equity / cfg.account.capital - 1,
        # Las de la vista, como las mide la incubación: con el cierre del fin de datos.
        "figures": band.figures(result),
        "liq_distance": distance(snap.position, snap.price),
        "liq_distance_worst": measured.get("liquidation_distance_worst"),
        "position": dataclasses.asdict(snap.position) if snap.position else None,
        "orders": [dataclasses.asdict(o) for o in snap.orders],
        "projected_liq_buy": buy,
        "projected_liq_sell": sell,
        "stops": stops,
        "end_of_data": end_of_data(run_dir, snap.price),
        "gaps": {k: result.extra_metrics.get(k) for k in incubate.RUN_CONTEXT},
        # Lo que hicieron sus stops y takes (`stops.Tally`); None si no envió ninguno.
        "stop_orders": {
            k: result.extra_metrics[k] for k in incubate.STOP_CONTEXT if k in result.extra_metrics
        }
        or None,
        "past": past,
        "warnings": [*warnings, *told, *past_warnings(past)],
    }


def behind(reached: dict[str, incubate.Reach], cut: pd.Timestamp) -> list[str]:
    """Avisa si el funding de Hyperliquid no llega a la última hora de la pasada (cortada en `cut`).

    Un `--pull` cortado deja las barras delante y el funding detrás: la pasada sale sin los pagos
    de después, lo optimista, hasta la siguiente (revisor del papel, m-11).
    """
    last = reached[incubate.FUNDING].last
    if last is not None and last >= cut - pd.Timedelta(hours=1):
        return []
    return [
        f"the funding of Hyperliquid reaches {last or 'nothing'}, behind its bars (up to {cut}): "
        "this pass is without the payments after it"
    ]


def distance(position: runner.OpenPosition | None, price: float) -> float | None:
    """Cuánto tendría que moverse el precio en contra desde `price` para liquidar, en fracción.

    Como `liq_distance` de la curva; None sin posición o si ningún precio la liquidaría.
    """
    if position is None or position.liq_price is None:
        return None
    sign = 1 if position.side == "LONG" else -1
    return sign * (price - position.liq_price) / price


def projected(cfg: RunConfig, snap: runner.Snapshot, side: str) -> float | None:
    """Devuelve la liquidación si se llenan todas las órdenes abiertas de `side` ("BUY" o "SELL").

    Lo que KuCoin u OKX enseñan en un grid ("Liq. if every buy fills"): desde la posición de la
    foto, cada orden de ese lado llenada a su precio, de la más cercana a la más lejana, con la
    regla del simulador (`margin.fill`) y su comisión de maker. Sin funding. En isolated la
    respalda su margen aislado; en cross, la cuenta, con lo realizado y lo pagado.

    Los stops y los takes no cuentan: los llena su disparo y no el precio de su límite, y solo
    reducen. Una límite reduce-only, solo por lo que reduzca cuando le toque.

    :returns: el precio, o None si la posición que queda no se liquida yendo el precio hacia ese
        lado (plana o del otro lado) o si ningún precio positivo la liquidaría.
    """
    sign = 1 if side == "BUY" else -1
    orders = sorted(
        (
            (o.qty, o.price, o.reduce_only)
            for o in snap.orders
            if o.side == side and o.price is not None and o.trigger_price is None
        ),
        key=lambda o: -sign * o[1],
    )
    p = snap.position
    q0 = 0.0 if p is None else (p.qty if p.side == "LONG" else -p.qty)
    avg0 = 0.0 if p is None else p.avg_px
    position = margin.Position(q0, avg0, 0.0 if p is None else p.isolated_margin)
    paid = flows = 0.0
    for asked, price, reduce_only in orders:
        qty = min(asked, max(-sign * position.qty, 0.0)) if reduce_only else asked
        if not qty:
            continue
        costs = cfg.rules.maker_fee * qty * price
        position = margin.fill(
            position, sign * qty, price, cfg.account.leverage, cfg.account.isolated_margin, costs
        )
        paid += costs
        flows += sign * qty * price
    q = position.qty
    if q * sign <= 0:
        return None
    if cfg.account.margin_mode == "isolated":
        collateral = position.isolated_margin
    else:
        # La equity a un precio P es lineal: el saldo menos lo pagado, más lo de la posición de
        # la foto y lo de cada fill a P. Como la pide `margin_call_price`: colateral + q · (P −
        # avg), con el precio medio que queda.
        collateral = snap.balance - paid - q0 * avg0 - flows + q * position.avg_px
    price = margin.margin_call_price(collateral, q, position.avg_px, cfg.rules.maintenance_margin)
    return price if price > 0 else None


def grid_stops(cfg: RunConfig) -> dict[str, float] | None:
    """Devuelve los dos stops de una rejilla: el cierre por debajo y por encima al que para.

    Con el contrato de `runner.full_grid_warnings` (un módulo con `levels_prices` y `level_qty`) y
    los parámetros ya resueltos del run: `stop_k` pasos fuera de su rango. None si no es una.
    """
    module, name = runner.strategy_module(cfg)
    if not (hasattr(module, "levels_prices") and hasattr(module, "level_qty")):
        return None
    c = getattr(module, name + "Config")(
        instrument_id=InstrumentId.from_str(cfg.data.instrument),
        bar_type=bar_type(cfg.data.instrument, INTERVALS[cfg.data.bar]),
        **cfg.strategy.params,
    )
    reach = c.stop_k * (c.upper - c.lower) / (c.levels - 1)
    return {"buy": c.lower - reach, "sell": c.upper + reach}


def end_of_data(run_dir: Path, mark: float) -> list[dict] | None:
    """Devuelve los lotes de una rejilla que cerró el fin de datos, valorados a `mark`.

    En papel siguen abiertos. Son los de `exit` = `grid_pnl.END_OF_DATA` del reparto de la vista,
    con sus fills (`entry_fill`, `exit_fill`: su posición en `fills.parquet`). None si el run no
    es de rejilla o no se deja repartir (la ficha de la vista dice por qué).
    """
    try:
        split = grid_pnl.read(run_dir)
    except Exception:  # cualquiera: lo enseña la ficha de la vista (`grid_pnl.shown`)
        return None
    if split is None:
        return None
    lots = split.lots[split.lots["exit"] == grid_pnl.END_OF_DATA]
    out = []
    for lot in lots.to_dict("records"):
        sign = 1 if lot["side"] == "long" else -1
        out.append(
            {
                "opened": pd.Timestamp(lot["opened"]).isoformat(),
                "side": lot["side"],
                "level": None if pd.isna(lot["level"]) else int(lot["level"]),
                "quantity": float(lot["quantity"]),
                "entry_px": float(lot["entry_px"]),
                "mark": mark,
                "unrealized": sign * float(lot["quantity"]) * (mark - float(lot["entry_px"])),
                "entry_fill": int(lot["entry_fill"]),
                "exit_fill": int(lot["exit_fill"]),
            }
        )
    return out


def append_pass(folder: Path, line: dict) -> None:
    """Añade la línea de una pasada a `passes.jsonl`, con `fsync`.

    Si la última quedó cortada al escribirla (un corte de luz), la cierra antes con la marca `CUT`:
    con otra detrás ya no es la última, y solo con esa marca la salta `entries`. Una entera a la
    que solo le falta su salto se conserva.
    """
    with open(folder / PASSES_LOG, "a+b") as f:
        last = last_line(f)
        close = b""
        if last and not last.endswith(CUT) and parsed(last) is None:
            close = CUT
            if last.endswith(b"\n"):  # la marca, en su misma línea
                f.truncate(f.seek(0, os.SEEK_END) - 1)
        elif last and not last.endswith(b"\n"):
            close = b"\n"
        f.write(close + json.dumps(line, ensure_ascii=False, default=str).encode() + b"\n")
        f.flush()
        os.fsync(f.fileno())


def last_line(f: io.BufferedRandom) -> bytes:
    """Lee la última línea de un archivo abierto en binario, con su salto si lo tiene.

    Desde el final, por trozos cada vez mayores: `passes.jsonl` pasa de los 26 MiB.
    """
    size, step = f.seek(0, os.SEEK_END), 1 << 16
    while True:
        at = max(size - step, 0)
        f.seek(at)
        tail = f.read()
        start = tail.rfind(b"\n", 0, len(tail) - 1) + 1 if tail else 0
        if start or not at:
            return tail[start:]
        step *= 2


def parsed(raw: bytes) -> dict | None:
    """Lee una línea de `passes.jsonl`; None si está rota: no es un objeto JSON entero."""
    try:
        line = json.loads(raw.decode())
    except ValueError:  # también si el corte partió un carácter de varios bytes
        return None
    return line if isinstance(line, dict) else None


def pass_line(summary: dict) -> dict:
    """Lo que `passes.jsonl` guarda de una pasada: hasta dónde llega y sus cifras."""
    return {k: summary[k] for k in ("upto", "final", "equity", "total_return", "liq_distance")}


def rotate(folder: Path) -> list[str]:
    """Borra las pasadas de más de `KEPT`, las más viejas, con sus huellas; devuelve las que quedan.

    En orden, de la más vieja a la más nueva.
    """
    passes = folder / PASSES
    names = sorted(p.name for p in passes.iterdir() if p.is_dir() and not p.name.startswith("."))
    for name in names[:-KEPT]:
        shutil.rmtree(passes / name)
        (folder / READS / f"{name}.parquet").unlink(missing_ok=True)
    return names[-KEPT:]


def said_of(status: dict) -> list[str]:
    """Lo que dice una pasada: el estado, hasta dónde llega, sus cifras y los avisos."""
    p, reason = status["pass"], status["reason"]
    return [
        NOT_EVIDENCE,
        f"{status['id']}: {status['state']}{f' ({reason})' if reason else ''}",
        f"pass {p['name']}: up to {p['upto']}{' (its end)' if p['final'] else ''}, equity "
        f"{p['equity']:,.2f} ({p['total_return']:.2%}), price {p['price']:,.1f}",
        *(f"warning: {w}" for w in [*status["warnings"], *p["warnings"]]),
    ]


def pass_code(strategy_sha256: str) -> dict[str, str]:
    """El código con que se calculó una pasada: el simulador cargado, la estrategia y este módulo.

    Este, porque calcula lo que la guarda compara (`digests`, `result_sha256`). Y la versión de
    Python y la máquina: tras un `nix flake update`, un resultado distinto en el último decimal
    tiene que dar "otro código, no se compara", nunca un falso rojo, que mata el papel.
    """
    return {
        "simulator_sha256": trials.loaded_simulator_sha256(),
        "strategy_sha256": strategy_sha256,
        "paper_sha256": trials.code_sha256(Path(__file__)),
        "python": platform.python_version(),
        "machine": f"{sys.platform}-{platform.machine()}",
    }


def read_log(folder: Path) -> Log:
    """Lee `passes.jsonl` una vez, línea a línea, y se queda con lo que hace falta (`Log`).

    Entero, también cuando no hay vela nueva: con solo el final no se vería una línea rota a
    mitad, ni si una pasada antigua ya se guardó o con qué simuladores.

    :raises Refused: como `entries`.
    """
    log = Log()
    for x in entries(folder):
        if x is None:
            log.cut += 1
            continue
        log.refused = x.get("mark") == STRATEGY_REFUSED
        if x.get("mark") == FINAL:
            log.finals.add(x["pass"])
        if x.get("kept"):
            log.kept.add(x["pass"])
            if simulator := x.get("code", {}).get("simulator_sha256"):
                log.simulators.add(simulator)
            if log.last is not None and log.last["pass"] != x["pass"]:
                log.other = log.last
            log.last = x
    return log


def entries(folder: Path) -> Iterator[dict | None]:
    """Recorre las líneas de `passes.jsonl`, en orden; None por cada una cortada al escribirla.

    Una rota se perdona solo si es la última (un corte de luz, y nadie ha escrito detrás) o si
    lleva la marca con que la cerró `append_pass` (`CUT`). Cualquier otra es un archivo estropeado,
    acabe como acabe. De una en una: en memoria nunca hay más de una.

    :raises Refused: si hay otra rota.
    """
    path = folder / PASSES_LOG
    if not path.exists():
        return
    broken = None  # una línea rota que solo se perdona si resulta ser la última
    with open(path, "rb") as f:
        for n, raw in enumerate(f, start=1):
            if broken is not None:
                raise Refused(f"{path}: line {broken} is not JSON")
            line = parsed(raw)
            if line is None and not raw.endswith(CUT):
                broken = n
            yield line


def read_lines(folder: Path) -> list[dict]:
    """Devuelve las líneas de `passes.jsonl` que se leen (`entries`), en memoria: para mirarlas."""
    return [line for line in entries(folder) if line is not None]


def against(
    previous: dict | None,
    line: dict,
    reads: pd.DataFrame,
    instrument: dict,
    result: runner.Result,
    folder: Path,
) -> dict:
    """Rehace los dos sha256 de la pasada anterior sobre su corte y dice si el pasado se movió.

    El de lo leído, sobre el catálogo de ahora (`reads`), y el del resultado, sobre el run de
    ahora (`result`), los dos hasta el corte de `previous`:

    - otro código (`pass_code`): no compara, y lo dice;
    - los mismos datos y el mismo resultado: el pasado no se movió;
    - los mismos datos y otro resultado: se movió (`moved`), con cuántos fills de antes cambian;
    - otros datos: cuántas velas o pagos se revisaron (`data_revised`) y cuántos fills de antes
      cambiaron con ellos (`past_restated`). Informa: es lo honesto con lo que llegó después.

    :returns: lo que se apunta en la pasada (`past`); `said`, el texto si se movió.
    """
    if previous is None:
        return {"compared": False, "why": "its first pass"}
    if previous["code"] != line["code"]:
        differ = [k for k, v in line["code"].items() if previous["code"].get(k) != v]
        return {
            "compared": False,
            "why": f"another code than its previous pass ({', '.join(differ)}): not compared",
        }
    upto = pd.Timestamp(previous["upto"]).value
    name = previous["pass"]
    if data_sha256(reads, instrument, upto) != previous["data_sha256"]:
        return {
            "compared": True,
            "moved": False,
            "against": name,
            "data_revised": revised(folder / READS / f"{name}.parquet", reads, upto),
            "instrument_revised": trials.digest(instrument) != previous["instrument_sha256"],
            "past_restated": restated(folder / PASSES / name / "fills.parquet", result, upto),
        }
    # Cayi, Pap-6 = b: también la foto del motor en el corte de la anterior (lo que un
    # look-ahead de una barra cambia en ella, y el hash, sin esa barra, no ve; si lo cambia en
    # otra, no se ve). Una pasada de antes de la foto no la tiene: se compara sin ella, y se dice.
    photo = previous.get("photo")
    seen = None if photo is None else photo_at(result, pd.Timestamp(previous["upto"]))
    same = result_sha256(result, upto) == previous["result_sha256"]
    if same and (photo is None or seen == photo):
        out = {"compared": True, "moved": False, "against": name, "past_restated": 0}
        return out | ({} if photo is not None else {"photo": "not in its previous pass"})
    changed = restated(folder / PASSES / name / "fills.parquet", result, upto)
    what = (
        f"its run is not the one of pass {name} ({changed} fills changed)"
        if not same
        else f"the engine at its cut is not the photo of pass {name} ({photo_diff(photo, seen)})"
    )
    return {
        "compared": True,
        "moved": True,
        "against": name,
        "past_restated": changed,
        **({"photo_seen": seen} if not same or seen != photo else {}),
        "said": (
            f"the past moved with the same code and data: at {previous['upto']}, {what}. A "
            "look-ahead in the engine or the strategy: every backtest and incubation would have it"
        ),
    }


def snapshot_of(result: runner.Result) -> runner.Snapshot:
    """La foto del motor de un run de pasada (`simulate(..., snapshot=True)`)."""
    assert result.snapshot is not None  # la pasada siempre la pide
    return result.snapshot


def photo_of(snap: runner.Snapshot) -> dict:
    """Apunta la foto del motor de una pasada, como la compara la siguiente (`photo_at`).

    Su instante, su equity, su posición y sus órdenes abiertas (lado, precio, lo que les quedaba y,
    si es un stop o un take, su disparo), redondeadas a `PHOTO_DECIMALS`: la reconstrucción resta
    fills en coma flotante.
    """
    return {
        "ts": snap.ts.isoformat(),
        "equity": snap.equity,
        "position": dataclasses.asdict(snap.position) if snap.position else None,
        "orders": in_order(
            [photo_order(o.side, o.price, o.qty, o.trigger_price) for o in snap.orders]
        ),
    }


def photo_at(result: runner.Result, at: pd.Timestamp) -> dict:
    """Reconstruye, del run de ahora, la foto que tomó el motor en `at`.

    Sin tocar el runner (papel-north.md, §6.1), con lo mismo que toma `runner.take_snapshot`: la
    fila de la curva de `at` (la última hasta él; tras una liquidación, la suya y nada abierto),
    con su posición, y las órdenes que seguían abiertas en ese instante, de la tabla `orders`:
    enviadas hasta él y con su último evento después, con lo que les quedaba por llenar entonces
    (lo que se envió menos sus fills hasta `at`: el motor recorta después `quantity` cuando una
    reduce-only agota la posición, y `submitted_qty` guarda lo de antes).

    Supone que al acabar un run ninguna orden sigue viva: que `on_stop` de la estrategia cancela
    las suyas, y así toda la que estaba abierta en `at` tiene un evento después. Una que siguiera
    viva al final, sin ningún evento tras `at`, faltaría aquí y sería un falso rojo, que mata el
    papel (revisor de la parte 2, m-2). `GridNeutral` las cancela; una estrategia nueva que no lo
    haga no puede ir a papel sin contar antes esas órdenes.
    """
    curve = result.equity
    when = pd.to_datetime(curve.ts, utc=True)
    rows = curve[when <= at]
    row = rows.iloc[-1]
    liq = result.liquidation
    liquidated = liq is not None and pd.Timestamp(liq["ts"], tz="UTC") <= at
    position = None
    q = float(row["position"])
    if q and not liquidated:
        price = float(row["liq_price"])
        position = {
            "side": "LONG" if q > 0 else "SHORT",
            "qty": abs(q),
            "avg_px": float(row["avg_px"]),
            "isolated_margin": float(row["isolated_margin"]),
            "liq_price": None if math.isnan(price) else price,
        }
    orders: list[list] = []
    table = result.tables.get("orders")
    if not liquidated and table is not None and len(table):
        live = table[(table.submitted <= at) & (table.last_event > at)]
        fills, done = result.fills, {}
        if "client_order_id" in fills.columns:
            early = fills[pd.to_datetime(fills.ts_event, utc=True) <= at]
            done = early.groupby("client_order_id").quantity.sum().to_dict()
        for o in live.to_dict("records"):
            sent = float(o.get("submitted_qty", o["quantity"]))
            left = rounded(sent - done.get(str(o["client_order_id"]), 0.0))
            price, trigger = (
                None if pd.isna(px) else float(px) for px in (o["price"], o.get("trigger_price"))
            )
            if left:
                orders.append(photo_order(str(o["side"]), price, left, trigger))
    return {
        "ts": pd.Timestamp(when.loc[rows.index[-1]]).isoformat(),
        "equity": float(row["equity"]),
        "position": position,
        "orders": in_order(orders),
    }


def photo_order(side: str, price: float | None, left: float, trigger: float | None) -> list:
    """Escribe una orden de la foto: lado, precio, lo que le queda y, si lo tiene, su disparo.

    Las que no son un stop ni un take, sin ese cuarto valor: como en las fotos de antes de ellos.
    """
    out = [side, rounded(price), rounded(left)]
    return out if trigger is None else [*out, rounded(trigger)]


def rounded(value: float | None) -> float | None:
    """Redondea una cantidad o un precio de la foto a `PHOTO_DECIMALS`; None se queda."""
    return None if value is None else round(value, PHOTO_DECIMALS)


def in_order(orders: list[list]) -> list[list]:
    """Ordena las órdenes de una foto por precio (las de mercado, sin él, al final) y lado."""
    return sorted(orders, key=lambda o: (o[1] is None, o[1] or 0.0, o[0], o[2] or 0.0))


def photo_diff(was: dict | None, now: dict | None) -> str:
    """Dice en qué difiere la foto reconstruida (`now`) de la apuntada (`was`), campo a campo."""
    was, now = was or {}, now or {}
    keys = [k for k in ("ts", "equity", "position", "orders") if was.get(k) != now.get(k)]
    return "; ".join(f"{k}: {was.get(k)!r} then, {now.get(k)!r} now" for k in keys)


def past_warnings(past: dict) -> list[str]:
    """Lo que una pasada avisa de su pasado: datos revisados, fills que cambiaron o sin comparar."""
    out = []
    if not past["compared"]:
        if past["why"] != "its first pass":
            out.append(f"the past is not checked: {past['why']}")
        return out
    if "data_revised" in past:
        n = past["data_revised"]
        out.append(
            f"data revised: {'?' if n is None else n} candles before {past['against']}"
            f"{' (and the instrument)' if past.get('instrument_revised') else ''}"
        )
    if n := past.get("past_restated"):
        out.append(f"past restated: {n} fills changed")
    return out


def digests(catalog: Path, cfg: RunConfig, cut: int) -> pd.DataFrame:
    """La huella de cada fila del catálogo que puede leer una pasada hasta `cut` (ns), incluido.

    Las barras de toda la escalera de la incubación (`incubate.ladder`, y las de 1m) por su
    `ts_init`, y los pagos de funding de Hyperliquid y, si el run lo usa, del proxy por su
    `ts_event`, desde el
    principio de cada serie: también el tramo previo a `start` con que un grid fija su rango, y
    algo más de lo que lee. Una fila por vela o pago: `series` (su directorio en el catálogo),
    `ts` y `digest` (`row_digests`). `series` es una categoría: como texto, 59 bytes por fila, la
    tabla crecería con la edad del catálogo más que todo lo demás de la pasada.
    """
    root = catalog / "data"
    series = {
        f"bar/{bar_type(cfg.data.instrument, INTERVALS[name])}": "ts_init"
        for name in {*incubate.ladder(cfg), "1m"}
    }
    hl = cfg.venue.funding_instrument
    proxy = cfg.venue.funding_proxy_instrument
    # El proxy solo cubre lo de antes del funding de Hyperliquid (`runner.funding_schedule`): si
    # este empieza antes de `start`, el run no lo lee, y cada ingesta de Binance daría un "data
    # revised" y una pasada sin comparar (revisor del papel, m-12).
    first = store.first_value(
        sorted((root / "funding_rate_update" / hl).glob("*.parquet")), "ts_event"
    )
    if proxy and first is not None and first <= pd.Timestamp(str(cfg.data.start)).value:
        proxy = ""
    for identifier in [hl, *([proxy] if proxy else [])]:
        series[f"funding_rate_update/{identifier}"] = "ts_event"
    names: list[str] = []
    codes = [np.empty(0, np.int8)]
    hours, prints = [np.empty(0, np.int64)], [np.empty(0, np.uint64)]
    for name, column in sorted(series.items()):
        files = sorted((root / name).glob("*.parquet"))
        if not files:
            continue
        ts, digest = series_digests(files, column, cut)
        codes.append(np.full(len(ts), len(names), np.int8))
        names.append(name)
        hours.append(ts)
        prints.append(digest)
    return pd.DataFrame(
        {
            "series": pd.Categorical.from_codes(
                np.concatenate(codes), dtype=pd.CategoricalDtype(names)
            ),
            "ts": np.concatenate(hours),
            "digest": np.concatenate(prints),
        },
        copy=False,
    )


def series_digests(files: list[Path], column: str, cut: int) -> tuple[np.ndarray, np.ndarray]:
    """La hora (`column`) y la huella de cada fila de `files` hasta `cut` (ns), en orden de hora.

    Por tandas de `BATCH_ROWS` como mucho: de la serie entera solo guarda 16 bytes por fila, para
    que su pico apenas crezca con la edad del catálogo (revisor del cierre de la parte 2, M-1).
    Dos filas de la misma hora se quedan en el orden en que se leen.
    """
    hours, prints = [np.empty(0, np.int64)], [np.empty(0, np.uint64)]
    # Sin hilos ni tandas por adelantado: por defecto carga en memoria el archivo entero
    # (`pre_buffer`), y con una serie de 3,6 millones de filas pide ~520 MiB más. Los archivos, de
    # uno en uno (1): con 0, `to_table` se cuelga para siempre en pyarrow 26 (`to_batches`, no).
    batches = ds.dataset(files, format="parquet").to_batches(
        filter=pc.field(column) <= cut,
        batch_size=BATCH_ROWS,
        batch_readahead=0,
        fragment_readahead=1,
        fragment_scan_options=ds.ParquetFragmentScanOptions(pre_buffer=False),
        use_threads=False,
    )
    for batch in batches:
        table = pa.Table.from_batches([batch])
        hours.append(table.column(column).to_numpy().astype(np.int64))
        prints.append(row_digests(table))
    ts = np.concatenate(hours)
    order = np.argsort(ts, kind="stable")
    return ts[order], np.concatenate(prints)[order]


def row_digests(table: pa.Table) -> np.ndarray:
    """Calcula la huella de 64 bits de cada fila de `table`, sobre todas sus columnas.

    Con los valores tal como los guarda Nautilus: las columnas de ancho fijo (enteros, y los
    precios en su binario de precisión fija), byte a byte, con los nulos a 0 y una máscara; las de
    ancho variable (la tasa del funding), por el sha256 de su JSON.
    """
    n = table.num_rows
    parts = []
    for column in table.columns:
        values = column.combine_chunks()
        if pa.types.is_integer(values.type) or pa.types.is_fixed_size_binary(values.type):
            # La máscara, siempre: con ella solo en las columnas con nulos, uno nuevo cambiaría
            # la huella de todas las filas de su serie.
            valid = values.is_valid().to_numpy(zero_copy_only=False).astype(np.uint8)
            parts.append(valid.reshape(n, 1))
            if values.null_count:
                zero = 0 if pa.types.is_integer(values.type) else bytes(values.type.byte_width)
                values = values.fill_null(pa.scalar(zero, values.type))
            width = values.type.bit_width // 8
            data = values.buffers()[1]
            assert data is not None  # un array de ancho fijo siempre tiene su búfer de datos
            raw = np.frombuffer(data, dtype=np.uint8)[values.offset * width :][: n * width]
            parts.append(raw.reshape(n, width))
        else:
            hashed = [
                hashlib.sha256(json.dumps(v, default=bytes.hex).encode()).digest()[:8]
                for v in values.to_pylist()
            ]
            parts.append(np.frombuffer(b"".join(hashed), dtype=np.uint8).reshape(n, 8))
    rows = np.concatenate([*parts, np.zeros((n, 8), np.uint8)], axis=1)
    words = np.ascontiguousarray(rows[:, : rows.shape[1] // 8 * 8]).view("<u8")
    h = np.full(n, SEED, dtype=np.uint64)
    for j in range(words.shape[1]):
        h ^= words[:, j]
        h *= PRIME
    # La mezcla final de splitmix64: cada bit de la huella depende de todos los de la fila.
    h ^= h >> np.uint64(30)
    h *= np.uint64(0xBF58476D1CE4E5B9)
    h ^= h >> np.uint64(27)
    h *= np.uint64(0x94D049BB133111EB)
    h ^= h >> np.uint64(31)
    return h


def described(instrument: Instrument) -> dict:
    """El instrumento como entra en la huella de los datos: sin sus horas, que la ingesta renueva.

    Como `runner.data_read_sha256`.
    """
    d = type(instrument).to_dict(instrument)
    return {k: v for k, v in d.items() if k not in ("ts_event", "ts_init")}


def data_sha256(reads: pd.DataFrame, instrument: dict, upto: int) -> str:
    """Calcula el sha256 de lo que pudo leer una pasada hasta `upto` (ns), incluido.

    Sobre el instrumento (`described`) y la huella de cada fila (`digests`), por serie y hora.
    """
    h = hashlib.sha256(trials.canonical(instrument).encode())
    for name, ts, digest in by_series(reads, upto):
        if (ts[1:] < ts[:-1]).any():
            order = np.argsort(ts, kind="stable")
            ts, digest = ts[order], digest[order]
        h.update(name.encode() + b"\0")
        h.update(memoryview(ts))
        h.update(memoryview(digest))
    return h.hexdigest()


def by_series(reads: pd.DataFrame, upto: int) -> Iterator[tuple[str, np.ndarray, np.ndarray]]:
    """Recorre una tabla de huellas (`digests`) serie a serie, por nombre, hasta `upto` (ns).

    Da el nombre, las horas y las huellas de cada una que tenga alguna fila, en el orden de la
    tabla. De una en una, para no copiarla entera; y da igual que `series` sea texto o categoría, o
    en qué orden estén sus categorías.
    """
    series = reads.series.astype("category").cat
    codes = series.codes.to_numpy()
    ts, digest = reads.ts.to_numpy("int64"), reads.digest.to_numpy("uint64")
    early = ts <= upto
    for name, code in sorted((str(name), code) for code, name in enumerate(series.categories)):
        rows = early & (codes == code)
        if rows.any():
            yield name, ts[rows], digest[rows]


def result_sha256(result: runner.Result, before: int) -> str:
    """Calcula el sha256 de los fills y la curva de un run antes de `before` (ns), excluido.

    Lo de antes de la última barra de una pasada: en ella, el cierre del fin de datos sustituye
    su fila de la curva y añade sus fills, y la pasada siguiente no los tendrá.
    """
    equity = result.equity
    if "ts" in equity.columns:
        equity = equity[pd.to_datetime(equity.ts, utc=True) < pd.Timestamp(before, tz="UTC")]
    text = "\n".join(fill_lines(result.fills, before)) + "\0" + equity.to_csv(index=False)
    return hashlib.sha256(text.encode()).hexdigest()


def fill_lines(fills: pd.DataFrame, before: int) -> list[str]:
    """Los fills de antes de `before` (ns), excluido, uno por línea de CSV, sin cabecera.

    Sin ella: un run sin ningún fill se guarda sin sus columnas, y uno con fills solo después
    de `before`, con ellas; con la cabecera, los dos pasados (vacíos los dos) darían otro hash y
    un falso rojo (la sonda de falso rojo de Pap-6 b, 2026-12-19).
    """
    if "ts_event" not in fills.columns:  # un run sin fills se guarda sin sus columnas
        return []
    early = fills[pd.to_datetime(fills.ts_event, utc=True) < pd.Timestamp(before, tz="UTC")]
    return early.to_csv(index=False, header=False).splitlines()


def revised(path: Path, reads: pd.DataFrame, upto: int) -> int | None:
    """Cuenta las velas y pagos hasta `upto` (ns) que no son los de la huella guardada en `path`.

    Las que cambiaron, las que faltan y las nuevas. None si esa huella ya no está.
    """
    try:
        old = pd.read_parquet(path)
    except FileNotFoundError:
        return None
    was, now = (
        {n: pd.DataFrame({"ts": ts, "digest": d}) for n, ts, d in by_series(table, upto)}
        for table in (old, reads)
    )
    count = 0
    for name in was.keys() | now.keys():
        if name not in was or name not in now:
            count += len(was[name] if name in was else now[name])
            continue
        a, b = was[name], now[name]
        both = a.merge(b, on="ts", suffixes=("_old", "_new"))
        differ = int((both.digest_old != both.digest_new).sum())
        count += differ + (len(a) - len(both)) + (len(b) - len(both))
    return count


def restated(path: Path, result: runner.Result, before: int) -> int | None:
    """Cuenta los fills de antes de `before` (ns) que cambiaron desde la pasada de `path`.

    Los de su `fills.parquet` frente a los de `result`: los que ya no están o no estaban, el
    mayor de los dos. None si esa pasada ya no está.
    """
    try:
        old = pd.read_parquet(path)
    except FileNotFoundError:
        return None
    a, b = Counter(fill_lines(old, before)), Counter(fill_lines(result.fills, before))
    return max(sum((a - b).values()), sum((b - a).values()))


def stop_command(paper_id: str, reason: str) -> str:
    """El subcomando `paper stop <id> --reason`: lo que dice, o `SystemExit` si se niega."""
    try:
        return "\n".join(stop(paper_id, reason).lines)
    except Refused as exc:
        raise SystemExit(f"paper stop {paper_id} refused: {exc}") from None


def stop(
    paper_id: str, reason: str, now: pd.Timestamp | None = None, repo: Path | None = None
) -> Outcome:
    """Para el papel `paper_id` a mano: apunta su `paper_stop` con el motivo y su nuevo `end`.

    Pap-3 = a: parar antes de tiempo se permite y se apunta. Su `end` (`stop_end`): entran las
    barras que cerraron hasta ahora. No simula nada: las pasadas que sigan lo llevan hasta ese
    `end`, y ahí acaba. No apunta ningún `result` (Pf-2 = a): sigue contando en la M de su familia
    como papel, por su lanzamiento (Pap-2 = b).

    :param now: la hora de la parada (los tests la fijan); por defecto, la de ahora.
    :raises Refused: sin motivo, si no existe, ya se paró o murió, o su ventana ya acabó.
    """
    repo = repo or store.REPO
    now = now or clock()
    only_main(repo)
    if not reason.strip():
        raise Refused("say why it stops: --reason")
    root = trials.location()
    registry = trials.read(root)
    if registry.problems:
        raise Refused(f"{root / trials.LOG}: {'; '.join(registry.problems)}")
    launch = found(registry, paper_id, root)
    if (earlier := stops(registry).get(paper_id)) is not None:
        raise Refused(f"it already stopped at {earlier['at']}: {earlier['text']}")
    if now >= window_end(launch):
        raise Refused(f"its window already ended at {window_end(launch)}")
    folder = location(root) / paper_id
    folder.mkdir(parents=True, exist_ok=True)
    with locked(folder):
        event = trials.append(
            {
                "event": STOP,
                "run_id": paper_id,
                "reason": BY_HAND,
                "text": reason,
                "end": stop_end(launch, now).isoformat(),
            }
        )
        before = read_status(folder) or waiting_status(launch, now)
        write_status(
            folder, before | header(launch, now, event) | {"state": STOPPED, "reason": reason}
        )
    return Outcome(paper_id, STOPPED, False, [f"stopped: {reason}; it ends at {event['end']}"])
