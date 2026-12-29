"""El juicio del registro de pruebas para la vista de pruebas del panel (/api/trials).

No calcula nada propio: junta lo que dicen `judge` (familias, M, listón, DSR) y `freeze` (cada
comprobación, sin pararse en la primera), para que el panel diga lo mismo que `trials` y que
`freeze`. Solo lee: si el registro no existe, no lo crea.

Decisiones de Cayi (nov-2026) para la vista: en grande, el DSR con la M de congelar (la que suma
las pruebas en curso), y el de la M de los resultados, pequeño al lado; con menos de 5 pruebas,
solo un aviso, con N^ al lado; congelar, solo copiando el comando; una congelada cuyo DSR de hoy
cayó del listón, solo informa.
"""

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

import pandas as pd

from cayiforge.backtest import attempts, freeze, judge, selection, store, timestamp, trials
from cayiforge.backtest.config import Data

# Lo que se puede pegar en cualquier shell sin entrecomillar: un id (`trials.ID`) y una ruta.
SAFE_PATH = re.compile(r"/[A-Za-z0-9/._-]*")

# Puntos por década de la curva DSR(N), y hasta qué N llega como poco.
CURVE_STEPS = 40
CURVE_MIN_N = 1000


@dataclass(frozen=True)
class Context:
    """Lo que es igual para todas las familias y pruebas de una petición.

    :param root: el directorio del panel.
    :param judged: el juicio de cada familia del registro (judge.families).
    :param registry_checks: las comprobaciones del registro, comunes a todas las pruebas.
    :param catalog: el catálogo de verdad, el del panel.
    :param simulator: el hash del simulador de ahora.
    :param frozen_keys: el id y el nombre de cada congelada, por su `trial_key`, sin las
        que quedaron sin veredicto por huecos (Inc-10): las que cuentan como "ya congelada". Una
        sin veredicto sigue en la lista Frozen, pero su prueba es otra vez una candidata.
    :param launches: el evento `launch` de cada run y de cada papel, por su run_id.
    :param strategies: cada estrategia del registro tal como está ahora, por su `path`: mirarla
        (un `git ls-files` y leer el módulo) una vez y no por prueba.
    :param demos: lo lanzado en las familias de demostración (`freeze.demo_launches`).
    :param histories: los intentos anteriores de cada prueba que se congeló alguna vez, por su
        `trial_key` (`attempts.history`): la cadena de la incubación y git, una vez por vista.
    :param never: los de una prueba que nunca se congeló: ninguno, o por qué no se sabe.
    """

    root: Path
    judged: dict[str, judge.Family]
    registry_checks: list[freeze.Check]
    catalog: Path
    simulator: str
    frozen_keys: dict[str, freeze.Frozen]
    launches: dict[str, dict]
    strategies: dict[str, freeze.Strategy]
    demos: freeze.Demos
    histories: dict[str, attempts.History]
    never: attempts.History


def view(root: Path, registry: Path | None = None) -> dict:
    """Construye el juicio del registro de pruebas de `root` para la vista de pruebas.

    :param root: el directorio del panel (con runs/, data/ y configs/frozen/): normalmente, el
        worktree principal.
    :param registry: el directorio del registro; por defecto, el de `root` (trials.location).
    """
    location = registry or trials.location(root)
    common = store.main_worktree(root) / "trials"
    exists = (location / trials.LOG).is_file()
    log = trials.read(location)
    simulator = trials.simulator_sha256() if exists else ""
    judged = judge.families(log, location, simulator) if exists else {}
    registry_checks = freeze.registry_checks(root, log, location)
    is_common = location.resolve() == common.resolve()
    failed = [c.code for c in registry_checks if not c.passed]
    unsure = (
        "this is not the common registry"
        if not is_common
        else f"the registry checks fail ({', '.join(failed)})"
        if failed
        else None
    )
    frozen = frozen_configs(root, judged, log, unsure)
    paths = {t.launch["config"]["strategy"]["path"] for f in judged.values() for t in f.trials}
    # Inc-10: cómo acabó cada vez que una prueba se congeló. La cadena y sus fotos, una vez.
    seen = attempts.look(location, root)
    keys = {e.get("trial_key") for e in log.events if e.get("event") == "freeze"}
    earlier = {
        key: attempts.history(key, log.events, location, root, seen=seen)
        for key in keys
        if isinstance(key, str)
    }
    void_ids = {frozen_id for found in earlier.values() for frozen_id in found.void_ids}
    context = Context(
        root=root,
        judged=judged,
        registry_checks=registry_checks,
        catalog=root / Data.catalog,
        simulator=simulator,
        frozen_keys=freeze.frozen_trials(root, skip=void_ids),
        launches={e["run_id"]: e for e in log.events if e["event"] == "launch"},
        strategies={path: freeze.strategy_now(path) for path in paths},
        demos=freeze.demo_launches(log.events, runs=root / "runs", repo=root, registry=location),
        histories=earlier,
        never=attempts.History((), tuple(seen.read.hashes), seen.problem),
    )
    # El simulador y las estrategias se juzgan con el código que corre el panel; `freeze`, con el
    # del principal, donde se pega el comando. En el panel de un carril pueden no coincidir.
    main = store.main_worktree(root)
    return {
        "registry": {
            "path": str(location),
            "exists": exists,
            "common": is_common,
            "problems": log.problems,
            "checks": [asdict(c) for c in registry_checks],
        },
        "checkout": None if store.REPO.resolve() == main.resolve() else str(store.REPO),
        "bar": selection.DSR_THRESHOLD,
        "m_all": next(iter(judged.values())).m_all if judged else 0,
        "families": [family_view(f, context) for f in judged.values()],
        "frozen": frozen,
    }


def family_view(family: judge.Family, context: Context) -> dict:
    """Construye una familia: sus cifras, su estado de congelar y una fila por prueba."""
    # Una vez por familia, no por fila: por fila crecería con el cuadrado de las pruebas.
    assumed = freeze.family_changes(family)
    off_catalog = freeze.off_catalog_trials(family, str(context.catalog.resolve()))
    cheaper = freeze.cheaper_rules(family)
    rows = [trial_view(t, family, context, assumed, off_catalog, cheaper) for t in family.trials]
    # La candidata: la de más DSR al congelar entre las que se pueden congelar; si no hay, entre
    # las que solo esperan a las pruebas en curso; si tampoco, entre las ya congeladas (Cayi,
    # nov-2026: la familia sale "Frozen as", no "Cannot freeze"), y si tampoco, entre todas. Las
    # que no tienen Sharpe, al final.
    rank = sorted(
        rows,
        key=lambda r: (
            not r["freezable"],
            not waits(r, family),
            r["frozen"] is None,
            r["dsr_at_freeze"] is None,
            -(r["dsr_at_freeze"] or 0.0),
        ),
    )
    best = rank[0] if rows else None
    return {
        "name": family.name,
        "strategies": sorted({t.launch["config"]["strategy"]["path"] for t in family.trials}),
        "bars": sorted({t.launch["config"]["data"]["bar"] for t in family.trials}),
        "m": family.m,
        "m_at_freeze": family.m_with_pending,
        "m_all": family.m_all,
        "var_annual": family.var * judge.ANNUAL**2,
        "sr0_annual": selection.expected_max_sr(max(family.m_with_pending, 1), family.var)
        * judge.ANNUAL,
        "effective_n": family.effective_n,
        "effective_n_missing": family.effective_n_missing,
        "without_result": [
            {"run_id": run_id, "launched_at": context.launches.get(run_id, {}).get("at")}
            for run_id in family.without_result
        ],
        # Pap-2 = b: cuentan en M (`m`) desde su lanzamiento, sin resultado y no como "without
        # result"; nunca en V ni en N^, y nunca se congelan. Con su estrategia y su barra: una
        # familia solo con papeles no tiene otras (`strategies` y `bars` salen de las pruebas).
        "papers": [paper_view(context.launches[run_id]) for run_id in family.papers],
        "planned": family.planned,
        "failed": family.failed,
        "warnings": family.warnings,
        "best": best["run_id"] if best else None,
        "status": status(family, best),
        "trials": rows,
    }


def paper_view(launch: dict) -> dict:
    """Construye la fila de un papel, de su `launch`: quién es, cuándo se lanzó y qué corre."""
    cfg = launch["config"]
    return {
        "run_id": launch["run_id"],
        "launched_at": launch["at"],
        "strategy": cfg["strategy"]["path"],
        "bar": cfg["data"]["bar"],
    }


def trial_view(
    trial: judge.Trial,
    family: judge.Family,
    context: Context,
    assumed: dict[str, list[str]],
    off_catalog: dict[str, tuple[str, str | None]],
    cheaper: freeze.CheaperRules,
) -> dict:
    """Construye la fila de una prueba, con sus comprobaciones de `freeze` y su curva DSR(N).

    :param assumed: los supuestos de cada prueba de la familia (`freeze.family_changes`).
    :param off_catalog: las pruebas de la familia sobre otro catálogo
        (`freeze.off_catalog_trials`).
    :param cheaper: las pruebas de la familia que hay que repetir por sus reglas de Hyperliquid
        (`freeze.cheaper_rules`): más baratas que las de hoy, que no se pueden comparar o de
        ninguna fila de la tabla (un `[rules]` escrito a mano).
    """
    r, cfg = trial.result, trial.launch["config"]
    earlier = context.histories.get(trial.key, context.never)
    checks = [
        *context.registry_checks,
        *freeze.trial_checks(
            trial,
            family,
            context.judged,
            context.catalog,
            context.simulator,
            context.frozen_keys,
            context.strategies[cfg["strategy"]["path"]],
            assumed,
            demos=context.demos,
            off_catalog=off_catalog,
            cheaper=cheaper,
        ),
        freeze.incubated(earlier, pd.Timestamp.now(tz="UTC")),
    ]
    freezable = all(c.passed for c in checks)
    return {
        "key": trial.key,
        "run_id": r["run_id"],
        "run_exists": (context.root / "runs" / r["run_id"] / "run.json").is_file(),
        "bar": cfg["data"]["bar"],
        "params": cfg["strategy"]["params"],
        "status": r["status"],
        "sharpe": r["sharpe"],
        "psr": r["psr"],
        "dsr": trial.dsr,
        "dsr_at_freeze": freeze.dsr_with_pending(trial, family),
        "break_n": trial.break_n,
        "break_n_text": judge.break_text(trial),
        "min_days": trial.min_days,
        "min_days_text": judge.min_days_text(trial),
        "days": r["t"],
        "skew": r["skew"],
        "kurtosis": r["kurtosis"],
        "total_return": r["total_return"],
        # Su congelada, si la hay: su id (su identidad) y su nombre (`freeze.Frozen`).
        "frozen": asdict(frozen) if (frozen := context.frozen_keys.get(trial.key)) else None,
        "checks": [asdict(c) for c in checks],
        "freezable": freezable,
        "command": command(
            context.root, r["run_id"], family.name, trial.key, len(earlier.attempts) + 1
        )
        if freezable
        else None,
        "curve": curve(trial, family),
    }


def status(family: judge.Family, best: dict | None) -> dict:
    """Dice si la familia se puede congelar: `can`, `wait` (pruebas en curso) o `cannot`.

    O `frozen`, si su candidata ya está congelada (ninguna otra se puede congelar ni espera):
    no es un fallo, la juzga su incubación.
    """
    if best is None:
        return {"code": "cannot", "text": "No trials with a result"}
    if best["freezable"]:
        return {"code": "can", "text": "Can freeze"}
    if waits(best, family):
        return {"code": "wait", "text": "Wait: trials in progress"}
    if best["frozen"] is not None:
        return {"code": "frozen", "text": f"Frozen as {best['frozen']['name']}"}
    return {"code": "cannot", "text": "Cannot freeze"}


def waits(row: dict, family: judge.Family) -> bool:
    """Dice si a la prueba de `row` solo le falta esperar a las pruebas en curso.

    Solo falla por el DSR con la M de congelar, pero pasa con la de los resultados; al acabar lo
    que está en curso se sabrá.
    """
    failed = [c["code"] for c in row["checks"] if not c["passed"]]
    in_progress = family.m_with_pending > family.m
    dsr = row["dsr"]
    return failed == ["dsr"] and in_progress and dsr is not None and dsr >= selection.DSR_THRESHOLD


def curve(trial: judge.Trial, family: judge.Family) -> dict | None:
    """Calcula cómo bajaría el DSR de la prueba con N pruebas, con la varianza de su familia.

    N en escala log, de 1 a una potencia de 10 que pasa de diez veces la M de congelar (como
    poco, CURVE_MIN_N): una N de ruptura más lejana se dice en texto, no ensancha la curva. Lleva
    además la M de hoy, la de congelar y la N de ruptura que caben, que la rejilla se salta (de 23
    en adelante): la vista marca su DSR sin calcular nada. None sin Sharpe.
    """
    r = trial.result
    if r["sr"] is None:
        return None
    top = max(CURVE_MIN_N, family.m_with_pending * 10)
    decades = len(str(top - 1))  # la potencia de 10 que lo cubre
    grid = {round(10 ** (k / CURVE_STEPS)) for k in range(decades * CURVE_STEPS + 1)}
    marks = {max(family.m, 1), family.m_with_pending, trial.break_n or 0}
    ns = sorted(grid | {n for n in marks if 1 <= n <= 10**decades})
    return {
        "n": ns,
        "dsr": [
            selection.dsr(r["sr"], r["t"], r["skew"], r["kurtosis"], n, family.var) for n in ns
        ],
    }


def frozen_configs(
    root: Path, judged: dict[str, judge.Family], log: trials.Registry, unsure: str | None = None
) -> list[dict]:
    """Lee las congeladas de `root` (configs/frozen/) con su DSR al congelar y el de hoy.

    Cada una con su id (el de su archivo, su identidad) y su nombre: el panel enseña el nombre en
    grande y el id en gris.

    El de hoy, con la M de congelar de hoy de su familia (la que sumaría `freeze` ahora): si la
    familia siguió sumando pruebas, baja. Solo informa. None si su prueba ya no
    está en el registro.

    Una huérfana (ningún evento `freeze` con su id en `log`) nunca incubaría: va marcada
    (`orphan`), con el comando que la recupera (`recover`; revisor del paso 0, m-5). Solo si el
    registro es el común y sus comprobaciones pasan: si no, a una sin evento le puede faltar en
    este registro y no en el común, y `orphan` es None, con por qué en `unsure` (revisor-b del
    paso 0, m-1).

    Y los intentos anteriores de su prueba, los que lleva sellados dentro (Inc-10 = a'): la lista
    (`previous_attempts`) y la frase que la resume (`attempts_text`, de `attempts.told`), leídas
    de su propio .json, sin mirar la cadena.

    :param unsure: por qué no se puede saber si una sin evento es una huérfana, o None si se puede.
    """
    out = []
    for path in sorted((root / freeze.FROZEN).glob("*.json")):
        rel = str(path.relative_to(root))
        eventless = not timestamp.id_freezes(path.stem, log)
        orphan = (None if unsure else True) if eventless else False
        try:
            frozen = json.loads(path.read_text())
            family = judged.get(frozen["family"]["name"])
            trials_now = family.trials if family else []
            trial = next((t for t in trials_now if t.key == frozen["trial_key"]), None)
            earlier = frozen.get("previous_attempts") or []
            out.append(
                {
                    "id": path.stem,
                    "name": frozen["name"],
                    "file": rel,
                    "family": frozen["family"]["name"],
                    "run_id": frozen["run_id"],
                    "trial_key": frozen["trial_key"],
                    "frozen_at": frozen["frozen_at"],
                    "bar": frozen["config"]["data"]["bar"],
                    "dsr_at_freeze": frozen["trial"]["dsr"],
                    "m_at_freeze": frozen["family"]["m_with_pending"],
                    "dsr_today": freeze.dsr_with_pending(trial, family)
                    if trial and family
                    else None,
                    "m_today": family.m_with_pending if family else None,
                    "previous_attempts": earlier,
                    "attempts_text": attempts.told(earlier),
                    "orphan": orphan,
                    "unsure": unsure if eventless else None,
                    "recover": recover(root, path.stem) if orphan else None,
                    "no_recover": no_recover(root, path.stem) if orphan else None,
                }
            )
        except (ValueError, KeyError, TypeError) as exc:
            # Sin nombre: no se lee. Su id, el de su archivo. ValueError: un .json que no lo es,
            # o unos intentos sellados con una fecha que no se lee.
            out.append({"id": path.stem, "file": rel, "error": f"{type(exc).__name__}: {exc}"})
    return out


def recover(root: Path, frozen_id: str) -> str | None:
    """Escribe el comando que recupera la huérfana `frozen_id`, para copiarlo, como `command`.

    Con el id entero, que no es ambiguo (el nombre puede repetirse).

    :returns: None si no hay comando (`no_recover` dice por qué).
    """
    if no_recover(root, frozen_id):
        return None
    main = store.main_worktree(root)
    return f"cd {main} && uv run --frozen {timestamp.RECOVER} {frozen_id}"


def no_recover(root: Path, frozen_id: str) -> str | None:
    """Dice por qué no hay comando que recupere la huérfana `frozen_id`, o None si lo hay.

    Un archivo cuyo nombre no es un id no lo escribió `freeze`, y `--recover` se negaría (revisor
    de Fn-1, m-4); un id o una ruta que no se pegan en un shell sin entrecomillar, tampoco.
    """
    if not trials.ID.fullmatch(frozen_id):
        return (
            "its file name is not an id, so freeze did not write it: look at git log and revert "
            "its commit by hand"
        )
    if not SAFE_PATH.fullmatch(str(store.main_worktree(root))):
        return "the repo path is not safe to paste into a shell: run --recover by hand"
    return None


def command(root: Path, run_id: str, family: str, key: str, attempt: int = 1) -> str | None:
    """Escribe el comando que congela la prueba, para copiarlo: el panel nunca congela.

    Con un nombre propuesto (la familia y el principio de la `trial_key`) y en el worktree
    principal, el único donde `freeze` escribe. Con `uv run --frozen`: uno que re-bloqueara
    cambiaría `uv.lock`, que entra en el hash del simulador, y dejaría el árbol con cambios.

    :param attempt: qué intento sería (Inc-10): del segundo en adelante el nombre lleva `-2`,
        `-3`…, porque la congelada sin veredicto sigue en el árbol con el suyo.
    :returns: None si el run_id o la ruta tienen algo más que letras, dígitos, '.', '_', '-' (y
        '/' la ruta): se pegan en un shell y el run_id sale del registro. Entrecomillar no basta,
        porque cada shell entrecomilla a su manera (en alguna, una barra invertida escapa la comilla
        dentro de comillas simples, y `shlex.quote` es para POSIX).
    """
    name = re.sub(r"[^a-z0-9._-]+", "-", f"{family}-{key[:6]}".lower()).lstrip("._-")
    name = name if attempt == 1 else f"{name}-{attempt}"
    main = str(store.main_worktree(root))
    if not (trials.ID.fullmatch(run_id) and SAFE_PATH.fullmatch(main)):
        return None
    cli = f"uv run --frozen python -m cayiforge.backtest freeze {run_id} --name {name}"
    return f"cd {main} && {cli}"
