"""Barrido: una config base y, por ruta, la lista de valores a probar, en producto cartesiano.

    name = "sma-4h"
    family = "sma-cross"
    [data]
    ...                                   # start y end, obligatorios
    [strategy]
    path = "cayiforge.strategies.sma_cross:SmaCross"
    [sweep]
    "strategy.params.fast" = [10, 20]
    "strategy.params.slow" = [50, 100]    # 4 combinaciones

Valida todas las combinaciones antes de lanzar ninguna, apunta en el registro de pruebas qué
planea lanzar (evento `sweep`), ejecuta cada una por el mismo camino que `run_one` y apunta que
acabó (`sweep_end`, también si se interrumpe: lo que no se lanzó deja de contar como prueba, y con
`--jobs` los procesos no lanzan nada más tras el Ctrl-C). Cada combinación es una prueba más de la
familia: barrer solo lo que tenga sentido, porque un rango absurdo sube el listón del DSR de todas
(docs/backtest.md).
"""

import copy
import hashlib
import itertools
import multiprocessing
import sys
import tomllib
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from multiprocessing.synchronize import Event as EventType
from pathlib import Path

import pandas as pd

from cayiforge.backtest import config, metrics, runner, store, trials
from cayiforge.backtest.config import RunConfig

# Lo que no es una decisión de la estrategia, además de `name` y `family`: los supuestos del
# simulador (todo `venue.*`, más estos), las reglas de Hyperliquid (todo `rules.*`) y dónde están
# los datos. Barridos, todas las combinaciones darían la misma prueba, y valdría la última.
NOT_SWEPT = ("venue", "rules", "data.execution_bar", "data.max_unwatched_share", "data.catalog")


def execute(
    cfg: RunConfig,
    runs_dir: Path,
    run_id: str | None = None,
    sweep_id: str | None = None,
    index: bool = True,
    source: Path | None = None,
) -> Path:
    """Ejecuta un backtest, calcula sus métricas y lo guarda en `runs_dir`: lo común a `run` y aquí.

    Lo guarda antes de que el registro apunte su resultado (`keep` de runner.run), y reconstruye
    el índice después: un fallo del índice no deja en `error` una prueba ya guardada, que no
    contaría en M.

    :param index: False para no reconstruir el índice de runs (store.save).
    :param source: el archivo del que salió `cfg` (runner.run).
    :returns: el directorio de la ejecución.
    """

    def keep(result: runner.Result) -> Path:
        m = metrics.compute(
            result.equity,
            result.trades,
            result.funding,
            cfg.account.capital,
            cfg.account.leverage,
            result.liquidation,
        )
        for warning in result.warnings:
            print(f"warning: {warning['text']}", file=sys.stderr)
        return store.save(runs_dir, result, m | result.extra_metrics, index=False)

    run_dir = runner.run(cfg, run_id, sweep_id, source, keep).run_dir
    assert run_dir is not None  # lo pone `keep`
    if index:
        store.rebuild_index(runs_dir)
    return run_dir


def run_one(config_path: Path, runs_dir: Path, family: str | None = None) -> Path:
    """Ejecuta el backtest de `config_path`, calcula sus métricas y lo guarda en `runs_dir`.

    Es el subcomando `run` de la línea de comandos; vive aquí, en el hash del simulador, porque
    __main__.py, que está fuera, solo interpreta argumentos.

    `family` completa la de una config que no la trae (config.load).

    :returns: el directorio de la ejecución.
    """
    return execute(config.load(config_path, family), runs_dir, source=config_path)


def combinations(path: Path) -> list[RunConfig]:
    """Lee un barrido y construye la config de cada combinación, validándolas todas.

    :raises ValueError: si no tiene `[sweep]`, barre `name`, `family`, los supuestos del simulador
        (`trials.assumptions`), las reglas de Hyperliquid o el catálogo, algún eje no es una lista
        con valores, o alguna combinación no fija `start` y `end` o no la acepta la config o la
        estrategia.
    """
    base = tomllib.loads(path.read_text())
    axes = base.pop("sweep", None)
    if not axes:
        raise ValueError(f"{path}: no [sweep] table with the values to try")
    if {"name", "family"} & set(axes):
        raise ValueError(f"{path}: a sweep has one name and one family; do not sweep them")
    for route, values in axes.items():
        if route in NOT_SWEPT or route.startswith(("venue.", "rules.")):
            raise ValueError(
                f"{path}: {route}: the simulator assumptions, the Hyperliquid rules and the "
                "catalog are not decisions of the strategy; do not sweep them"
            )
        if not isinstance(values, list) or not values:
            raise ValueError(f"{path}: {route} = {values!r}: each axis is a list with its values")
    combos = []
    for values in itertools.product(*axes.values()):
        d = copy.deepcopy(base)
        for route, value in zip(axes, values, strict=True):
            put(d, route, value)
        cfg = config.from_dict(d)
        if cfg.data.start is None or cfg.data.end is None:
            raise ValueError(f"{path}: a sweep needs explicit data.start and data.end")
        try:
            runner.validate(cfg)
        except Exception as exc:
            raise ValueError(f"{path}: {dict(zip(axes, values, strict=True))}: {exc}") from exc
        combos.append(cfg)
    return combos


def put(d: dict, route: str, value: object) -> None:
    """Pone `value` en la ruta con puntos `route` ("strategy.params.fast") de un dict anidado."""
    *parents, leaf = route.split(".")
    for key in parents:
        d = d.setdefault(key, {})
        if not isinstance(d, dict):
            raise ValueError(f"{route}: {key} is not a table")
    d[leaf] = value


@dataclass
class Swept:
    """Lo que dejó un barrido: su familia, los runs guardados y los errores."""

    family: str
    runs: list[Path]
    failed: list[str]


def run(path: Path, runs_dir: Path, jobs: int = 1) -> Swept:
    """Ejecuta todas las combinaciones de un barrido, `jobs` a la vez.

    Una combinación que falla queda apuntada como error y no para las demás.

    :raises ValueError: si `jobs` < 1 o alguna combinación no vale (`combinations`), antes de
        apuntar nada.
    :raises RuntimeError: si el registro se perdió o le falta la cola (`trials.read_checked`),
        también antes de apuntar nada: si no, cada combinación fallaría por lo mismo.
    """
    if jobs < 1:
        raise ValueError(f"jobs = {jobs}: at least 1")
    combos = combinations(path)
    asked = combos[0].to_dict()
    changes = [*trials.assumption_changes(asked), *trials.rule_changes(asked)]
    if changes:
        print(
            f"warning: assumptions other than the defaults, or Hyperliquid rules other than "
            f"today's ({'; '.join(changes)}): these runs count as trials but cannot be frozen",
            file=sys.stderr,
        )
    trials.read_checked(trials.location())
    sweep_id = trials.new_id(combos[0].name, pd.Timestamp.now(tz="UTC"))
    trials.append(
        {
            "event": "sweep",
            "sweep_id": sweep_id,
            "family": combos[0].family,
            "file": str(path),
            "file_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "planned": [trials.requested_sha256(cfg.to_dict()) for cfg in combos],
        }
    )
    tasks = [(cfg, runs_dir, i, sweep_id, path) for i, cfg in enumerate(combos)]
    status = "error"
    try:
        if jobs == 1:
            outcomes = [run_combination(*task) for task in tasks]
        else:
            # spawn: un fork con el motor de Nautilus (Rust) cargado puede bloquearse.
            context = multiprocessing.get_context("spawn")
            stop = context.Event()
            with ProcessPoolExecutor(
                jobs, mp_context=context, initializer=share_stop, initargs=(stop,)
            ) as pool:
                try:
                    outcomes = list(pool.map(run_combination, *zip(*tasks, strict=True)))
                except KeyboardInterrupt:
                    # El pool ya pasó a sus procesos combinaciones que no se pueden cancelar.
                    stop.set()
                    raise
        status = "ok"
    except KeyboardInterrupt:
        status = "aborted"
        raise
    finally:
        trials.append({"event": "sweep_end", "sweep_id": sweep_id, "status": status})
    store.rebuild_index(runs_dir)  # una vez al final: por run, crecería con el cuadrado
    return Swept(
        family=combos[0].family,
        runs=[Path(o) for ok, o in outcomes if ok],
        failed=[o for ok, o in outcomes if not ok],
    )


# Con `--jobs`, el aviso de Ctrl-C que comparten los procesos del pool (share_stop).
stop_event: EventType | None = None


def share_stop(event: EventType) -> None:
    """Guarda en cada proceso del pool el aviso de Ctrl-C del barrido."""
    global stop_event
    stop_event = event


def run_combination(
    cfg: RunConfig, runs_dir: Path, number: int, sweep_id: str, source: Path
) -> tuple[bool, str]:
    """Ejecuta una combinación; con el número de combinación en el run_id, para no chocar.

    Tras un Ctrl-C (`stop_event`) no lanza nada ni apunta nada: no la vio nadie.

    :param source: el archivo del barrido.

    :returns: (True, su directorio) o (False, el error).
    """
    if stop_event is not None and stop_event.is_set():
        return False, "not launched: Ctrl-C"
    run_id = trials.new_id(cfg.name, pd.Timestamp.now(tz="UTC"), f"{number:03d}")
    try:
        return True, str(execute(cfg, runs_dir, run_id, sweep_id, index=False, source=source))
    except KeyboardInterrupt:
        # El Ctrl-C de la terminal llega a la vez a todos: que este proceso no siga con la cola
        # aunque el principal aún no haya puesto el aviso.
        if stop_event is not None:
            stop_event.set()
        raise
    except Exception as exc:  # ya apuntado en el registro por runner.run
        return False, f"{run_id}: {type(exc).__name__}: {exc}"
